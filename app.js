import { initializeApp } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-app.js";
import { getAuth, onAuthStateChanged, signInWithEmailAndPassword, createUserWithEmailAndPassword,
         signInWithPopup, GoogleAuthProvider, signOut } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-auth.js";
 import { getFirestore } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-firestore.js";
import { firebaseConfig } from "./firebase-config.js";
import { initApi, loadTraffic, fetchRoutes, geocode, reverseGeocode, saveTrip, getTrips, getEquity, setEquity } from "./api.js";
import { routeCongestion, splitCohort, updateEquity } from "./algorithms.js";

const $ = id => document.getElementById(id);
const fbApp = initializeApp(firebaseConfig);
const auth = getAuth(fbApp);
const firestore = getFirestore(fbApp);
initApi(fbApp);

let user = null, signup = false;

/* ---------- AUTH ---------- */
const friendly = c => ({
  "auth/invalid-credential": "Email or password is incorrect.",
  "auth/email-already-in-use": "That email already has an account. Sign in instead.",
  "auth/weak-password": "Use a password with at least 6 characters.",
  "auth/invalid-email": "Enter a valid email address.",
  "auth/popup-closed-by-user": "Google sign-in was closed before finishing."
}[c] || "Could not sign in. Check your Firebase config and try again.");

$("auth-switch").onclick = e => {
  e.preventDefault(); signup = !signup;
  $("auth-title").textContent = $("auth-submit").textContent = signup ? "Create account" : "Sign in";
  $("auth-switch-text").textContent = signup ? "Already registered?" : "New here?";
  $("auth-switch").textContent = signup ? "Sign in" : "Create an account";
};
$("auth-form").onsubmit = async e => {
  e.preventDefault(); $("auth-error").textContent = "";
  try {
    const fn = signup ? createUserWithEmailAndPassword : signInWithEmailAndPassword;
    await fn(auth, $("email").value.trim(), $("password").value);
  } catch (err) { $("auth-error").textContent = friendly(err.code); }
};
$("google-btn").onclick = async () => {
  try { await signInWithPopup(auth, new GoogleAuthProvider()); }
  catch (err) { $("auth-error").textContent = friendly(err.code); }
};
$("logout").onclick = () => signOut(auth);

onAuthStateChanged(auth, async u => {
  user = u;
  $("auth-view").hidden = !!u; $("app-view").hidden = !u;
  if (u) {
    $("user-email").textContent = u.email;
    if (!map) await initMap();
    setTimeout(() => map.invalidateSize(), 50);
    refreshSide();
  }
});

/* ---------- MAP ---------- */
let map, traffic, trafficLayer, routeLayer = L.layerGroup(), markers = { from: null, to: null };
let points = { from: null, to: null }, currentRoutes = [], clickStep = 0;
const COLORS = ["#2fbf71", "#f2c94c", "#4cb4e5", "#c58af9"];

async function initMap() {
  map = L.map("map").setView([12.9716, 77.5946], 12);
  L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
    attribution: "© OpenStreetMap contributors © CARTO", maxZoom: 19 }).addTo(map);
  routeLayer.addTo(map);
  traffic = await loadTraffic();
  drawTraffic();
  map.on("click", async e => {
    const key = clickStep % 2 === 0 ? "from" : "to"; clickStep++;
    const ll = [e.latlng.lat, e.latlng.lng];
    setPoint(key, ll, await reverseGeocode(ll));
  });
}

function setPoint(key, latlng, label) {
  points[key] = latlng; $(key).value = label;
  if (markers[key]) markers[key].remove();
  markers[key] = L.circleMarker(latlng, { radius: 8, color: "#14212b", weight: 3, fillColor: key === "from" ? "#2fbf71" : "#e5534b", fillOpacity: 1 }).addTo(map);
}

function drawTraffic() {
  if (trafficLayer) trafficLayer.remove();
  if (!$("traffic-toggle").checked) return;
  const hf = traffic.hourly[+$("hour").value];
  trafficLayer = L.layerGroup(traffic.zones.map(z => {
    const level = z.peak * hf;
    const color = level > .65 ? "#e5534b" : level > .35 ? "#f2c94c" : "#2fbf71";
    return L.circle([z.lat, z.lng], { radius: z.radius, color, fillColor: color, fillOpacity: .25, weight: 1 })
      .bindTooltip(`${z.name}: ${Math.round(level * 100)}% congested`);
  })).addTo(map);
}
$("traffic-toggle").onchange = drawTraffic;
$("hour").oninput = () => { $("hour-val").textContent = `${$("hour").value}:00`; drawTraffic(); if (currentRoutes.length) analyse(); };
$("cohort").oninput = () => { $("cohort-val").textContent = $("cohort").value; if (currentRoutes.length) analyse(); };

// Enlarge map
$("expand").onclick = () => {
  const on = $("map-wrap").classList.toggle("expanded");
  $("expand").textContent = on ? "Exit full map" : "Enlarge map";
  setTimeout(() => map.invalidateSize(), 50);
};
document.addEventListener("keydown", e => { if (e.key === "Escape" && $("map-wrap").classList.contains("expanded")) $("expand").click(); });

/* ---------- DIRECTIONS ---------- */
$("swap").onclick = () => {
  if (!points.from || !points.to) return;
  const [f, t, fv, tv] = [points.from, points.to, $("from").value, $("to").value];
  setPoint("from", t, tv); setPoint("to", f, fv);
};
$("from").oninput = () => { points.from = null; };
$("to").oninput = () => { points.to = null; };
$("go").onclick = async () => {
  try {
    if (!points.from && $("from").value) { const g = await geocode($("from").value); setPoint("from", g.latlng, g.label); }
    if (!points.to && $("to").value) { const g = await geocode($("to").value); setPoint("to", g.latlng, g.label); }
    if (!points.from || !points.to) return toast("Pick a start and a destination first.");
    currentRoutes = await fetchRoutes(points.from, points.to);
    activeIdx = 0; analyse(true);
  } catch (err) { toast(err.message); }
};

let activeIdx = 0, lastSplit = null, infos = [];
function analyse(fit) {
  const hour = +$("hour").value, cars = +$("cohort").value;
  routeLayer.clearLayers();
  infos = currentRoutes.map((r, i) => {
    const coords = r.geometry.coordinates.map(([lng, lat]) => [lat, lng]);
    const cong = routeCongestion(coords, traffic, hour);
    const t0 = r.duration * (1 + cong * 1.2);                       // congestion-adjusted free-flow time
    const capacity = ((r.distance / 1000) * 8 * (1 - cong * .3) + 100 * (1 - i * .15)) * 3; // toy capacity model
    return { r, coords, cong, t0, capacity };
  });
  const rs = infos.map(i => ({ t0: i.t0, capacity: i.capacity }));
  lastSplit = splitCohort(rs, cars, "system");
  const usr = splitCohort(rs, cars, "user");

  infos.forEach((info, i) => {
    info.line = L.polyline(info.coords, { color: COLORS[i % 4], weight: i === activeIdx ? 8 : 5, opacity: i === activeIdx ? 1 : .55 }).addTo(routeLayer);
    info.line.on("click", () => select(i));
  });
  renderRoutes();
  renderSplit(lastSplit, usr);
  if (fit) map.fitBounds(infos[0].line.getBounds(), { padding: [60, 60] });
}
function select(i) { activeIdx = i; analyse(false); }

function renderRoutes() {
  const box = $("routes"); box.innerHTML = "";
  infos.forEach((info, i) => {
    const d = document.createElement("div");
    d.className = "route" + (i === activeIdx ? " active" : ""); d.style.borderLeftColor = COLORS[i % 4];
    d.innerHTML = "<b></b><small></small>";
    d.querySelector("b").textContent = `${Math.round(lastSplit.times[i] / 60)} min · ${(info.r.distance / 1000).toFixed(1)} km`;
    d.querySelector("small").textContent = `Route ${i + 1} · ${Math.round(info.cong * 100)}% congestion on path`;
    d.onclick = () => select(i);
    if (i === activeIdx) {
      const ol = document.createElement("ol"); ol.className = "steps";
      info.r.legs[0].steps.filter(s => s.maneuver.type !== "depart").slice(0, 25).forEach(s => {
        const li = document.createElement("li");
        li.textContent = `${s.maneuver.type} ${s.maneuver.modifier || ""} ${s.name ? "onto " + s.name : ""} (${Math.round(s.distance)} m)`;
        ol.appendChild(li);
      });
      d.appendChild(ol);
    }
    box.appendChild(d);
  });
  const save = document.createElement("button");
  save.className = "btn small"; save.textContent = "Save this trip";
  save.onclick = saveCurrent; box.appendChild(save);
}

function renderSplit(sys, usr) {
  const box = $("split"), total = sys.load.reduce((a, b) => a + b, 0);
  const gain = Math.max(0, (1 - sys.avg / usr.avg) * 100);
  box.innerHTML = '<div class="bar"></div><ul></ul><p class="muted small-t"></p>';
  infos.forEach((_, i) => {
    const s = document.createElement("span"); s.style.cssText = `width:${sys.load[i] / total * 100}%;background:${COLORS[i % 4]}`;
    box.querySelector(".bar").appendChild(s);
    const li = document.createElement("li");
    li.textContent = `Route ${i + 1}: ${sys.load[i]} cars (${Math.round(sys.times[i] / 60)} min)`;
    box.querySelector("ul").appendChild(li);
  });
  box.querySelector("p").textContent =
    `Average trip: ${Math.round(sys.avg / 60)} min with coordinated routing vs ${Math.round(usr.avg / 60)} min when everyone takes the fastest road (${gain.toFixed(0)}% better).`;
}

/* ---------- HISTORY + EQUITY ---------- */
async function saveCurrent() {
  const info = infos[activeIdx];
  const extra = Math.max(0, info.r.duration - Math.min(...infos.map(i => i.r.duration)));
  const eq = updateEquity(+$("equity").textContent, extra);
  await saveTrip(user.uid, { from: $("from").value, to: $("to").value, fromLL: points.from, toLL: points.to,
    minutes: Math.round(info.r.duration / 60), km: +(info.r.distance / 1000).toFixed(1), routeIndex: activeIdx });
  await setEquity(user.uid, eq);
  toast(extra > 30 ? "Trip saved. Your detour earned equity points." : "Trip saved.");
  refreshSide();
}

async function refreshSide() {
  $("equity").textContent = await getEquity(user.uid);
  const list = $("history"); list.innerHTML = "";
  const trips = await getTrips(user.uid);
  if (!trips.length) { list.innerHTML = '<li class="muted">No trips yet. Save a route and it shows up here.</li>'; return; }
  trips.forEach(t => {
    const li = document.createElement("li");
    li.textContent = `${(t.from || "").split(",")[0]} → ${(t.to || "").split(",")[0]} · ${t.minutes} min`;
    li.onclick = () => { setPoint("from", t.fromLL, t.from); setPoint("to", t.toLL, t.to); $("go").click(); };
    list.appendChild(li);
  });
}

let tt;
function toast(msg) { const t = $("toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(tt); tt = setTimeout(() => t.classList.remove("show"), 3500); }
