import { supabase } from "./supabase.js";
import { auth } from "./firebase.js";

const apiBaseUrl = (import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
const DEFAULT_API_TIMEOUT_MS = 30000;
const COLD_START_API_TIMEOUT_MS = 120000;
const NOMINATIM_MIN_INTERVAL_MS = 1100;
const geocodeCache = new Map();
let lastNominatimRequestAt = 0;
let nominatimQueue = Promise.resolve();

async function authHeaders() {
  const token = await auth.currentUser?.getIdToken();
  if (!token) throw new Error("Sign in again to use the routing service.");
  return { Authorization: `Bearer ${token}` };
}

async function requestJson(url, options = {}) {
  let response;
  const controller = new AbortController();
  const timeout = window.setTimeout(
    () => controller.abort(),
    options.timeoutMs ?? DEFAULT_API_TIMEOUT_MS,
  );
  const { timeoutMs: _timeoutMs, ...fetchOptions } = options;
  try {
    response = await fetch(url, { ...fetchOptions, signal: controller.signal });
  } catch (error) {
    if (error.name === "AbortError") {
      throw new Error(
        "The backend is taking longer than expected. Render's free service may be waking from sleep, or this route may need more time. Please wait briefly and try again.",
      );
    }
    if (error instanceof TypeError) {
      const apiOrigin = new URL(url).origin;
      throw new Error(
        `The routing API at ${apiOrigin} could not be reached. Start the FastAPI backend and check its database connection.`,
      );
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || data.message || "The backend request failed.");
  return data;
}

// ---- Routing and live roads (FastAPI; Firebase ID token is verified by the backend)
export async function fetchRoutes(from, to, addresses = {}) {
  const headers = await authHeaders();
  const result = await requestJson(`${apiBaseUrl}/api/route`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify({
      start_lon: from[1],
      start_lat: from[0],
      end_lon: to[1],
      end_lat: to[0],
      from_address: addresses.from || "",
      to_address: addresses.to || "",
    }),
    timeoutMs: COLD_START_API_TIMEOUT_MS,
  });

  const toRoute = candidate => ({
    ...candidate,
    geometry: candidate.route_geojson,
    duration: candidate.eta_seconds,
    distance: candidate.distance_m,
    legs: [{ steps: [] }],
  });
  const routes = (result.routes || []).map(toRoute);
  const route = routes[0] || toRoute(result);
  return { ...result, routes: routes.length ? routes : [route], route };
}

export async function finishNavigation(quoteId) {
  const headers = await authHeaders();
  return requestJson(`${apiBaseUrl}/api/navigation/end`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify({ quote_id: quoteId }),
  });
}

export async function loadRoads(bounds) {
  const headers = await authHeaders();
  const params = new URLSearchParams({
    west: String(bounds.west),
    south: String(bounds.south),
    east: String(bounds.east),
    north: String(bounds.north),
  });
  return requestJson(`${apiBaseUrl}/api/roads?${params}`, {
    headers,
    timeoutMs: COLD_START_API_TIMEOUT_MS,
  });
}

export async function updateRoadCapacity(segmentId, capacity) {
  const headers = await authHeaders();
  return requestJson(`${apiBaseUrl}/api/roads/${segmentId}/capacity`, {
    method: "PATCH",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify({ capacity }),
  });
}

export function subscribeToRoadTraffic(onUpdate) {
  const channel = supabase
    .channel("road-segments-live")
    .on(
      "postgres_changes",
      { event: "UPDATE", schema: "public", table: "road_segments" },
      payload => onUpdate(payload.new),
    )
    .subscribe();

  return () => { void supabase.removeChannel(channel); };
}

function wait(ms) {
  return new Promise(resolve => window.setTimeout(resolve, ms));
}

async function searchNominatim(query) {
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const elapsed = Date.now() - lastNominatimRequestAt;
    if (elapsed < NOMINATIM_MIN_INTERVAL_MS) await wait(NOMINATIM_MIN_INTERVAL_MS - elapsed);
    lastNominatimRequestAt = Date.now();

    const params = new URLSearchParams({
      format: "jsonv2",
      limit: "1",
      q: query,
      countrycodes: "in",
      viewbox: "77.35,13.15,77.78,12.75",
      "accept-language": "en",
    });
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 12000);
    let response;
    try {
      response = await fetch(`https://nominatim.openstreetmap.org/search?${params}`, { signal: controller.signal });
    } catch (error) {
      if (error.name === "AbortError") throw new Error("Address lookup timed out. Try a shorter address or select the location on the map.");
      if (error instanceof TypeError) throw new Error("Address lookup could not reach the geocoding service. Try again or select the location on the map.");
      throw error;
    } finally {
      window.clearTimeout(timeout);
    }

    if (response.ok) return response.json();
    if (response.status !== 429 && response.status < 500) {
      throw new Error("The address lookup service rejected the request. Try a shorter address or select the location on the map.");
    }
    if (attempt === 2) throw new Error("Address lookup is temporarily busy. Wait a few seconds or select the location on the map.");

    const retryAfter = Number(response.headers.get("Retry-After")) * 1000;
    await wait(Math.max(retryAfter || 0, NOMINATIM_MIN_INTERVAL_MS * (attempt + 1)));
  }
  return [];
}

// ---- Geocoding. Queue searches to stay under Nominatim's one-request-per-second limit.
export async function geocode(text) {
  const query = text.trim();
  const cacheKey = query.toLocaleLowerCase();
  const cached = geocodeCache.get(cacheKey);
  if (cached && cached.expiresAt > Date.now()) return cached.value;

  const task = nominatimQueue.then(() => searchNominatim(query));
  nominatimQueue = task.then(() => undefined, () => undefined);
  const result = (await task)[0];
  if (!result) throw new Error(`Could not find "${text}"`);
  const value = { latlng: [+result.lat, +result.lon], label: result.display_name };
  geocodeCache.set(cacheKey, { value, expiresAt: Date.now() + 10 * 60 * 1000 });
  return value;
}

export async function reverseGeocode([lat, lng]) {
  try {
    const response = await fetch(
      `https://nominatim.openstreetmap.org/reverse?format=json&lat=${lat}&lon=${lng}`,
    );
    if (!response.ok) throw new Error("Reverse geocoding failed.");
    return (await response.json()).display_name || `${lat.toFixed(4)}, ${lng.toFixed(4)}`;
  } catch {
    return `${lat.toFixed(4)}, ${lng.toFixed(4)}`;
  }
}

// ---- Per-user trip history and rolling equity
export async function getTrips(userId) {
  const { data, error } = await supabase
    .from("trip_history")
    .select("id,from_address,to_address,start_lon,start_lat,end_lon,end_lat,distance_m,eta_seconds,equity_delta,route_rank,reason,message,created_at")
    .eq("user_id", userId)
    .order("created_at", { ascending: false })
    .limit(10);

  if (error) throw error;
  return data.map(row => ({
    id: row.id,
    from: row.from_address,
    to: row.to_address,
    fromLL: [row.start_lat, row.start_lon],
    toLL: [row.end_lat, row.end_lon],
    minutes: Math.round(row.eta_seconds / 60),
    km: Number((row.distance_m / 1000).toFixed(1)),
    equityDelta: Number(row.equity_delta || 0),
    routeRank: Number(row.route_rank || 1),
    reason: row.reason,
    message: row.message,
    createdAt: Date.parse(row.created_at),
  }));
}

export async function getEquity() {
  const { data, error } = await supabase.rpc("get_rolling_equity");

  if (error) throw error;
  return Number(data || 0);
}
