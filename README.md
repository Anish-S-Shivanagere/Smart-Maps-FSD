# Smart Maps FSD

Bengaluru traffic routing app with a React and MapLibre frontend, Firebase Authentication, a FastAPI routing service, and Supabase PostGIS for road data, trip history, and realtime updates. TomTom Traffic Flow samples update matched major road segments and inform routing.

See [About this app](About%20this%20app.md) for an explanation of the traffic model, route generation and assignment, equity scoring, trip history, and system architecture.

## Run locally

1. From the project root, install frontend packages with `npm install`.
2. Copy `FRONTEND/.env.example` to `FRONTEND/.env.local`. Fill in the Firebase web config, Supabase URL and anon key, MapTiler key, and `VITE_API_BASE_URL=http://127.0.0.1:8000`.
3. Install backend packages into the system Python 3.14 interpreter:

   ```powershell
   py -3.14 -m pip install --user -r BACKEND/requirements.txt
   ```

4. In Supabase, add the Firebase project as a Third-Party Auth integration. Then run every SQL file in `supabase/migrations/` in filename order from the Supabase SQL Editor. This includes the TomTom traffic migration.
5. Copy `BACKEND/.env.example` to `BACKEND/.env`. Set `FIREBASE_PROJECT_ID`, `SUPABASE_DB_URL`, and `TOMTOM_API_KEY`. Keep the TomTom key and database password in this ignored backend file; never put the TomTom key in a `VITE_` variable.
6. Put `BACKEND/Data/bengaluru.gpkg` in place and import it once. Follow [the backend README](BACKEND/README.md) for the dry run, import command, and Supabase pooler URL settings.
7. In one terminal, start the API from `BACKEND`:

   ```powershell
   py -3.14 -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
   ```

8. From the project root, start the UI in another terminal with `npm run dev`.

TomTom returns current and free-flow speeds for the road fragment closest to each query point. The backend converts the speed deficit into an equivalent capacity load for its routing model; it is not a measured TomTom vehicle count. The API samples five of fifteen Bengaluru checkpoints every 15 minutes, so each checkpoint refreshes about every 45 minutes. That is approximately 14,400 Flow Segment requests per 30 days; check your TomTom plan before changing the cadence.

## Admin access

Sign in through `/admin` with a Firebase account, then grant that account the admin role using its Firebase UID as described in [the Supabase setup guide](supabase/README.md). Database policies enforce access to capacity edits.

## Hosting

For the Render backend and Vercel frontend setup, environment variables, and Supabase road-data import steps, follow [DEPLOYMENT.md](DEPLOYMENT.md).
