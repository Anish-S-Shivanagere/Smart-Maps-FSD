# Smart Maps backend

## Python setup

Install backend dependencies into the system Python 3.14 interpreter used by VS Code:

```powershell
py -3.14 -m pip install --user -r requirements.txt
```

Use `py -3.14` for the importer and API commands below. This uses Python's user site-packages, not `BACKEND/venv`.

Copy `.env.example` to `.env` and set `FIREBASE_PROJECT_ID`, `SUPABASE_DB_URL`, and `TOMTOM_API_KEY`. Apply all SQL migrations in `../supabase/migrations` in filename order from the Supabase SQL Editor first. Keep the database password and TomTom key in this ignored `.env` file. URL-encode reserved characters in the database password. For an IPv4 network, copy the Session pooler URL from Supabase **Connect**, including its exact pooler host and username.

## GeoPackage import

The source file is expected at `Data/bengaluru.gpkg` and is ignored by Git. Check its layers with:

```powershell
py -3.14 -c "import pyogrio; print(pyogrio.list_layers('Data/bengaluru.gpkg'))"
```

Preview the prepared directed road rows without connecting to Supabase:

```powershell
py -3.14 scripts/import_gpkg.py --dry-run
```

After applying the migrations and filling `SUPABASE_DB_URL`, run the import once:

```powershell
py -3.14 scripts/import_gpkg.py
```

The script skips an already populated `public.road_segments` table to avoid duplicate imports. Pass `--force` only when you intend to replace its existing rows. Restart FastAPI after a full re-import because it loads the road graph into memory at startup.

## TomTom traffic

The API calls TomTom's Flow Segment Data service using the key from `BACKEND/.env`; the key is never returned to the browser. TomTom provides current speed, free-flow speed, confidence, and the geometry of the nearby traffic segment. The backend matches that geometry to major road segments, derives a capacity-scaled traffic pressure from the speed deficit, stores the TomTom baseline separately from user-booked trips, and updates the in-memory route weights. `tomtom_vehicles` is an equivalent load for the BPR model, not a measured number of vehicles.

The default schedule samples five checkpoints every 15 minutes and rotates through all fifteen checkpoints, refreshing each about every 45 minutes. This uses about 14,400 requests over 30 days. TomTom's [pricing page](https://docs.tomtom.com/pricing) currently lists 20,000 free monthly requests for Flow Segment Data; confirm the quota for your key before changing `TOMTOM_BATCH_SIZE` or `TOMTOM_SYNC_INTERVAL_SECONDS`. If a sample has not refreshed for two hours, its TomTom baseline is cleared while active app trips are preserved.

Fresh TomTom samples are used for roads that were matched to a checkpoint within the configured stale window. Roads without a fresh match receive a startup-random estimated load between 5% and 60% when `SIMULATE_TRAFFIC=true`, including when the TomTom key is configured. These estimates are synthetic capacity pressure, not observed vehicle counts.

## FastAPI

After importing road data, start the API from this directory:

```powershell
py -3.14 -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

Configure `SUPABASE_DB_URL`, `FIREBASE_PROJECT_ID`, and `TOMTOM_API_KEY` first. The API verifies Firebase ID tokens against Google's public signing keys, so it does not need a Firebase service-account key. `GET /health` reports traffic mode and the latest successful TomTom sync.

- `GET /health` reports loaded network size and traffic source.
- `GET /api/roads?west=...&south=...&east=...&north=...` returns visible road segments and their traffic properties as GeoJSON.
- `POST /api/route` computes up to three BPR-weighted route options and reports each route's average and peak capacity use separately. If the quickest route's average capacity use is above 35%, load balancing assigns the second-fastest route; users with a rolling equity score above 5 get a 20% chance to keep the quickest route. It creates an active-trip record for the assigned path and returns per-route equity deltas (`-1` or `-2`, `+1`, `+3`). History and equity are updated when navigation ends.
- `POST /api/navigation/end` completes the authenticated user's route quote, releases its active vehicle counts, records the assigned route and its equity change, keeps a compact daily score ledger for the rolling 30-day total, and retains the ten most recent trip details per user. Rolling equity is floored at zero.
- `GET /api/auth/me` verifies the signed-in Firebase user.

All `/api/*` routes require `Authorization: Bearer <Firebase ID token>`. Run one Uvicorn worker with the in-memory compact road adjacency graph. Startup streams lightweight road fields from Postgres; route geometry is fetched only for the candidate routes. The database remains the source of truth for TomTom baseline counts, user trip counts, and trip expiration.

Apply all Supabase migrations in filename order before starting this version. The latest migrations add per-route load reporting, a 35% load-balancing assignment threshold, a zero floor for rolling equity without hidden negative carryover, and ten-trip history retention.

## Hosting

For Render commands, production environment variables, and the one-time Supabase road-data import, see the repository's [deployment guide](../DEPLOYMENT.md). The deployed API reads the imported road rows from Supabase Postgres; it does not need the local GeoPackage file.
