import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import L from "leaflet";
import {
  createUserWithEmailAndPassword,
  GoogleAuthProvider,
  onAuthStateChanged,
  signInWithEmailAndPassword,
  signInWithPopup,
  signOut,
} from "firebase/auth";
import { auth } from "./firebase.js";
import {
  fetchRoutes,
  geocode,
  getEquity,
  getTrips,
  loadTraffic,
  reverseGeocode,
  saveTrip,
  setEquity,
} from "./api.js";
import { routeCongestion, splitCohort, updateEquity } from "./algorithms.js";

const COLORS = ["#2fbf71", "#f2c94c", "#4cb4e5", "#c58af9"];
const friendlyAuthError = code => ({
  "auth/invalid-credential": "Email or password is incorrect.",
  "auth/email-already-in-use": "That email already has an account. Sign in instead.",
  "auth/weak-password": "Use a password with at least 6 characters.",
  "auth/invalid-email": "Enter a valid email address.",
  "auth/popup-closed-by-user": "Google sign-in was closed before finishing.",
}[code] || "Could not sign in. Check your Firebase config and try again.");

export default function App() {
  const [user, setUser] = useState(null);
  const [signup, setSignup] = useState(false);
  const [authError, setAuthError] = useState("");
  const [addresses, setAddresses] = useState({ from: "", to: "" });
  const [coordinates, setCoordinates] = useState({ from: null, to: null });
  const [traffic, setTraffic] = useState(null);
  const [showTraffic, setShowTraffic] = useState(true);
  const [hour, setHour] = useState(9);
  const [cohortSize, setCohortSize] = useState(500);
  const [routes, setRoutes] = useState([]);
  const [activeIndex, setActiveIndex] = useState(0);
  const [history, setHistory] = useState([]);
  const [equity, setEquityValue] = useState(0);
  const [toast, setToast] = useState("");
  const [mapExpanded, setMapExpanded] = useState(false);

  const mapElementRef = useRef(null);
  const mapRef = useRef(null);
  const routeLayerRef = useRef(null);
  const trafficLayerRef = useRef(null);
  const markerRefs = useRef({ from: null, to: null });
  const clickStepRef = useRef(0);
  const fitRoutesRef = useRef(false);
  const toastTimerRef = useRef(null);

  const showToast = useCallback(message => {
    setToast(message);
    window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(""), 3500);
  }, []);

  const setMapPoint = useCallback((key, latlng, label) => {
    setCoordinates(current => ({ ...current, [key]: latlng }));
    setAddresses(current => ({ ...current, [key]: label }));
    const map = mapRef.current;
    if (!map) return;
    if (markerRefs.current[key]) markerRefs.current[key].remove();
    markerRefs.current[key] = L.circleMarker(latlng, {
      radius: 8,
      color: "#14212b",
      weight: 3,
      fillColor: key === "from" ? "#2fbf71" : "#e5534b",
      fillOpacity: 1,
    }).addTo(map);
  }, []);

  const refreshSide = useCallback(async uid => {
    try {
      const [nextEquity, trips] = await Promise.all([getEquity(uid), getTrips(uid)]);
      setEquityValue(nextEquity);
      setHistory(trips);
    } catch {
      showToast("Could not load your trip history.");
    }
  }, [showToast]);

  useEffect(() => onAuthStateChanged(auth, nextUser => {
    setUser(nextUser);
    if (nextUser) void refreshSide(nextUser.uid);
    else {
      setHistory([]);
      setEquityValue(0);
    }
  }), [refreshSide]);

  useEffect(() => {
    if (!user || !mapElementRef.current) return undefined;

    const map = L.map(mapElementRef.current).setView([12.9716, 77.5946], 12);
    mapRef.current = map;
    const mapTilerKey = import.meta.env.VITE_MAPTILER_API_KEY;
    if (mapTilerKey) {
      L.tileLayer(`https://api.maptiler.com/maps/dataviz-v4-dark/{z}/{x}/{y}.png?key=${encodeURIComponent(mapTilerKey)}`, {
        tileSize: 512,
        zoomOffset: -1,
        minZoom: 1,
        maxZoom: 20,
        attribution: '<a href="https://www.maptiler.com/copyright/" target="_blank">© MapTiler</a> <a href="https://www.openstreetmap.org/copyright" target="_blank">© OpenStreetMap contributors</a>',
        crossOrigin: true,
      }).addTo(map);
    } else {
      showToast("Add VITE_MAPTILER_API_KEY to .env.local to load the map.");
    }
    routeLayerRef.current = L.layerGroup().addTo(map);

    let disposed = false;
    loadTraffic()
      .then(data => { if (!disposed) setTraffic(data); })
      .catch(() => showToast("Could not load the sample traffic data."));

    const onMapClick = async event => {
      const key = clickStepRef.current % 2 === 0 ? "from" : "to";
      clickStepRef.current += 1;
      const latlng = [event.latlng.lat, event.latlng.lng];
      setMapPoint(key, latlng, await reverseGeocode(latlng));
    };
    map.on("click", onMapClick);
    const resizeTimer = window.setTimeout(() => map.invalidateSize(), 50);

    return () => {
      disposed = true;
      window.clearTimeout(resizeTimer);
      map.off("click", onMapClick);
      map.remove();
      mapRef.current = null;
      routeLayerRef.current = null;
      trafficLayerRef.current = null;
      markerRefs.current = { from: null, to: null };
      setTraffic(null);
      setRoutes([]);
    };
  }, [user?.uid, setMapPoint, showToast]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !traffic) return;
    if (trafficLayerRef.current) trafficLayerRef.current.remove();
    trafficLayerRef.current = null;
    if (!showTraffic) return;

    const hourlyFactor = traffic.hourly[hour];
    trafficLayerRef.current = L.layerGroup(traffic.zones.map(zone => {
      const level = zone.peak * hourlyFactor;
      const color = level > 0.65 ? "#e5534b" : level > 0.35 ? "#f2c94c" : "#2fbf71";
      return L.circle([zone.lat, zone.lng], {
        radius: zone.radius,
        color,
        fillColor: color,
        fillOpacity: 0.25,
        weight: 1,
      }).bindTooltip(`${zone.name}: ${Math.round(level * 100)}% congested`);
    })).addTo(map);
  }, [traffic, hour, showTraffic]);

  const routeInfo = useMemo(() => {
    if (!traffic) return [];
    return routes.map((route, index) => {
      const coords = route.geometry.coordinates.map(([lng, lat]) => [lat, lng]);
      const congestion = routeCongestion(coords, traffic, hour);
      const freeFlowTime = route.duration * (1 + congestion * 1.2);
      const capacity = ((route.distance / 1000) * 8 * (1 - congestion * 0.3) + 100 * (1 - index * 0.15)) * 3;
      return { route, coords, congestion, freeFlowTime, capacity };
    });
  }, [routes, traffic, hour]);

  const routeLoads = useMemo(() => routeInfo.map(info => ({
    t0: info.freeFlowTime,
    capacity: info.capacity,
  })), [routeInfo]);
  const systemSplit = useMemo(
    () => routeLoads.length ? splitCohort(routeLoads, cohortSize, "system") : null,
    [routeLoads, cohortSize],
  );
  const individualSplit = useMemo(
    () => routeLoads.length ? splitCohort(routeLoads, cohortSize, "user") : null,
    [routeLoads, cohortSize],
  );

  useEffect(() => {
    const layer = routeLayerRef.current;
    if (!layer) return;
    layer.clearLayers();
    routeInfo.forEach((info, index) => {
      const line = L.polyline(info.coords, {
        color: COLORS[index % COLORS.length],
        weight: index === activeIndex ? 8 : 5,
        opacity: index === activeIndex ? 1 : 0.55,
        bubblingMouseEvents: false,
      }).addTo(layer);
      line.on("click", () => setActiveIndex(index));
    });
    if (fitRoutesRef.current && routeInfo.length) {
      const bounds = layer.getLayers()[0]?.getBounds();
      if (bounds?.isValid()) mapRef.current?.fitBounds(bounds, { padding: [60, 60] });
      fitRoutesRef.current = false;
    }
  }, [routeInfo, activeIndex]);

  useEffect(() => {
    if (mapExpanded) window.setTimeout(() => mapRef.current?.invalidateSize(), 50);
  }, [mapExpanded]);

  useEffect(() => {
    const onKeyDown = event => {
      if (event.key === "Escape") setMapExpanded(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => () => window.clearTimeout(toastTimerRef.current), []);

  const requestRoutes = useCallback(async (from, to) => {
    const results = await fetchRoutes(from, to);
    fitRoutesRef.current = true;
    setActiveIndex(0);
    setRoutes(results);
  }, []);

  async function handleGetDirections() {
    try {
      let from = coordinates.from;
      let to = coordinates.to;
      if (!from && addresses.from.trim()) {
        const result = await geocode(addresses.from.trim());
        from = result.latlng;
        setMapPoint("from", result.latlng, result.label);
      }
      if (!to && addresses.to.trim()) {
        const result = await geocode(addresses.to.trim());
        to = result.latlng;
        setMapPoint("to", result.latlng, result.label);
      }
      if (!from || !to) {
        showToast("Pick a start and a destination first.");
        return;
      }
      await requestRoutes(from, to);
    } catch (error) {
      showToast(error.message || "Could not find a route.");
    }
  }

  function handleAddressChange(key, value) {
    setAddresses(current => ({ ...current, [key]: value }));
    setCoordinates(current => ({ ...current, [key]: null }));
  }

  function handleSwap() {
    if (!coordinates.from || !coordinates.to) return;
    const oldFrom = { coordinate: coordinates.from, label: addresses.from };
    const oldTo = { coordinate: coordinates.to, label: addresses.to };
    setMapPoint("from", oldTo.coordinate, oldTo.label);
    setMapPoint("to", oldFrom.coordinate, oldFrom.label);
  }

  async function handleSaveTrip() {
    const info = routeInfo[activeIndex];
    if (!info || !user || !systemSplit) return;
    try {
      const shortestRoute = Math.min(...routeInfo.map(item => item.route.duration));
      const extraSeconds = Math.max(0, info.route.duration - shortestRoute);
      const nextEquity = updateEquity(equity, extraSeconds);
      await saveTrip(user.uid, {
        from: addresses.from,
        to: addresses.to,
        fromLL: coordinates.from,
        toLL: coordinates.to,
        minutes: Math.round(info.route.duration / 60),
        km: +(info.route.distance / 1000).toFixed(1),
        routeIndex: activeIndex,
      });
      await setEquity(user.uid, nextEquity);
      setEquityValue(nextEquity);
      showToast(extraSeconds > 30 ? "Trip saved. Your detour earned equity points." : "Trip saved.");
      await refreshSide(user.uid);
    } catch {
      showToast("Could not save this trip.");
    }
  }

  async function handleHistorySelect(trip) {
    if (!trip.fromLL || !trip.toLL) return;
    setMapPoint("from", trip.fromLL, trip.from || "Start");
    setMapPoint("to", trip.toLL, trip.to || "Destination");
    try {
      await requestRoutes(trip.fromLL, trip.toLL);
    } catch (error) {
      showToast(error.message || "Could not load that route.");
    }
  }

  async function handleAuthSubmit(event) {
    event.preventDefault();
    setAuthError("");
    const form = new FormData(event.currentTarget);
    try {
      const authenticate = signup ? createUserWithEmailAndPassword : signInWithEmailAndPassword;
      await authenticate(auth, String(form.get("email")).trim(), String(form.get("password")));
    } catch (error) {
      setAuthError(friendlyAuthError(error.code));
    }
  }

  async function handleGoogleSignIn() {
    setAuthError("");
    try {
      await signInWithPopup(auth, new GoogleAuthProvider());
    } catch (error) {
      setAuthError(friendlyAuthError(error.code));
    }
  }

  return (
    <>
      <section className="auth" hidden={!!user}>
        <div className="auth-hero">
          <h1>One city.<br />Many roads.<br />Zero herd.</h1>
          <p>Digital Traffic Cop splits drivers across the whole network so the highway never collapses, and everyone arrives sooner over a month.</p>
          <svg viewBox="0 0 400 120" aria-hidden="true">
            <path className="r1" d="M0 60 H400" />
            <path className="r2" d="M0 60 C100 0 300 0 400 60" />
            <path className="r3" d="M0 60 C100 120 300 120 400 60" />
          </svg>
        </div>
        <form className="auth-card" onSubmit={handleAuthSubmit} noValidate>
          <h2>{signup ? "Create account" : "Sign in"}</h2>
          <label>Email<input name="email" type="email" autoComplete="email" required /></label>
          <label>Password<input name="password" type="password" autoComplete={signup ? "new-password" : "current-password"} minLength={6} required /></label>
          <p className="error" role="alert">{authError}</p>
          <button className="btn primary" type="submit">{signup ? "Create account" : "Sign in"}</button>
          <button className="btn" type="button" onClick={handleGoogleSignIn}>Continue with Google</button>
          <p className="muted">
            {signup ? "Already registered? " : "New here? "}
            <a href="#auth" onClick={event => { event.preventDefault(); setSignup(value => !value); setAuthError(""); }}>
              {signup ? "Sign in" : "Create an account"}
            </a>
          </p>
        </form>
      </section>

      <div className="app" hidden={!user}>
        <header className="topbar">
          <div className="brand"><span className="dot" />Traffic Cop</div>
          <div className="user"><span>{user?.email}</span><button className="btn small" onClick={() => signOut(auth)}>Sign out</button></div>
        </header>

        <aside className="panel left">
          <h3>Directions</h3>
          <label>From<input value={addresses.from} placeholder="Search or click the map" onChange={event => handleAddressChange("from", event.target.value)} /></label>
          <label>To<input value={addresses.to} placeholder="Search or click the map" onChange={event => handleAddressChange("to", event.target.value)} /></label>
          <div className="row">
            <button className="btn primary" onClick={handleGetDirections}>Get directions</button>
            <button className="btn" onClick={handleSwap} title="Swap" aria-label="Swap start and destination">⇄</button>
          </div>

          <h3>Cohort simulation</h3>
          <label>Cars on this corridor: <b>{cohortSize}</b>
            <input type="range" min="50" max="1500" step="50" value={cohortSize} onChange={event => setCohortSize(+event.target.value)} />
          </label>
          <label className="check"><input type="checkbox" checked={showTraffic} onChange={event => setShowTraffic(event.target.checked)} />Show sample traffic</label>
          <label>Hour of day: <b>{hour}:00</b>
            <input type="range" min="0" max="23" value={hour} onChange={event => setHour(+event.target.value)} />
          </label>

          <h3>Trip history</h3>
          <ul className="history">
            {history.length === 0
              ? <li className="muted">No trips yet. Save a route and it shows up here.</li>
              : history.map((trip, index) => (
                <li key={`${trip.createdAt || "trip"}-${index}`} onClick={() => handleHistorySelect(trip)}>
                  {(trip.from || "").split(",")[0]} → {(trip.to || "").split(",")[0]} · {trip.minutes} min
                </li>
              ))}
          </ul>
        </aside>

        <main className={`map-wrap${mapExpanded ? " expanded" : ""}`} id="map-wrap">
          <div id="map" ref={mapElementRef} />
          <button className="btn map-btn" onClick={() => setMapExpanded(value => !value)} aria-label={mapExpanded ? "Exit full map" : "Enlarge map"}>
            {mapExpanded ? "Exit full map" : "Enlarge map"}
          </button>
          <div className={`toast${toast ? " show" : ""}`} role="status">{toast}</div>
        </main>

        <aside className="panel right">
          <h3>Routes</h3>
          <div className="routes">
            {routeInfo.length === 0
              ? <p className="muted">Enter a start and destination to compare routes.</p>
              : <>
                {routeInfo.map((info, index) => (
                  <div
                    className={`route${index === activeIndex ? " active" : ""}`}
                    key={`${info.route.distance}-${index}`}
                    style={{ borderLeftColor: COLORS[index % COLORS.length] }}
                    onClick={() => setActiveIndex(index)}
                  >
                    <b>{Math.round(systemSplit.times[index] / 60)} min · {(info.route.distance / 1000).toFixed(1)} km</b>
                    <small>Route {index + 1} · {Math.round(info.congestion * 100)}% congestion on path</small>
                    {index === activeIndex && (
                      <ol className="steps">
                        {info.route.legs[0].steps.filter(step => step.maneuver.type !== "depart").slice(0, 25).map((step, stepIndex) => (
                          <li key={`${step.name}-${stepIndex}`}>
                            {step.maneuver.type} {step.maneuver.modifier || ""} {step.name ? `onto ${step.name}` : ""} ({Math.round(step.distance)} m)
                          </li>
                        ))}
                      </ol>
                    )}
                  </div>
                ))}
                <button className="btn small" onClick={handleSaveTrip}>Save this trip</button>
              </>
            }
          </div>
          <h3>Load balancer</h3>
          <div className="split">
            {!systemSplit || !individualSplit
              ? <p className="muted">The split of your cohort appears here.</p>
              : <>
                <div className="bar">
                  {systemSplit.load.map((load, index) => (
                    <span key={index} style={{ width: `${load / systemSplit.load.reduce((sum, value) => sum + value, 0) * 100}%`, background: COLORS[index % COLORS.length] }} />
                  ))}
                </div>
                <ul>
                  {systemSplit.load.map((load, index) => (
                    <li key={index}>Route {index + 1}: {load} cars ({Math.round(systemSplit.times[index] / 60)} min)</li>
                  ))}
                </ul>
                <p className="muted small-t">
                  {`Average trip: ${Math.round(systemSplit.avg / 60)} min with coordinated routing vs ${Math.round(individualSplit.avg / 60)} min when everyone takes the fastest road (${Math.max(0, (1 - systemSplit.avg / individualSplit.avg) * 100).toFixed(0)}% better).`}
                </p>
              </>
            }
          </div>
          <h3>Fairness</h3>
          <p className="muted">Rolling equity score</p>
          <p className="score">{equity}</p>
          <p className="muted small-t">Take a longer route today, get priority on the express lane tomorrow.</p>
        </aside>
      </div>
    </>
  );
}


