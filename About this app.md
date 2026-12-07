# About this app

Smart Maps is a Bengaluru traffic-routing demo. It combines a road network, sampled TomTom traffic speeds, and trips currently being assigned by the app to estimate road load. The routing service uses those loads to calculate travel-time estimates and spread traffic when the quickest candidate route is busy.

## How the system fits together

- **Frontend:** React and Vite render the directions form, route cards, trip history, and MapLibre map. MapTiler supplies the map style and tiles.
- **Backend:** FastAPI loads the road graph and calculates candidate routes. It keeps a compact graph in memory and fetches road geometry from PostGIS only for roads on the candidate routes.
- **Road and trip database:** Supabase Postgres with PostGIS stores directed road segments, traffic fields, active trips, route quotes, trip history, and the equity ledger.
- **Sign-in:** Firebase Authentication supports email/password and Google sign-in. The backend verifies Firebase ID tokens; Supabase policies use the Firebase identity for user data access.
- **Traffic feed:** The backend calls TomTom Flow Segment Data. The TomTom key and database connection stay on the backend.

## Road network and baseline travel time

The importer reads drivable road features from `BACKEND/Data/bengaluru.gpkg`, converts them to WGS 84, creates directed edges, and writes them to `public.road_segments`. One-way roads keep their permitted direction; two-way roads are represented by forward and reverse edges.

The importer uses a road's speed-limit tags when available. Otherwise it estimates a baseline speed by road class: 45 km/h for major roads, 30 km/h for secondary and tertiary roads, and 20 km/h for local roads. Default capacity is 60 for major roads, 35 for secondary and tertiary roads, and 15 for local roads. These are model inputs, not measured lane capacities or vehicle counts. Base travel time is calculated as:

```text
base time (seconds) = segment length (meters) / baseline speed (meters per second)
```

The complete road graph is read from Postgres at backend startup using a streaming database cursor. Route geometry is loaded only for the small set of candidate paths needed for a request.

## How traffic load is estimated

### TomTom samples

The backend cycles through 15 fixed Bengaluru checkpoints, requesting five per 15-minute batch by default. Each checkpoint is therefore revisited about every 45 minutes. TomTom returns current speed and free-flow speed for the nearby traffic segment; it does **not** return a count of vehicles on every road.

For each valid sample, the backend calculates a congestion ratio:

```text
ratio = clamp((free-flow speed - current speed) / free-flow speed, 0, 1.25)
TomTom-equivalent load = round(road capacity × ratio)
```

The sample geometry is matched to nearby major and arterial road segments, and this equivalent load is stored separately from app-assigned vehicles. The term “TomTom vehicles” in the database means this capacity-scaled estimate, not an observed vehicle count. TomTom confidence is stored as metadata; the current formula does not use confidence to scale the load.

A TomTom match is considered fresh for up to two hours by default. Stale TomTom values are cleared while active app trips are preserved. The sync interval, batch size, and stale window can be changed with backend environment variables.

### Estimated loads for roads without a fresh match

When `SIMULATE_TRAFFIC=true` (the default), each road without a fresh TomTom match gets a random load between 5% and 60% of its capacity when the graph loads. That estimate remains stable for the running backend instance and is recalculated when the graph is reloaded. It is synthetic demo traffic, not sensor data. Fresh TomTom data takes precedence on matched roads. Set `SIMULATE_TRAFFIC=false` to disable these estimates.

### Active trips and utilization

When a route is assigned, each road segment on that path receives one app vehicle while the route is active. Ending navigation releases those counts; a background worker also releases counts when an active trip expires. The load shown and used by routing is based on the road's active load divided by its capacity:

```text
road utilization = active vehicles / capacity
```

Active load can include user trips, fresh TomTom-equivalent load, and synthetic estimated load on unmatched roads. Utilization may exceed 100% if the calculated load exceeds the model capacity.

The traffic overlay colors roads by utilization: gray for zero active load, green below 35%, yellow from 35% to below 85%, and red at 85% or higher. The overlay is fetched for the visible map area and displayed near the selected route. It is a visualization of the same estimated load model used by the backend.

## How route options are calculated

The backend snaps the selected start and destination to nearby nodes in the road graph. It finds a first path using Dijkstra's algorithm with a load-adjusted time for each edge. For an edge, the app uses the Bureau of Public Roads (BPR) formula:

```text
adjusted time = base time × (1 + 0.15 × (active load / capacity)^4)
```

Higher utilization therefore increases the route's predicted travel time, especially when load approaches or exceeds capacity. The backend also calculates an uncongested fastest-time estimate from base times for comparison.

The service generates up to two alternatives by penalizing roads used by the previous candidate paths, then sorts the candidates by their BPR-adjusted estimated travel time. It reports each route's distance, travel time, average segment utilization, peak segment utilization, and the counts of TomTom-matched and estimated segments. The route's **average utilization is the arithmetic mean of the segment utilization values**; the 35% assignment decision is not based on the single busiest road or on distance-weighted traffic.

The UI labels the first option “Shortest route,” but route ranking is based on estimated travel time, not geometric distance. Alternative labels such as “2nd-fastest” describe that time ranking.

## How the assigned route is chosen

The backend checks the first (quickest estimated-time) candidate's average utilization:

1. At or below 35%, it assigns that quickest candidate.
2. Above 35%, it usually assigns the second-fastest candidate to spread traffic.
3. If the user's rolling equity score is above 5, they get a 20% random chance to keep the quickest candidate even when it is above the threshold.
4. If there is no second candidate, it assigns the only available route.

This decision uses the calculated load on each candidate path. Roads without a fresh TomTom match still affect the decision through their synthetic estimated loads when simulation is enabled. Route cards let users preview alternatives, but selecting an alternative card only changes the preview; it does not change the route that the backend assigned.

## Rolling equity and trip history

Equity rewards users who take alternatives and charges users assigned the quickest path. The change is applied when the user ends navigation:

| Assigned candidate | Equity change |
| --- | ---: |
| Quickest, when its average load is at or below 35% | -1 |
| Quickest, when its average load is above 35% | -2 |
| Second-fastest | +1 |
| Third-fastest | +3 |

The rolling score is a user's equity balance over the last 30 days, floored at zero. Losses below zero are discarded rather than carried as hidden debt, so a later positive route reward can raise a score that is currently zero. A score above 5 affects assignment only through the 20% priority chance described above. Daily totals are stored separately from trip details, so pruning older history does not erase the recent score.

Completed trips are recorded when navigation ends. The database retains at most ten recent trip details per user. The left panel initially shows three and has a **Show more** control for the rest. Selecting a history item requests a fresh route using its saved start and destination; it does not replay the old route geometry.

## Checkpoint presets and map traffic

The left panel includes preset trips between selected TomTom checkpoint areas, including Banashankari, Silk Board, Nayandahalli, Marathahalli, KR Puram, Hebbal, Yeshwanthpur, MG Road, Electronic City, Koramangala, Mekhri Circle, Bellandur, Tin Factory, Jayadeva, and Indiranagar. Presets are convenient demo routes; they do not mean every road along the trip has a live sensor reading.

TomTom data is sampled around those checkpoints and matched to nearby major roads. Other roads use synthetic load estimates when enabled. The app's visible feed coverage is therefore partial rather than citywide.

## Admin, security, and hosting

An authenticated admin can adjust road capacity through the admin page. Capacity affects utilization and BPR travel-time estimates. Admin authorization is checked by the backend and database policies.

The standard deployment uses Vercel for the Vite frontend, Render for the FastAPI backend, and Supabase for Postgres/PostGIS. The backend should run one Uvicorn worker because its routing graph and traffic updates are held in process memory. Firebase web configuration, the Supabase anon key, and the map tile key are browser configuration; keep the Supabase database URL and TomTom API key in backend environment variables. See [README.md](README.md), [DEPLOYMENT.md](DEPLOYMENT.md), and [Supabase setup](supabase/README.md) for setup and deployment steps.

## Practical limitations

- TomTom coverage comes from a small rotating set of checkpoints and nearby major roads, not every Bengaluru road.
- Synthetic loads are for demo behavior and should not be presented as real-world observations.
- Road capacities are class-based estimates unless edited by an admin; they are not calibrated traffic-engineering measurements.
- Route options are generated by the app's graph algorithm, not by a full commercial navigation service. Addresses are geocoded separately; route traffic and time depend on the loaded road network and current model inputs.
- Free Render services can sleep after inactivity, so the first API request after a quiet period may be slow while the service wakes and loads the graph.
