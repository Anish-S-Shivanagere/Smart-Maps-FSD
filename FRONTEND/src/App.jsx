import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { LngLatBounds, Map as MapLibreMap, Marker, NavigationControl } from "maplibre-gl";
import {
  observeAuthState,
  signInWithEmail,
  signInWithGoogle,
  signOut,
  signUpWithEmail,
} from "./auth.js";
import {
  fetchRoutes,
  finishNavigation,
  geocode,
  getEquity,
  getTrips,
  loadRoads,
  reverseGeocode,
  subscribeToRoadTraffic,
} from "./api.js";

const COLORS = ["#1d4ed8", "#f59e0b", "#7c3aed", "#e11d48"];
const EMPTY_FEATURE_COLLECTION = { type: "FeatureCollection", features: [] };
const METERS_PER_DEGREE = 111_320;
const CHECKPOINT_ROUTE_PRESETS = [
  {
    from: { name: "Banashankari Bus Stand", point: [12.9255, 77.5468] },
    to: { name: "Silk Board Junction", point: [12.9177, 77.6238] },
  },
  {
    from: { name: "Nayandahalli Junction", point: [12.9422, 77.5218] },
    to: { name: "Marathahalli Bridge", point: [12.9592, 77.6974] },
  },
  {
    from: { name: "KR Puram Hanging Bridge", point: [13.0012, 77.6780] },
    to: { name: "Hebbal Flyover", point: [13.0358, 77.5970] },
  },
  {
    from: { name: "Yeshwanthpur Circle", point: [13.0226, 77.5562] },
    to: { name: "MG Road / Trinity", point: [12.9733, 77.6197] },
  },
  {
    from: { name: "Electronic City Flyover", point: [12.8452, 77.6602] },
    to: { name: "Koramangala Sony World", point: [12.9365, 77.6269] },
  },
  {
    from: { name: "Mekhri Circle", point: [13.0127, 77.5847] },
    to: { name: "Bellandur EcoSpace", point: [12.9260, 77.6762] },
  },
  {
    from: { name: "Tin Factory", point: [12.9968, 77.6611] },
    to: { name: "Jayadeva Flyover", point: [12.9165, 77.5996] },
  },
  {
    from: { name: "MG Road / Trinity", point: [12.9733, 77.6197] },
    to: { name: "Indiranagar 100ft Rd", point: [12.9784, 77.6408] },
  },
];

function isRoadNearRoute(roadGeometry, routeGeometry, radiusMeters = 220) {
  const roadCoordinates = roadGeometry?.type === "MultiLineString"
    ? roadGeometry.coordinates.flat()
    : roadGeometry?.coordinates || [];
  const routeCoordinates = routeGeometry?.coordinates || [];
  if (roadCoordinates.length < 2 || routeCoordinates.length < 2) return false;

  const cosine = Math.cos((routeCoordinates[0][1] * Math.PI) / 180);
  const longitudeBuffer = radiusMeters / (METERS_PER_DEGREE * Math.max(cosine, 0.1));
  const latitudeBuffer = radiusMeters / METERS_PER_DEGREE;
  const routeBounds = routeCoordinates.reduce((bounds, point) => ({
    west: Math.min(bounds.west, point[0]),
    east: Math.max(bounds.east, point[0]),
    south: Math.min(bounds.south, point[1]),
    north: Math.max(bounds.north, point[1]),
  }), { west: Infinity, east: -Infinity, south: Infinity, north: -Infinity });
  const roadBounds = roadCoordinates.reduce((bounds, point) => ({
    west: Math.min(bounds.west, point[0]),
    east: Math.max(bounds.east, point[0]),
    south: Math.min(bounds.south, point[1]),
    north: Math.max(bounds.north, point[1]),
  }), { west: Infinity, east: -Infinity, south: Infinity, north: -Infinity });
  if (roadBounds.east < routeBounds.west - longitudeBuffer
    || roadBounds.west > routeBounds.east + longitudeBuffer
    || roadBounds.north < routeBounds.south - latitudeBuffer
    || roadBounds.south > routeBounds.north + latitudeBuffer) return false;

  const radiusSquared = radiusMeters ** 2;
  const segments = routeCoordinates.slice(1).map((end, index) => {
    const start = routeCoordinates[index];
    const dx = (end[0] - start[0]) * METERS_PER_DEGREE * cosine;
    const dy = (end[1] - start[1]) * METERS_PER_DEGREE;
    return { start, dx, dy, lengthSquared: dx * dx + dy * dy };
  });
  const samples = [...roadCoordinates];
  for (let index = 1; index < roadCoordinates.length; index += 1) {
    samples.push([
      (roadCoordinates[index - 1][0] + roadCoordinates[index][0]) / 2,
      (roadCoordinates[index - 1][1] + roadCoordinates[index][1]) / 2,
    ]);
  }

  return samples.some(point => segments.some(segment => {
    const px = (point[0] - segment.start[0]) * METERS_PER_DEGREE * cosine;
    const py = (point[1] - segment.start[1]) * METERS_PER_DEGREE;
    const t = segment.lengthSquared
      ? Math.max(0, Math.min(1, (px * segment.dx + py * segment.dy) / segment.lengthSquared))
      : 0;
    const dx = px - t * segment.dx;
    const dy = py - t * segment.dy;
    return dx * dx + dy * dy <= radiusSquared;
  }));
}

function friendlyAuthError(error) {
  const code = error?.code || "";
  if (["auth/invalid-credential", "auth/wrong-password", "auth/user-not-found"].includes(code)) return "Email or password is incorrect.";
  if (code === "auth/email-already-in-use") return "That email already has an account. Sign in instead.";
  if (code === "auth/weak-password") return "Use a stronger password (at least 6 characters).";
  if (code === "auth/invalid-email") return "Enter a valid email address.";
  if (code === "auth/popup-closed-by-user") return "Google sign-in was cancelled.";
  return error?.message || "Could not sign in. Check your Firebase Authentication settings and try again.";
}

export default function App() {
  const [user, setUser] = useState(null);
  const [signup, setSignup] = useState(false);
  const [authError, setAuthError] = useState("");
  const [addresses, setAddresses] = useState({ from: "", to: "" });
  const [coordinates, setCoordinates] = useState({ from: null, to: null });
  const [showLiveRoads, setShowLiveRoads] = useState(true);
  const [routeLoading, setRouteLoading] = useState(false);
  const [roadCount, setRoadCount] = useState(0);
  const [roadTrafficMode, setRoadTrafficMode] = useState("live");
  const [roadTrafficUpdatedAt, setRoadTrafficUpdatedAt] = useState(null);
  const [roadFeatures, setRoadFeatures] = useState([]);
  const [routes, setRoutes] = useState([]);
  const [routeNotice, setRouteNotice] = useState(null);
  const [routeError, setRouteError] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const [recommendedIndex, setRecommendedIndex] = useState(0);
  const [activeQuoteId, setActiveQuoteId] = useState(null);
  const [navigationEnding, setNavigationEnding] = useState(false);
  const [history, setHistory] = useState([]);
  const [historyExpanded, setHistoryExpanded] = useState(false);
  const [equity, setEquityValue] = useState(0);
  const [toast, setToast] = useState("");
  const [mapExpanded, setMapExpanded] = useState(false);
  const [mapReady, setMapReady] = useState(false);

  const mapElementRef = useRef(null);
  const mapRef = useRef(null);
  const markerRefs = useRef({ from: null, to: null });
  const clickStepRef = useRef(0);
  const fitRoutesRef = useRef(false);
  const routeLoadingRef = useRef(false);
  const toastTimerRef = useRef(null);
  const activeQuoteRef = useRef(null);
  activeQuoteRef.current = activeQuoteId;

  const showToast = useCallback(message => {
    setToast(message);
    window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(""), 3500);
  }, []);

  const routeInfo = useMemo(() => routes.map(route => ({ route })), [routes]);

  const setMapPoint = useCallback((key, latlng, label) => {
    setCoordinates(current => ({ ...current, [key]: latlng }));
    setAddresses(current => ({ ...current, [key]: label }));
    const map = mapRef.current;
    if (!map) return;
    if (markerRefs.current[key]) markerRefs.current[key].remove();
    markerRefs.current[key] = new Marker({
      color: key === "from" ? "#2fbf71" : "#e5534b",
    }).setLngLat([latlng[1], latlng[0]]).addTo(map);
  }, []);

  const refreshSide = useCallback(async uid => {
    try {
      const [nextEquity, trips] = await Promise.all([getEquity(), getTrips(uid)]);
      setEquityValue(nextEquity);
      setHistory(trips);
    } catch {
      showToast("Could not load your trip history.");
    }
  }, [showToast]);

  useEffect(() => observeAuthState(setUser), []);

  useEffect(() => {
    setHistoryExpanded(false);
    if (user?.id) {
      setRoutes([]);
      setRouteNotice(null);
      setActiveQuoteId(null);
      setActiveIndex(0);
      setRecommendedIndex(0);
      void refreshSide(user.id);
    } else {
      setHistory([]);
      setEquityValue(0);
      setRoutes([]);
      setRouteNotice(null);
      setActiveQuoteId(null);
    }
  }, [user?.id, refreshSide]);

  useEffect(() => {
    if (!user || !mapElementRef.current) return undefined;

    const mapTilerKey = import.meta.env.VITE_MAPTILER_API_KEY?.trim();
    if (!mapTilerKey || mapTilerKey === "your_maptiler_api_key_here") {
      showToast("Set VITE_MAPTILER_API_KEY in FRONTEND/.env.local to load the map.");
      return undefined;
    }

    setMapReady(false);
    let disposed = false;
    let loadVisibleRoads = null;
    let trafficReloadTimer = null;
    let unsubscribeRoadUpdates = () => {};
    let latestRoadRequest = 0;
    const map = new MapLibreMap({
      container: mapElementRef.current,
      style: `https://api.maptiler.com/maps/streets-v4/style.json?key=${encodeURIComponent(mapTilerKey)}`,
      center: [77.5946, 12.9716],
      zoom: 12,
    });
    mapRef.current = map;
    map.addControl(new NavigationControl(), "top-right");

    map.once("load", () => {
      if (disposed) return;
      map.addSource("road-segments", { type: "geojson", data: EMPTY_FEATURE_COLLECTION });
      map.addLayer({
        id: "road-segments-lines",
        type: "line",
        source: "road-segments",
        layout: { "line-cap": "round", "line-join": "round", visibility: "none" },
        paint: {
          "line-color": [
            "case",
            ["==", ["get", "active_vehicles"], 0], "#98a2ad",
            ["<", ["/", ["get", "active_vehicles"], ["max", ["get", "capacity"], 1]], 0.35], "#22c55e",
            ["<", ["/", ["get", "active_vehicles"], ["max", ["get", "capacity"], 1]], 0.85], "#eab308",
            "#ef4444",
          ],
          "line-width": ["interpolate", ["linear"], ["zoom"], 10, 0.8, 16, 2.5],
          "line-opacity": 0.68,
        },
      });
      map.addSource("routes", { type: "geojson", data: EMPTY_FEATURE_COLLECTION });
      map.addLayer({
        id: "routes-casing",
        type: "line",
        source: "routes",
        layout: { "line-cap": "round", "line-join": "round" },
        paint: {
          "line-color": "#ffffff",
          "line-width": ["case", ["==", ["get", "index"], 0], 12, 9],
          "line-opacity": 0.95,
        },
      });
      map.addLayer({
        id: "routes-line",
        type: "line",
        source: "routes",
        layout: { "line-cap": "round", "line-join": "round" },
        paint: {
          "line-color": ["get", "color"],
          "line-width": ["case", ["==", ["get", "index"], 0], 7, 4],
          "line-opacity": ["case", ["==", ["get", "index"], 0], 1, 0.55],
        },
      });
      map.on("click", "routes-line", event => {
        const index = Number(event.features?.[0]?.properties?.index);
        if (Number.isInteger(index)) setActiveIndex(index);
      });

      loadVisibleRoads = async () => {
        const requestId = ++latestRoadRequest;
        const bounds = map.getBounds();
        try {
          const geojson = await loadRoads({
            west: bounds.getWest(),
            south: bounds.getSouth(),
            east: bounds.getEast(),
            north: bounds.getNorth(),
          });
          if (disposed || requestId !== latestRoadRequest) return;
          setRoadFeatures(geojson.features);
          setRoadCount(geojson.features.length);
          setRoadTrafficMode(geojson.traffic_mode || "live");
          setRoadTrafficUpdatedAt(geojson.traffic_updated_at || null);
        } catch (error) {
          if (!disposed) showToast(error.message || "Could not load road traffic.");
        }
      };
      map.on("moveend", loadVisibleRoads);
      unsubscribeRoadUpdates = subscribeToRoadTraffic(() => {
        if (disposed || !loadVisibleRoads) return;
        window.clearTimeout(trafficReloadTimer);
        trafficReloadTimer = window.setTimeout(() => void loadVisibleRoads(), 300);
      });
      void loadVisibleRoads();
      setMapReady(true);
    });

    const onMapClick = async event => {
      if (activeQuoteRef.current) return;
      if (map.getLayer("routes-line") && map.queryRenderedFeatures(event.point, { layers: ["routes-line"] }).length) return;
      const key = clickStepRef.current % 2 === 0 ? "from" : "to";
      clickStepRef.current += 1;
      const latlng = [event.lngLat.lat, event.lngLat.lng];
      setMapPoint(key, latlng, await reverseGeocode(latlng));
    };
    map.on("click", onMapClick);
    const resizeTimer = window.setTimeout(() => map.resize(), 50);

    return () => {
      disposed = true;
      window.clearTimeout(resizeTimer);
      window.clearTimeout(trafficReloadTimer);
      map.off("click", onMapClick);
      if (loadVisibleRoads) map.off("moveend", loadVisibleRoads);
      unsubscribeRoadUpdates();
      Object.values(markerRefs.current).forEach(marker => marker?.remove());
      map.remove();
      mapRef.current = null;
      markerRefs.current = { from: null, to: null };
      setMapReady(false);
      setRoadCount(0);
      setRoadFeatures([]);
      setRoadTrafficMode("live");
      setRoadTrafficUpdatedAt(null);
      setRoutes([]);
      setRouteNotice(null);
    };
  }, [user?.id, setMapPoint, showToast]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    const routeGeometry = routeInfo[activeIndex]?.route.geometry;
    const visibleFeatures = routeGeometry
      ? roadFeatures.filter(feature => isRoadNearRoute(feature.geometry, routeGeometry))
      : [];
    map.getSource("road-segments")?.setData({ type: "FeatureCollection", features: visibleFeatures });
    map.setLayoutProperty("road-segments-lines", "visibility", showLiveRoads && visibleFeatures.length ? "visible" : "none");
    setRoadCount(visibleFeatures.length);
  }, [showLiveRoads, mapReady, roadFeatures, routeInfo, activeIndex]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;

    const features = routeInfo.map((info, index) => ({
      type: "Feature",
      properties: { index, color: COLORS[index % COLORS.length] },
      geometry: info.route.geometry,
    }));
    map.getSource("routes")?.setData({ type: "FeatureCollection", features });
    map.setPaintProperty("routes-casing", "line-width", ["case", ["==", ["get", "index"], activeIndex], 12, 9]);
    map.setPaintProperty("routes-line", "line-width", ["case", ["==", ["get", "index"], activeIndex], 7, 4]);
    map.setPaintProperty("routes-line", "line-opacity", ["case", ["==", ["get", "index"], activeIndex], 1, 0.55]);

    if (fitRoutesRef.current && routeInfo.length) {
      const coordinates = routeInfo[activeIndex]?.route.geometry.coordinates || routeInfo[0].route.geometry.coordinates;
      if (coordinates.length) {
        const bounds = new LngLatBounds(coordinates[0], coordinates[0]);
        coordinates.forEach(coordinate => bounds.extend(coordinate));
        map.fitBounds(bounds, { padding: 60, maxZoom: 15 });
      }
      fitRoutesRef.current = false;
    }
  }, [routeInfo, activeIndex, mapReady]);

  useEffect(() => {
    if (!mapExpanded) return undefined;
    const resizeTimer = window.setTimeout(() => mapRef.current?.resize(), 50);
    return () => window.clearTimeout(resizeTimer);
  }, [mapExpanded]);

  useEffect(() => {
    const onKeyDown = event => {
      if (event.key === "Escape") setMapExpanded(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => () => window.clearTimeout(toastTimerRef.current), []);

  const requestRoutes = useCallback(async (from, to, fromAddress = "", toAddress = "") => {
    const result = await fetchRoutes(from, to, { from: fromAddress, to: toAddress });
    fitRoutesRef.current = true;
    const nextRoutes = result.routes?.length ? result.routes : [result.route];
    const nextRecommendedIndex = Math.min(result.recommended_route_index || 0, nextRoutes.length - 1);
    setActiveIndex(nextRecommendedIndex);
    setRecommendedIndex(nextRecommendedIndex);
    setActiveQuoteId(result.quote_id);
    setRoutes(nextRoutes);
    setRouteNotice(result);
    setRouteError("");
    setEquityValue(result.rolling_equity);
  }, []);

  async function handleGetDirections() {
    if (routeLoadingRef.current || activeQuoteId) return;
    routeLoadingRef.current = true;
    setRouteLoading(true);
    setRouteError("");
    try {
      let from = coordinates.from;
      let to = coordinates.to;
      let fromAddress = addresses.from.trim();
      let toAddress = addresses.to.trim();
      if (!from && addresses.from.trim()) {
        const result = await geocode(addresses.from.trim());
        from = result.latlng;
        fromAddress = result.label;
        setMapPoint("from", result.latlng, result.label);
      }
      if (!to && addresses.to.trim()) {
        const result = await geocode(addresses.to.trim());
        to = result.latlng;
        toAddress = result.label;
        setMapPoint("to", result.latlng, result.label);
      }
      if (!from || !to) {
        showToast("Pick a start and a destination first.");
        return;
      }
      await requestRoutes(from, to, fromAddress, toAddress);
    } catch (error) {
      const message = error.message || "Could not find a route.";
      setRouteError(message);
      showToast(message);
    } finally {
      routeLoadingRef.current = false;
      setRouteLoading(false);
    }
  }

  async function handleCheckpointRoute(preset) {
    if (routeLoadingRef.current || activeQuoteId) return;
    routeLoadingRef.current = true;
    setRouteLoading(true);
    setRouteError("");
    setMapPoint("from", preset.from.point, preset.from.name);
    setMapPoint("to", preset.to.point, preset.to.name);
    try {
      await requestRoutes(preset.from.point, preset.to.point, preset.from.name, preset.to.name);
    } catch (error) {
      const message = error.message || "Could not find a route.";
      setRouteError(message);
      showToast(message);
    } finally {
      routeLoadingRef.current = false;
      setRouteLoading(false);
    }
  }

  function handleAddressChange(key, value) {
    setAddresses(current => ({ ...current, [key]: value }));
    setCoordinates(current => ({ ...current, [key]: null }));
  }

  function handleSwap() {
    if (activeQuoteId) return;
    if (!coordinates.from || !coordinates.to) return;
    const oldFrom = { coordinate: coordinates.from, label: addresses.from };
    const oldTo = { coordinate: coordinates.to, label: addresses.to };
    setMapPoint("from", oldTo.coordinate, oldTo.label);
    setMapPoint("to", oldFrom.coordinate, oldFrom.label);
  }

  async function handleEndNavigation() {
    if (!activeQuoteId || navigationEnding) return;
    setNavigationEnding(true);
    try {
      const result = await finishNavigation(activeQuoteId);
      setActiveQuoteId(null);
      setAddresses({ from: "", to: "" });
      setCoordinates({ from: null, to: null });
      Object.values(markerRefs.current).forEach(marker => marker?.remove());
      markerRefs.current = { from: null, to: null };
      clickStepRef.current = 0;
      setRoutes([]);
      setRouteNotice(null);
      setRouteError("");
      setActiveIndex(0);
      setRecommendedIndex(0);
      if (user?.id) await refreshSide(user.id);
      const updatedScore = Number(result.rolling_equity);
      if (Number.isFinite(updatedScore)) setEquityValue(updatedScore);
      const equityDelta = Number(result.equity_delta || 0);
      showToast(`Trip saved · ${equityDelta > 0 ? "+" : ""}${equityDelta} equity · score ${updatedScore}.`);
    } catch (error) {
      showToast(error.message || "Could not end this navigation.");
    } finally {
      setNavigationEnding(false);
    }
  }

  async function handleHistorySelect(trip) {
    if (activeQuoteId) return;
    if (!trip.fromLL || !trip.toLL) return;
    setMapPoint("from", trip.fromLL, trip.from || "Start");
    setMapPoint("to", trip.toLL, trip.to || "Destination");
    try {
      await requestRoutes(trip.fromLL, trip.toLL, trip.from, trip.to);
    } catch (error) {
      const message = error.message || "Could not load that route.";
      setRouteError(message);
      showToast(message);
    }
  }

  async function handleAuthSubmit(event) {
    event.preventDefault();
    setAuthError("");
    const form = new FormData(event.currentTarget);
    try {
      const email = String(form.get("email")).trim();
      const password = String(form.get("password"));
      if (signup) {
        await signUpWithEmail(email, password);
      } else {
        await signInWithEmail(email, password);
      }
    } catch (error) {
      setAuthError(friendlyAuthError(error));
    }
  }

  async function handleGoogleSignIn() {
    setAuthError("");
    try {
      await signInWithGoogle();
    } catch (error) {
      setAuthError(friendlyAuthError(error));
    }
  }

  async function handleSignOut() {
    try {
      await signOut();
    } catch (error) {
      showToast(error.message || "Could not sign out.");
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
          <div className="user"><a className="btn small" href="/admin">Admin</a><span>{user?.email}</span><button className="btn small" onClick={handleSignOut}>Sign out</button></div>
        </header>

        <aside className="panel left">
          <h3>Directions</h3>
          <label>From<input value={addresses.from} placeholder="Search or click the map" disabled={!!activeQuoteId} onChange={event => handleAddressChange("from", event.target.value)} /></label>
          <label>To<input value={addresses.to} placeholder="Search or click the map" disabled={!!activeQuoteId} onChange={event => handleAddressChange("to", event.target.value)} /></label>
          <div className="row">
            <button className="btn primary" onClick={handleGetDirections} disabled={routeLoading || !!activeQuoteId}>{routeLoading ? "Finding route…" : activeQuoteId ? "Navigation active" : "Get directions"}</button>
            <button className="btn" onClick={handleSwap} disabled={!!activeQuoteId} title="Swap" aria-label="Swap start and destination">⇄</button>
          </div>
          {activeQuoteId && <div className="navigation-control">
            <p className="muted small-t">Assigned route active. Alternative cards preview other paths; your assigned route remains in use.</p>
            <button className="btn end-navigation" onClick={handleEndNavigation} disabled={navigationEnding}>
              {navigationEnding ? "Saving trip…" : "End navigation"}
            </button>
          </div>}

          <h3>Live road traffic</h3>
          <label className="check"><input type="checkbox" checked={showLiveRoads} onChange={event => setShowLiveRoads(event.target.checked)} />Show congestion colors</label>
          <p className="muted small-t">
            {roadCount.toLocaleString()} road segments in view. {roadTrafficMode === "tomtom"
              ? `Fresh TomTom samples are used where available; other roads use estimated 5–60% loads. Latest sync ${roadTrafficUpdatedAt ? new Date(roadTrafficUpdatedAt).toLocaleTimeString() : "just now"}.`
              : roadTrafficMode === "simulated"
                ? "Estimated road loads of 5–60% are used; assigned trips add app vehicle counts."
                : roadTrafficMode === "tomtom_pending"
                  ? "Waiting for TomTom samples; roads without fresh feed use estimated 5–60% loads."
                  : "Live traffic is unavailable; estimated road loads and app vehicle counts are used."}
          </p>

          <h3>Try a checkpoint route</h3>
          <p className="muted small-t">These sample trips start and end near TomTom checkpoints. Unmonitored road segments use estimated loads.</p>
          <div className="preset-routes">
            {CHECKPOINT_ROUTE_PRESETS.map(preset => (
              <button
                key={`${preset.from.name}-${preset.to.name}`}
                className="btn preset-route"
                onClick={() => void handleCheckpointRoute(preset)}
                disabled={routeLoading || !!activeQuoteId}
              >
                {routeLoading ? "Finding route…" : `${preset.from.name} → ${preset.to.name}`}
              </button>
            ))}
          </div>

          <h3>Trip history</h3>
          <ul className="history">
            {history.length === 0
              ? <li className="muted">No routes yet. Your assigned routes appear here.</li>
              : history.slice(0, historyExpanded ? 10 : 3).map((trip, index) => (
                <li key={`${trip.createdAt || "trip"}-${index}`} onClick={() => !activeQuoteId && handleHistorySelect(trip)} aria-disabled={!!activeQuoteId}>
                  {(trip.from || "").split(",")[0]} → {(trip.to || "").split(",")[0]} · {trip.minutes} min · {trip.routeRank === 3 ? "3rd" : trip.routeRank === 2 ? "2nd" : "shortest"} · {trip.equityDelta > 0 ? "+" : ""}{trip.equityDelta} equity
                </li>
              ))}
          </ul>
          {history.length > 3 && <button className="btn history-toggle" aria-expanded={historyExpanded} onClick={() => setHistoryExpanded(value => !value)}>
            {historyExpanded ? "Show less" : `Show more (${history.length - 3})`}
          </button>}
        </aside>

        <main className={`map-wrap${mapExpanded ? " expanded" : ""}`} id="map-wrap">
          <div id="map" ref={mapElementRef} />
          <button className="btn map-btn" onClick={() => setMapExpanded(value => !value)} aria-label={mapExpanded ? "Exit full map" : "Enlarge map"}>
            {mapExpanded ? "Exit full map" : "Enlarge map"}
          </button>
          <div className={`toast${toast ? " show" : ""}`} role="status">{toast}</div>
        </main>

        <aside className="panel right">
          <h3>Route options</h3>
          <div className="routes">
            {routeError && <div className="route-message route-error"><b>Route request failed</b><p>{routeError}</p></div>}
            {routeInfo.length === 0
              ? <p className="muted">Choose a start and destination to request a route. Traffic colors appear near the route.</p>
              : <>
                {routeInfo.map((info, index) => (
                  <div
                    className={`route${index === activeIndex ? " active" : ""}${index === recommendedIndex ? " assigned" : ""}`}
                    key={`${info.route.distance}-${index}`}
                    style={{ borderLeftColor: COLORS[index % COLORS.length] }}
                    onClick={() => setActiveIndex(index)}
                  >
                    <span className={`route-badge${index === recommendedIndex ? " assigned" : index === activeIndex ? " previewing" : ""}`}>
                      {index === recommendedIndex ? "ASSIGNED TO YOU" : index === activeIndex ? "PREVIEWING" : "ALTERNATIVE"}
                    </span>
                    <b>{index === 0 ? "Shortest route · " : `${index + 1}${index === 1 ? "nd" : "rd"}-fastest · `}{Math.round(info.route.duration / 60)} min · {(info.route.distance / 1000).toFixed(1)} km</b>
                    <small>{index === recommendedIndex
                      ? routeNotice?.assignment_reason || "This route is assigned based on its current road load."
                      : "Alternative route. Click to preview its load and travel time."}</small>
                    <span className={`route-load${info.route.is_congested ? " congested" : ""}`}>
                      Route average: {Math.round((info.route.average_utilization || 0) * 100)}%
                      {` · peak road: ${Math.round((info.route.max_utilization || 0) * 100)}%`}
                    </span>
                    <span className="route-source">
                      {info.route.live_segment_count || 0} TomTom segments · {info.route.estimated_segment_count || 0} estimated
                    </span>
                  </div>
                ))}
                {routeNotice && <div className="route-message">
                  <b>Traffic-aware routing</b>
                  <p>{routeNotice.reason}</p>
                  {routeNotice.eta_minutes > routeNotice.fastest_eta_minutes && <small>Uncongested fastest estimate: {routeNotice.fastest_eta_minutes} min.</small>}
                </div>}
                <p className="muted small-t">Your assigned route and equity change are recorded when you end navigation. Alternative routes are available to preview.</p>
              </>
            }
          </div>
          <h3>Rolling equity</h3>
          <p className="score">{equity}</p>
          <p className="muted small-t">Your 30-day equity score is {equity} and cannot go below zero. If the quickest route averages over 35% load, load balancing usually assigns the second-fastest route. Scores above 5 get a 20% chance to keep the quickest route.</p>
        </aside>
      </div>
    </>
  );
}
