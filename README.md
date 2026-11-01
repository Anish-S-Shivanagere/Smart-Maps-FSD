# Digital Traffic Cop – Smart Maps

A React single page app bundled with Vite. It combines Firebase authentication and trip history with Leaflet maps, OSRM routes, and a sample traffic simulation.

## Run locally

1. Install dependencies with `npm install`.
2. Start the development server with `npm run dev`.
3. Open the local URL printed by Vite and sign in.

Firebase web configuration is in `src/firebase-config.js`. Enable Email/Password and Google sign-in in Firebase Authentication, and enable Firestore. Firestore access should be restricted with security rules before deployment.

MapTiler tiles use `VITE_MAPTILER_API_KEY` from `.env.local`. Copy `.env.example` to `.env.local` and add your MapTiler key there. Restrict the key to your app's allowed origins in MapTiler Cloud before deployment.

## Project layout

- `src/main.jsx` – React entry point and global styles.
- `src/App.jsx` – authentication, application UI, and Leaflet map integration.
- `src/api.js` – traffic loading, routing, geocoding, trip history, and equity persistence.
- `src/algorithms.js` – congestion and route allocation algorithms.
- `src/firebase.js` – Firebase app, Auth, and Firestore initialization.
- `src/firebase-config.js` – Firebase web app settings.
- `.env.local` – local MapTiler API key; excluded from Git.
- `src/style.css` – application styles.
- `public/traffic.json` – sample traffic zones and hourly profile.

## Build

Run `npm run build` to create the production bundle in `dist/`, or `npm run preview` to serve that bundle locally.

## Firestore rules (starter)

```text
rules_version = '2';
service cloud.firestore {
  match /databases/{db}/documents {
    match /trips/{id} {
      allow read, write: if request.auth != null && request.auth.uid ==
        (resource == null ? request.resource.data.uid : resource.data.uid);
    }
    match /users/{uid} {
      allow read, write: if request.auth.uid == uid;
    }
  }
}
```

The trip history query may need a composite index on `uid` and `createdAt`; Firestore provides a console link if it is required.
