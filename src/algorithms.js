// Pure functions: no DOM, no network. Easy to unit-test or move to a server.

export const haversine = (a, b) => {
  const R = 6371000, rad = x => x * Math.PI / 180;
  const dLat = rad(b[0] - a[0]), dLng = rad(b[1] - a[1]);
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(rad(a[0])) * Math.cos(rad(b[0])) * Math.sin(dLng / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(h));
};

// Congestion (0..1) at a point from sample zones, scaled by hour of day.
export function congestionAt(pt, traffic, hour) {
  const hf = traffic.hourly[hour] ?? 0.3;
  let worst = 0;
  for (const z of traffic.zones) {
    const d = haversine(pt, [z.lat, z.lng]);
    if (d < z.radius) worst = Math.max(worst, z.peak * (1 - d / z.radius * 0.5));
  }
  return Math.min(1, worst * hf + 0.05 * hf);
}

// Average congestion along a route (coords: [[lat,lng],...]).
export function routeCongestion(coords, traffic, hour, step = 10) {
  let sum = 0, n = 0;
  for (let i = 0; i < coords.length; i += step) { sum += congestionAt(coords[i], traffic, hour); n++; }
  return n ? sum / n : 0;
}

// BPR travel-time function: t = t0 * (1 + 0.15 (v/c)^4)
export const bpr = (t0, v, c) => t0 * (1 + 0.15 * (v / c) ** 4);
// Marginal system cost d/dv [v * t(v)] – what "System Optimum" minimises.
const marginal = (t0, v, c) => t0 * (1 + 0.75 * (v / c) ** 4);

// Split `cars` across routes. routes: [{t0 (sec), capacity (cars)}]
// mode "system": assign each car to least marginal cost (city optimum)
// mode "user": assign each car to least own travel time (everyone takes "fastest")
export function splitCohort(routes, cars, mode = "system") {
  const load = routes.map(() => 0);
  const cost = mode === "system" ? marginal : bpr;
  for (let i = 0; i < cars; i++) {
    let best = 0, bestC = Infinity;
    routes.forEach((r, k) => {
      const c = cost(r.t0, load[k] + 1, r.capacity);
      if (c < bestC) { bestC = c; best = k; }
    });
    load[best]++;
  }
  const times = routes.map((r, k) => bpr(r.t0, load[k], r.capacity));
  const total = load.reduce((s, v, k) => s + v * times[k], 0);
  return { load, times, avg: total / cars };
}

// Leaky bucket: caps how many cars may be diverted into one neighbourhood per minute.
export class LeakyBucket {
  constructor(capacity = 15, perMinute = 15) { this.cap = capacity; this.rate = perMinute / 60000; this.level = 0; this.t = Date.now(); }
  tryDivert() {
    const now = Date.now();
    this.level = Math.max(0, this.level - (now - this.t) * this.rate); this.t = now;
    if (this.level + 1 > this.cap) return false;
    this.level++; return true;
  }
}

// Rolling Equity Score: detours earn credit, express rides spend it. Decays so it stays "rolling".
export function updateEquity(score, extraSeconds) {
  const decayed = score * 0.95;
  return Math.max(0, Math.round(decayed + extraSeconds / 60 * 10));
}

// Mid-trip check: compare predicted vs actual speed on the next segment.
export const needsBypass = (predictedKmh, actualKmh, threshold = 0.5) => actualKmh < predictedKmh * threshold;
