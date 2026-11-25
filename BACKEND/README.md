# Smart Maps backend

## Python setup

Install the backend dependencies into the system Python 3.14 interpreter used by VS Code:

```powershell
py -3.14 -m pip install --user -r requirements.txt
```

Use `py -3.14` for the importer and API commands below so they use the same interpreter. The packages are installed in that interpreter's user site-packages, not `BACKEND/venv`.

Copy `.env.example` to `.env` and set `FIREBASE_PROJECT_ID` and `SUPABASE_DB_URL`. Apply both SQL migrations in `../supabase/migrations` from the Supabase SQL Editor first. The GeoPackage importer and API need a PostgreSQL connection string (`SUPABASE_DB_URL`); keep the database password in this ignored `.env` file and URL-encode reserved characters in it. For an IPv4 network, copy the Session pooler URL from Supabase **Connect**, including its exact pooler host and username.

## GeoPackage import

The source file is expected at `Data/bengaluru.gpkg` and is ignored by Git. Check its layers with:

```powershell
py -3.14 -c "import pyogrio; print(pyogrio.list_layers('Data/bengaluru.gpkg'))"
```

Preview the prepared directed road rows without connecting to Supabase:

```powershell
py -3.14 scripts/import_gpkg.py --dry-run
```

After applying the migration and filling `SUPABASE_DB_URL`, run the import once with:

```powershell
py -3.14 scripts/import_gpkg.py
```

The script skips an already populated `public.road_segments` table to avoid duplicate imports. Pass `--force` only when you intend to replace its existing rows.

## FastAPI

Start the API from this directory with `py -3.14 -m uvicorn main:app --reload` after the road import. Configure `SUPABASE_DB_URL` and `FIREBASE_PROJECT_ID` first. The API verifies Firebase ID tokens against Google's public signing keys, so it does not need a Firebase service account key. The API loads the network into memory at startup, so restart it after a full road-data re-import.

- `GET /health` reports loaded network size.
- `GET /api/roads?west=...&south=...&east=...&north=...` returns visible roads as GeoJSON.
- `POST /api/route` accepts start/end longitude and latitude, computes a BPR-weighted route, records the trip and rolling equity, increments road counts, and inserts an expiration record.
- `GET /api/auth/me` verifies the signed-in Firebase user.

All `/api/*` routes require `Authorization: Bearer <Firebase ID token>`. Run one Uvicorn worker while using the in-memory NetworkX routing graph; the database remains the source of truth for road counts and trip expiration.
