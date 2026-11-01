// Data / backend layer. Swap these functions for real REST endpoints later
// (e.g. Node + Express + Firestore Admin, or Python FastAPI running the GNN model).
import { app } from "./firebase.js";

async function loadFirestore() {
  const firestore = await import("firebase/firestore");
  return { firestore, db: firestore.getFirestore(app) };
}

// ---- Sample traffic (replace with fetch("/api/traffic?hour=9") for a live backend)
export async function loadTraffic() {
  const res = await fetch("/traffic.json");
  return res.json();
}

// ---- Routing (OSRM public demo server; self-host for production)
export async function fetchRoutes(from, to) {
  const url = `https://router.project-osrm.org/route/v1/driving/${from[1]},${from[0]};${to[1]},${to[0]}` +
    `?alternatives=3&overview=full&geometries=geojson&steps=true`;
  const res = await fetch(url);
  const data = await res.json();
  if (data.code !== "Ok") throw new Error("No route found");
  return data.routes;
}

// ---- Geocoding (Nominatim; respect its usage policy: 1 request/second)
export async function geocode(text) {
  const res = await fetch(`https://nominatim.openstreetmap.org/search?format=json&limit=1&q=${encodeURIComponent(text)}`);
  const r = (await res.json())[0];
  if (!r) throw new Error(`Could not find "${text}"`);
  return { latlng: [+r.lat, +r.lon], label: r.display_name };
}
export async function reverseGeocode([lat, lng]) {
  try {
    const res = await fetch(`https://nominatim.openstreetmap.org/reverse?format=json&lat=${lat}&lon=${lng}`);
    return (await res.json()).display_name || `${lat.toFixed(4)}, ${lng.toFixed(4)}`;
  } catch { return `${lat.toFixed(4)}, ${lng.toFixed(4)}`; }
}

// ---- User history + equity (Firestore, falls back to localStorage)
const lsKey = uid => `dtc_history_${uid}`;

export async function saveTrip(uid, trip) {
  trip.createdAt = Date.now();
  try {
    const { firestore, db } = await loadFirestore();
    await firestore.addDoc(firestore.collection(db, "trips"), { uid, ...trip });
  } catch {
    const history = JSON.parse(localStorage.getItem(lsKey(uid)) || "[]");
    history.unshift(trip);
    localStorage.setItem(lsKey(uid), JSON.stringify(history.slice(0, 20)));
  }
}
export async function getTrips(uid) {
  try {
    const { firestore, db } = await loadFirestore();
    const tripsQuery = firestore.query(
      firestore.collection(db, "trips"),
      firestore.where("uid", "==", uid),
      firestore.orderBy("createdAt", "desc"),
      firestore.limit(10),
    );
    return (await firestore.getDocs(tripsQuery)).docs.map(document => document.data());
  } catch {
    return JSON.parse(localStorage.getItem(lsKey(uid)) || "[]");
  }
}
export async function getEquity(uid) {
  try {
    const { firestore, db } = await loadFirestore();
    const snapshot = await firestore.getDoc(firestore.doc(db, "users", uid));
    return snapshot.exists() ? snapshot.data().equity || 0 : 0;
  } catch {
    return +localStorage.getItem(`dtc_eq_${uid}`) || 0;
  }
}
export async function setEquity(uid, equity) {
  try {
    const { firestore, db } = await loadFirestore();
    await firestore.setDoc(firestore.doc(db, "users", uid), { equity }, { merge: true });
  } catch {
    localStorage.setItem(`dtc_eq_${uid}`, equity);
  }
}
