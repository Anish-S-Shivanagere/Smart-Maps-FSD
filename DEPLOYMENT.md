# Deploy Smart Maps

The frontend is a Vite static site for Vercel. The FastAPI backend is a Python web service for Render. Supabase Postgres stores the routable road rows and application data.

## 1. Prepare Supabase road data

1. Apply every SQL migration in `supabase/migrations/` in filename order using the Supabase SQL Editor.
2. In Supabase, open **Connect** and copy the **Session pooler** connection string. Use that same URL for the import and for Render's `SUPABASE_DB_URL`. Keep the exact host, username, and port from Supabase; URL-encode special characters in the database password.
3. Put the downloaded GeoPackage at `BACKEND/Data/bengaluru.gpkg`. If you keep the original file in Supabase Storage, download it to this path for the import; the current importer does not fetch files from Storage.
4. From the repository root, install the importer dependencies and import once:

   ```powershell
   py -3.14 -m pip install --user -r BACKEND/requirements.txt
   py -3.14 BACKEND/scripts/import_gpkg.py
   ```

The import populates `public.road_segments`. Render reads those rows when the API starts, so the GeoPackage does not need to be uploaded to Render. Supabase Storage is suitable for keeping a copy of the original file; the app routes from the imported PostGIS rows. For a large Storage upload, Supabase recommends resumable uploads for files over 6 MB.

The latest migration also prunes each user's stored trip details to ten. It first backfills daily equity totals, so the 30-day score remains available after older trip details are removed.

## 2. Deploy the backend to Render

Commit and push the repository, then in Render choose **New > Blueprint** and connect the repository. Render will read the root `render.yaml`, set `BACKEND` as the service root, install the Python requirements, run Uvicorn, and use `/health` for its health check.

The commands configured by the Blueprint are:

```sh
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1
```

When prompted, set:

- `FIREBASE_PROJECT_ID`: the Firebase project ID used by the frontend (currently `smart-maps-fsd`).
- `SUPABASE_DB_URL`: the Supabase Postgres Session pooler URL.
- `FRONTEND_ORIGIN`: the exact production origin from Vercel, such as `https://your-project.vercel.app` (no path or trailing slash).

`SIMULATE_TRAFFIC=true` assigns startup-random estimated loads from 25% to 70% to road segments without fresh TomTom data; fresh TomTom samples take precedence on matched segments. To enable live TomTom traffic, add `TOMTOM_API_KEY` to the Render service's environment after creation. Do not add this key to Vercel.

After deploy, open `https://<your-render-service>.onrender.com/health`. Confirm it returns `"status":"ok"` and a nonzero `road_segments` count.

## 3. Deploy the frontend to Vercel

Import the same repository into Vercel and set:

- **Root Directory:** `FRONTEND`
- **Framework Preset:** Vite
- **Build Command:** `npm run build`
- **Output Directory:** `dist`

Add the `VITE_*` variables from [FRONTEND/.env.production.example](FRONTEND/.env.production.example) in **Project Settings > Environment Variables**. Replace each placeholder with the matching Firebase web config, Supabase project URL and anon key, and MapTiler browser key. Set `VITE_API_BASE_URL` to the Render service origin, with no trailing slash. These browser variables are embedded in the frontend bundle; use only public web config and the Supabase anon key here.

The included `FRONTEND/vercel.json` sends application paths such as `/admin` back to the Vite entry page. After the first Vercel deploy, update Render's `FRONTEND_ORIGIN` to the exact Vercel production origin and redeploy the backend if you used a temporary value. Add the Vercel hostname under Firebase Authentication's authorized domains.

## Notes

- Keep one Uvicorn worker. The backend builds a compact, slotted road adjacency graph in memory at startup and loads route geometry on demand.
- The initial Render startup loads every imported road row. Select an instance with enough memory for the graph. Render's free web services sleep after 15 minutes without inbound traffic and can take about a minute to start again, so use a paid instance if you need consistently warm production responses.
- Keep `SUPABASE_DB_URL` and `TOMTOM_API_KEY` only in Render's environment (and the ignored local `BACKEND/.env` for development). Never put either in a `VITE_*` variable.
