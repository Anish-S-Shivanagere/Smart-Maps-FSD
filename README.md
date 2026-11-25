# Smart Maps FSD

Bengaluru traffic routing app with a React and MapLibre frontend, Firebase Authentication, a FastAPI routing service, and Supabase for PostGIS road data, realtime traffic, trip history, and rolling equity scores.

## Project layout

- FRONTEND/ contains the Vite app and browser environment template.
- BACKEND/ contains the FastAPI service, GeoPackage importer, and Python requirements.
- supabase/migrations/ contains the database schema, Row Level Security rules, and Realtime setup.

## Setup

1. From the project root, install the frontend dependencies with npm install.
2. Copy FRONTEND/.env.example to FRONTEND/.env.local and fill in the Firebase web config, Supabase URL/anon key, and MapTiler key. Set VITE_API_BASE_URL to the FastAPI service URL.
3. Create the Python environment and install backend requirements as described in BACKEND/README.md.
4. Add the Firebase project as a Third-Party Auth integration in the Supabase dashboard, then apply both SQL migrations in supabase/migrations/ from the Supabase SQL Editor.
5. Configure the PostgreSQL connection URL in the ignored `BACKEND/.env`. For an IPv4 network, copy the Session pooler URL from Supabase **Connect** and replace its password with the database password. URL-encode reserved characters in the password. Import `BACKEND/Data/bengaluru.gpkg` as described in `BACKEND/README.md`.
6. Start FastAPI from `BACKEND` in one terminal with `py -3.14 -m uvicorn main:app --reload`.
7. Start the frontend from the project root in another terminal with `npm run dev`.

The Supabase anon key is intended for browser use with RLS enabled. Keep the database password and any Supabase secret or service-role key out of the frontend and source control. See supabase/README.md for the Firebase connection and admin setup.

## Admin access

Sign in through /admin with a Firebase account, then grant that account the admin role using its Firebase UID as described in supabase/README.md. The database policy enforces admin access for capacity edits.
