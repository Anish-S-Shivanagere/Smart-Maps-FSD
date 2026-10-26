# Digital Traffic Cop – Smart Maps

Static front end (HTML/CSS/JS modules). No build step.

## Run
1. Fill in `js/firebase-config.js` (Auth: Email/Password + Google; Firestore enabled).
2. Serve the folder over http (ES modules need it): `npx serve .` or `python -m http.server 8000`.
3. Open http://localhost:8000 and sign in.

## Structure
- `js/app.js` – UI, auth, map, directions
- `js/api.js` – data layer: traffic, routing (OSRM), geocoding (Nominatim), history (Firestore). Swap for your own backend here.
- `js/algorithms.js` – BPR cost, system-optimal cohort splitter, leaky bucket, equity score, mid-trip bypass check
- `data/traffic.json` – sample traffic zones + hourly profile

## Firestore rules (starter)
rules_version = '2';
service cloud.firestore { match /databases/{db}/documents {
  match /trips/{id} { allow read, write: if request.auth != null && request.auth.uid == (resource == null ? request.resource.data.uid : resource.data.uid); }
  match /users/{uid} { allow read, write: if request.auth.uid == uid; }
}}
Note: the history query needs a composite index (uid + createdAt); Firebase shows a link in the console error to create it.
