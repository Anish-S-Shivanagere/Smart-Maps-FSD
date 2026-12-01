# Smart Maps frontend

React and Vite application with Firebase Authentication, Supabase trip history and realtime traffic, MapLibre GL, and a MapTiler streets map.

## Run locally

1. Copy .env.example to .env.local and set the Firebase web config, VITE_SUPABASE_URL, VITE_SUPABASE_ANON_KEY, and VITE_MAPTILER_API_KEY. Set VITE_API_BASE_URL to the FastAPI origin.
2. From this directory, install dependencies with npm install.
3. Start Vite with npm run dev.

Enable Email/Password and Google providers in Firebase Authentication. Add the Firebase project as a Third-Party Auth integration in Supabase Authentication settings, then apply all SQL migrations in the repository's `supabase/migrations` directory before using roads, trip history, equity, and admin controls. The Firebase project ID used by this app is `smart-maps-fsd`.

Vite exposes variables prefixed with VITE_ to browser code. The Firebase web config and Supabase anon key are public; use Row Level Security for database access and never put a service_role key in this directory.

TomTom traffic is fetched by the FastAPI backend using the key from `BACKEND/.env`; do not add the TomTom key to this frontend's environment. The map displays matching TomTom flow samples returned by `/api/roads`.

## Project layout

- src/main.jsx - React entry point and global styles.
- src/App.jsx - authentication UI, directions, traffic overlays, and MapLibre map.
- src/auth.js - Firebase email/password, Google sign-in, sign-out, and auth-state subscription.
- src/firebase.js - Firebase Authentication initialization.
- src/supabase.js - Supabase client configured with the current Firebase ID token.
- src/api.js - FastAPI routing with Firebase ID tokens, live roads, Realtime updates, geocoding, and trip history.
- src/AdminPage.jsx - Firebase-authenticated road capacity controls at /admin.

## Build

From this directory, run npm run build to create the production bundle in dist/, or npm run preview to serve that bundle locally.
