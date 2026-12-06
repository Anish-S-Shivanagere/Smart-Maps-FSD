from __future__ import annotations

import asyncio
import heapq
import json
import logging
import math
import os
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import UUID

import networkx as nx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field
from tomtom_sync import (
    BENGALURU_CHECKPOINTS,
    TomTomSyncResult,
    expire_stale_tomtom_rows,
    sync_tomtom_batch,
)


BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env")

FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "").strip()
DATABASE_URL = os.getenv("SUPABASE_DB_URL", "").strip()
TOMTOM_API_KEY = os.getenv("TOMTOM_API_KEY", "").strip()
FRONTEND_ORIGINS = [
    origin.strip()
    for origin in os.getenv("FRONTEND_ORIGIN", "http://localhost:5173").split(",")
    if origin.strip()
]
EQUITY_WINDOW_DAYS = 30
ROUTE1_CONGESTION_THRESHOLD = 0.75
LONGITUDE_SCALE = math.cos(math.radians(13.0))
SIMULATE_TRAFFIC = (
    not TOMTOM_API_KEY
    and os.getenv("SIMULATE_TRAFFIC", "true").strip().lower() in {"1", "true", "yes", "on"}
)
TOMTOM_SYNC_INTERVAL_SECONDS = max(60, int(os.getenv("TOMTOM_SYNC_INTERVAL_SECONDS", "900")))
TOMTOM_BATCH_SIZE = max(1, min(15, int(os.getenv("TOMTOM_BATCH_SIZE", "5"))))
TOMTOM_STALE_AFTER_MINUTES = max(30, int(os.getenv("TOMTOM_STALE_AFTER_MINUTES", "120")))
TRAFFIC_ZONE_PRESSURE = {
    "central": 1.0,
    "east": 0.82,
    "south": 0.72,
    "north": 0.68,
    "west": 0.58,
    "outer": 0.38,
}
TRAFFIC_VARIATION = (0.0, 0.22, 0.38, 0.55, 0.72, 0.88, 1.0, 1.2, 1.45, 1.7)

logger = logging.getLogger("smart_maps.api")
bearer_auth = HTTPBearer(auto_error=False)
pool: ConnectionPool | None = None
graph = nx.MultiDiGraph()
node_coords: dict[int, tuple[float, float]] = {}
node_ids: list[int] = []
node_tree: KDNode | None = None
segment_lookup: dict[int, tuple[int, int]] = {}
segment_simulated_ratio: dict[int, float] = {}
weak_component_by_node: dict[int, int] = {}
graph_lock = RLock()
last_tomtom_sync_at: datetime | None = None


@dataclass(slots=True)
class KDNode:
    node_id: int
    x: float
    y: float
    axis: int
    left: KDNode | None = None
    right: KDNode | None = None


def build_kd_tree(points: list[tuple[int, float, float]], depth: int = 0) -> KDNode | None:
    if not points:
        return None
    axis = depth % 2
    points.sort(key=lambda point: point[axis + 1])
    middle = len(points) // 2
    node_id, x, y = points[middle]
    return KDNode(
        node_id=node_id,
        x=x,
        y=y,
        axis=axis,
        left=build_kd_tree(points[:middle], depth + 1),
        right=build_kd_tree(points[middle + 1 :], depth + 1),
    )


def query_kd_tree(root: KDNode, x: float, y: float) -> int:
    target = (x, y)
    best_node = root
    best_distance = (root.x - x) ** 2 + (root.y - y) ** 2

    def search(node: KDNode | None) -> None:
        nonlocal best_node, best_distance
        if node is None:
            return
        distance = (node.x - x) ** 2 + (node.y - y) ** 2
        if distance < best_distance:
            best_node, best_distance = node, distance

        delta = target[node.axis] - (node.x if node.axis == 0 else node.y)
        near, far = (node.left, node.right) if delta < 0 else (node.right, node.left)
        search(near)
        if delta**2 < best_distance:
            search(far)

    search(root)
    return best_node.node_id


def query_kd_tree_nearest(root: KDNode, x: float, y: float, limit: int = 8) -> list[tuple[int, float]]:
    """Return nearest road nodes and their projected distance in metres."""
    nearest: list[tuple[float, int]] = []

    def search(node: KDNode | None) -> None:
        if node is None:
            return
        distance_squared = (node.x - x) ** 2 + (node.y - y) ** 2
        if len(nearest) < limit:
            heapq.heappush(nearest, (-distance_squared, node.node_id))
        elif distance_squared < -nearest[0][0]:
            heapq.heapreplace(nearest, (-distance_squared, node.node_id))

        delta = (x - node.x) if node.axis == 0 else (y - node.y)
        near, far = (node.left, node.right) if delta < 0 else (node.right, node.left)
        search(near)
        max_distance_squared = -nearest[0][0] if len(nearest) == limit else math.inf
        if delta**2 <= max_distance_squared:
            search(far)

    search(root)
    return sorted(
        ((node_id, math.sqrt(-negative_distance) * 111_320) for negative_distance, node_id in nearest),
        key=lambda item: item[1],
    )


def bpr_cost(base_time: float, active: int, capacity: int) -> float:
    ratio = max(active, 0) / max(capacity, 1)
    return base_time * (1.0 + 0.15 * ratio**4)


def simulated_traffic_ratio(segment_id: int, geometry: dict[str, Any], highway: str) -> float:
    """Stable section-based demo traffic for Bengaluru when live traffic is absent."""
    coordinates = geometry.get("coordinates", [])
    if not SIMULATE_TRAFFIC or not coordinates:
        return 0.0

    if coordinates[0] and isinstance(coordinates[0][0], (list, tuple)):
        coordinates = [point for line in coordinates for point in line]
    middle = coordinates[len(coordinates) // 2]
    lon, lat = float(middle[0]), float(middle[1])
    if lat >= 13.0:
        zone = "north"
    elif lat <= 12.94:
        zone = "south"
    elif lon < 77.56:
        zone = "west"
    elif lon > 77.63:
        zone = "east"
    elif 77.56 <= lon <= 77.63:
        zone = "central"
    else:
        zone = "outer"

    zone_index = tuple(TRAFFIC_ZONE_PRESSURE).index(zone)
    variation_index = (segment_id * 37 + zone_index * 17) % len(TRAFFIC_VARIATION)
    road_class_factor = 1.18 if highway in {"motorway", "trunk", "primary", "secondary"} else 0.82
    return round(TRAFFIC_ZONE_PRESSURE[zone] * road_class_factor * TRAFFIC_VARIATION[variation_index], 2)


def route_weight(_u: int, _v: int, edges: dict[int, dict[str, Any]]) -> float:
    return min(edge["weight"] for edge in edges.values())


def base_weight(_u: int, _v: int, edges: dict[int, dict[str, Any]]) -> float:
    return min(edge["base_time"] for edge in edges.values())


def best_edge(u: int, v: int, attribute: str) -> dict[str, Any]:
    candidates = graph[u][v].values()
    return min(candidates, key=lambda edge: edge[attribute])


def require_pool() -> ConnectionPool:
    if pool is None:
        raise HTTPException(status_code=503, detail="The routing database is not ready.")
    return pool


def load_graph() -> None:
    global graph, node_coords, node_ids, node_tree, segment_lookup, segment_simulated_ratio
    global weak_component_by_node, last_tomtom_sync_at
    db_pool = require_pool()
    next_graph = nx.MultiDiGraph()
    next_node_coords: dict[int, tuple[float, float]] = {}
    next_segment_lookup: dict[int, tuple[int, int]] = {}
    next_simulated_ratio: dict[int, float] = {}
    next_weak_components: dict[int, int] = {}

    with db_pool.connection() as connection:
        rows = connection.execute(
            """
            SELECT id, u, v, base_time_sec, length_m, capacity, active_vehicles, highway,
                   tomtom_vehicles, user_vehicles, tomtom_congestion_ratio,
                   tomtom_current_speed,
                   tomtom_free_flow_speed, tomtom_confidence, last_tomtom_sync,
                   ST_AsGeoJSON(geom)::json AS geojson,
                   ST_X(ST_StartPoint(geom)) AS u_lon,
                   ST_Y(ST_StartPoint(geom)) AS u_lat,
                   ST_X(ST_EndPoint(geom)) AS v_lon,
                   ST_Y(ST_EndPoint(geom)) AS v_lat
            FROM public.road_segments
            WHERE geom IS NOT NULL
            """
        ).fetchall()

    for row in rows:
        segment_id = int(row["id"])
        start_node = int(row["u"])
        end_node = int(row["v"])
        base_time = float(row["base_time_sec"])
        capacity = max(int(row["capacity"]), 1)
        live_active = max(int(row["active_vehicles"]), 0)
        geometry = row["geojson"]
        if isinstance(geometry, str):
            geometry = json.loads(geometry)

        next_node_coords[start_node] = (float(row["u_lon"]), float(row["u_lat"]))
        next_node_coords[end_node] = (float(row["v_lon"]), float(row["v_lat"]))
        next_segment_lookup[segment_id] = (start_node, end_node)
        traffic_ratio = simulated_traffic_ratio(segment_id, geometry, str(row["highway"] or ""))
        simulated_active = round(capacity * traffic_ratio)
        active = live_active + simulated_active
        segment_sync = row["last_tomtom_sync"]
        next_simulated_ratio[segment_id] = traffic_ratio
        next_graph.add_edge(
            start_node,
            end_node,
            key=segment_id,
            segment_id=segment_id,
            base_time=base_time,
            length_m=float(row["length_m"]),
            capacity=capacity,
            active=active,
            live_active=live_active,
            simulated_active=simulated_active,
            simulated_ratio=traffic_ratio,
            tomtom_vehicles=max(int(row["tomtom_vehicles"]), 0),
            user_vehicles=max(int(row["user_vehicles"]), 0),
            tomtom_congestion_ratio=row["tomtom_congestion_ratio"],
            tomtom_current_speed=row["tomtom_current_speed"],
            tomtom_free_flow_speed=row["tomtom_free_flow_speed"],
            tomtom_confidence=row["tomtom_confidence"],
            last_tomtom_sync=segment_sync,
            weight=bpr_cost(base_time, active, capacity),
            geometry=geometry,
        )

    for component_id, component_nodes in enumerate(nx.weakly_connected_components(next_graph)):
        for node_id in component_nodes:
            next_weak_components[node_id] = component_id

    with graph_lock:
        graph = next_graph
        node_coords = next_node_coords
        node_ids = sorted(next_node_coords)
        node_tree = build_kd_tree([
            (node, next_node_coords[node][0] * LONGITUDE_SCALE, next_node_coords[node][1])
            for node in node_ids
        ])
        segment_lookup = next_segment_lookup
        segment_simulated_ratio = next_simulated_ratio
        weak_component_by_node = next_weak_components
        last_tomtom_sync_at = max(
            (row["last_tomtom_sync"] for row in rows if row["last_tomtom_sync"] is not None),
            default=None,
        )
    logger.info("Loaded %s road segments across %s nodes", graph.number_of_edges(), graph.number_of_nodes())


def nearest_node(lon: float, lat: float) -> int:
    if not node_ids or node_tree is None:
        raise HTTPException(status_code=503, detail="No road network is loaded.")
    return query_kd_tree(node_tree, lon * LONGITUDE_SCALE, lat)


def nearest_node_candidates(lon: float, lat: float, limit: int = 8) -> list[tuple[int, float]]:
    if not node_ids or node_tree is None:
        raise HTTPException(status_code=503, detail="No road network is loaded.")
    candidates = query_kd_tree_nearest(node_tree, lon * LONGITUDE_SCALE, lat, limit)
    candidates = [candidate for candidate in candidates if candidate[1] <= 250]
    if not candidates:
        raise HTTPException(
            status_code=422,
            detail="A selected point is more than 250 m from a routable road. Move it closer to a road or select it on the map.",
        )
    return candidates


def route_edges(
    path: list[int],
    attribute: str,
    avoided_segments: set[int] | None = None,
    penalty: float = 1.0,
) -> list[dict[str, Any]]:
    avoided_segments = avoided_segments or set()
    return [
        min(
            graph[path[index]][path[index + 1]].values(),
            key=lambda edge: edge[attribute] * (penalty if edge["segment_id"] in avoided_segments else 1.0),
        )
        for index in range(len(path) - 1)
    ]


def penalized_route_weight(avoided_segments: set[int], penalty: float = 8.0):
    def weight(_u: int, _v: int, edges: dict[int, dict[str, Any]]) -> float:
        return min(
            edge["weight"] * (penalty if edge["segment_id"] in avoided_segments else 1.0)
            for edge in edges.values()
        )

    return weight


def connected_route(
    start_lon: float,
    start_lat: float,
    end_lon: float,
    end_lat: float,
) -> tuple[int, int, float, float, list[int]]:
    starts = nearest_node_candidates(start_lon, start_lat)
    ends = nearest_node_candidates(end_lon, end_lat)
    pairs = sorted(
        ((start, end, start_distance, end_distance)
         for start, start_distance in starts
         for end, end_distance in ends),
        key=lambda pair: pair[2] + pair[3],
    )
    attempted_pairs = 0
    for start_node, end_node, start_snap_m, end_snap_m in pairs:
        if start_node == end_node:
            continue
        if weak_component_by_node.get(start_node) != weak_component_by_node.get(end_node):
            continue
        attempted_pairs += 1
        try:
            path = nx.shortest_path(graph, start_node, end_node, weight=route_weight)
            return start_node, end_node, start_snap_m, end_snap_m, path
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            if attempted_pairs >= 16:
                break
    raise HTTPException(
        status_code=404,
        detail="No drivable connection was found within 250 m of both selected points. Move either point slightly along a road and try again.",
    )


def route_coordinates(edges: list[dict[str, Any]]) -> list[list[float]]:
    coordinates: list[list[float]] = []
    for edge in edges:
        segment_geometry = edge["geometry"]
        segment_coords = [list(point[:2]) for point in segment_geometry.get("coordinates", [])]
        if len(segment_coords) < 2:
            continue

        if coordinates:
            last = coordinates[-1]
            first_distance = (last[0] - segment_coords[0][0]) ** 2 + (last[1] - segment_coords[0][1]) ** 2
            last_distance = (last[0] - segment_coords[-1][0]) ** 2 + (last[1] - segment_coords[-1][1]) ** 2
            if last_distance < first_distance:
                segment_coords.reverse()
            if (coordinates[-1][0] - segment_coords[0][0]) ** 2 + (coordinates[-1][1] - segment_coords[0][1]) ** 2 < 1e-12:
                segment_coords = segment_coords[1:]
        coordinates.extend(segment_coords)
    return coordinates


def apply_traffic_rows(rows: list[dict[str, Any]]) -> None:
    with graph_lock:
        for row in rows:
            segment_id = int(row["id"])
            endpoints = segment_lookup.get(segment_id)
            if endpoints is None or not graph.has_edge(*endpoints, key=segment_id):
                continue
            edge = graph[endpoints[0]][endpoints[1]][segment_id]
            edge["live_active"] = max(int(row["active_vehicles"]), 0)
            edge["capacity"] = max(int(row["capacity"]), 1)
            if "tomtom_vehicles" in row:
                edge["tomtom_vehicles"] = max(int(row["tomtom_vehicles"]), 0)
            if "user_vehicles" in row:
                edge["user_vehicles"] = max(int(row["user_vehicles"]), 0)
            if "tomtom_congestion_ratio" in row:
                edge["tomtom_congestion_ratio"] = row["tomtom_congestion_ratio"]
            if "tomtom_current_speed" in row:
                edge["tomtom_current_speed"] = row["tomtom_current_speed"]
            if "tomtom_free_flow_speed" in row:
                edge["tomtom_free_flow_speed"] = row["tomtom_free_flow_speed"]
            if "tomtom_confidence" in row:
                edge["tomtom_confidence"] = row["tomtom_confidence"]
            if "last_tomtom_sync" in row:
                edge["last_tomtom_sync"] = row["last_tomtom_sync"]
            edge["simulated_active"] = round(edge["capacity"] * edge["simulated_ratio"])
            edge["active"] = edge["live_active"] + edge["simulated_active"]
            edge["weight"] = bpr_cost(edge["base_time"], edge["active"], edge["capacity"])


def expire_due_trips() -> None:
    db_pool = require_pool()
    with db_pool.connection() as connection:
        with connection.transaction():
            connection.execute(
                "DELETE FROM public.route_quotes WHERE created_at < NOW() - INTERVAL '7 days'"
            )
            expired = connection.execute(
                """
                SELECT id, segment_ids
                FROM public.active_trips
                WHERE expires_at <= NOW()
                FOR UPDATE SKIP LOCKED
                """
            ).fetchall()
            if not expired:
                return

            segment_ids = [segment_id for trip in expired for segment_id in trip["segment_ids"]]
            changed_rows = connection.execute(
                """
                UPDATE public.road_segments AS roads
                SET user_vehicles = GREATEST(roads.user_vehicles - counts.decrement_by, 0),
                    active_vehicles = roads.tomtom_vehicles
                      + GREATEST(roads.user_vehicles - counts.decrement_by, 0)
                FROM (
                  SELECT segment_id, COUNT(*)::INTEGER AS decrement_by
                  FROM unnest(%s::BIGINT[]) AS items(segment_id)
                  GROUP BY segment_id
                ) AS counts
                WHERE roads.id = counts.segment_id
                RETURNING roads.id, roads.capacity, roads.active_vehicles,
                          roads.tomtom_vehicles, roads.user_vehicles,
                          roads.tomtom_congestion_ratio, roads.tomtom_current_speed,
                          roads.tomtom_free_flow_speed, roads.tomtom_confidence,
                          roads.last_tomtom_sync
                """,
                (segment_ids,),
            ).fetchall()
            trip_ids = [trip["id"] for trip in expired]
            connection.execute("DELETE FROM public.active_trips WHERE id = ANY(%s)", (trip_ids,))
        apply_traffic_rows(changed_rows)


async def expiration_worker() -> None:
    while True:
        try:
            await asyncio.to_thread(expire_due_trips)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("Could not expire active trips; the database pool will retry: %s", error)
        await asyncio.sleep(15)


def current_traffic_mode() -> str:
    if SIMULATE_TRAFFIC:
        return "simulated"
    if not TOMTOM_API_KEY:
        return "unavailable"
    if last_tomtom_sync_at is not None:
        age = datetime.now(timezone.utc) - last_tomtom_sync_at
        if age <= timedelta(minutes=TOMTOM_STALE_AFTER_MINUTES):
            return "tomtom"
    return "tomtom_pending"


async def tomtom_traffic_worker() -> None:
    global last_tomtom_sync_at
    batch_count = math.ceil(len(BENGALURU_CHECKPOINTS) / TOMTOM_BATCH_SIZE)
    batch_index = int(datetime.now(timezone.utc).timestamp() // TOMTOM_SYNC_INTERVAL_SECONDS) % batch_count

    while True:
        try:
            db_pool = require_pool()
            result: TomTomSyncResult = await asyncio.to_thread(
                sync_tomtom_batch,
                db_pool,
                TOMTOM_API_KEY,
                batch_index * TOMTOM_BATCH_SIZE,
                TOMTOM_BATCH_SIZE,
            )
            if result.updated_rows:
                apply_traffic_rows(result.updated_rows)
            if result.latest_sync_at is not None:
                last_tomtom_sync_at = result.latest_sync_at

            stale_rows = await asyncio.to_thread(
                expire_stale_tomtom_rows,
                db_pool,
                TOMTOM_STALE_AFTER_MINUTES,
            )
            if stale_rows:
                apply_traffic_rows(stale_rows)
                logger.info("Cleared %s stale TomTom road samples", len(stale_rows))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("TomTom traffic sync failed; the next scheduled batch will retry")

        batch_index = (batch_index + 1) % batch_count
        await asyncio.sleep(TOMTOM_SYNC_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global pool
    if not DATABASE_URL:
        raise RuntimeError("Set SUPABASE_DB_URL in BACKEND/.env before starting the API.")
    if not FIREBASE_PROJECT_ID:
        raise RuntimeError("Set FIREBASE_PROJECT_ID in BACKEND/.env before starting the API.")

    pool = ConnectionPool(
        conninfo=DATABASE_URL,
        min_size=1,
        max_size=10,
        kwargs={"row_factory": dict_row},
        open=True,
    )
    await asyncio.to_thread(load_graph)
    workers = [asyncio.create_task(expiration_worker())]
    if TOMTOM_API_KEY:
        workers.append(asyncio.create_task(tomtom_traffic_worker()))
    elif SIMULATE_TRAFFIC:
        logger.info("TOMTOM_API_KEY is not configured; using demo traffic estimates")
    else:
        logger.info("TOMTOM_API_KEY is not configured; live traffic overlay is unavailable")
    try:
        yield
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        pool.close()
        pool = None


app = FastAPI(title="Smart Maps Routing API", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


async def require_firebase_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_auth),
) -> dict[str, Any]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A Firebase ID token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        claims = await asyncio.to_thread(
            verify_firebase_id_token,
            credentials.credentials,
        )
    except (GoogleAuthError, ValueError) as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The Firebase ID token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error

    expected_issuer = f"https://securetoken.google.com/{FIREBASE_PROJECT_ID}"
    user_id = claims.get("sub")
    if claims.get("iss") != expected_issuer or not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The Firebase ID token was issued for a different project.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {"id": user_id, "uid": user_id, "email": claims.get("email")}


async def require_admin_user(
    user: dict[str, Any] = Depends(require_firebase_user),
) -> dict[str, Any]:
    with require_pool().connection() as connection:
        admin = connection.execute(
            "SELECT 1 FROM public.user_roles WHERE user_id = %s AND role = 'admin'",
            (user["id"],),
        ).fetchone()
    if admin is None:
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return user


def verify_firebase_id_token(token: str) -> dict[str, Any]:
    # Windows PostgreSQL installs can leave CURL_CA_BUNDLE pointing at a CA
    # file that is not present. Requests then fails before it can fetch
    # Google's public Firebase signing keys. Keep valid custom bundles, but
    # let requests use its bundled CA store when an override is stale.
    for variable in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        bundle = os.getenv(variable)
        if bundle and not Path(bundle).is_file():
            os.environ.pop(variable, None)

    return id_token.verify_firebase_token(
        token,
        GoogleAuthRequest(),
        audience=FIREBASE_PROJECT_ID,
    )


class RouteRequest(BaseModel):
    start_lon: float = Field(ge=-180, le=180)
    start_lat: float = Field(ge=-90, le=90)
    end_lon: float = Field(ge=-180, le=180)
    end_lat: float = Field(ge=-90, le=90)
    from_address: str = Field(default="", max_length=500)
    to_address: str = Field(default="", max_length=500)


class EndNavigationRequest(BaseModel):
    quote_id: UUID


class RoadCapacityUpdate(BaseModel):
    capacity: int = Field(ge=1, le=100000)


@app.get("/health")
async def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "road_segments": graph.number_of_edges(),
        "nodes": graph.number_of_nodes(),
        "traffic_mode": current_traffic_mode(),
        "tomtom_last_sync": last_tomtom_sync_at.isoformat() if last_tomtom_sync_at else None,
    }


@app.get("/api/auth/me")
async def current_user(user: dict[str, Any] = Depends(require_firebase_user)) -> dict[str, Any]:
    return {"id": user["id"], "email": user.get("email")}


def rolling_equity_for_user(connection: Any, user_id: str) -> float:
    row = connection.execute(
        """
        SELECT COALESCE(SUM(equity_delta), 0) AS rolling_score
        FROM public.trip_history
        WHERE user_id = %s
          AND created_at >= NOW() - (%s * INTERVAL '1 day')
        """,
        (user_id, EQUITY_WINDOW_DAYS),
    ).fetchone()
    return float(row["rolling_score"] or 0)


def route1_is_congested(route_options: list[dict[str, Any]]) -> bool:
    if not route_options:
        return False
    return float(route_options[0].get("average_utilization", 0)) >= ROUTE1_CONGESTION_THRESHOLD


def recommended_route_index(
    rolling_score: float,
    route_count: int,
    route1_congested: bool,
) -> int:
    if route_count <= 1:
        return 0
    if rolling_score > 5 or not route1_congested:
        # A connected route returned by the routing graph remains drivable. The
        # graph's shortest available route is therefore the primary route.
        return 0
    return 1


def equity_for_route_index(index: int, route_options: list[dict[str, Any]]) -> int:
    return int(route_options[index]["equity_delta"])


def route_assignment_reason(
    rolling_score: float,
    route_index: int,
    route1_congested: bool,
) -> str:
    if route_index == 0:
        if rolling_score > 5:
            return "Assigned based on your high equity priority."
        return "This is the best route for you based on your equity score."
    if route_index == 1:
        if rolling_score <= 5 and route1_congested:
            return "The main road is full, so you are assigned this second-best route to save system time."
        return "This second-best route helps share demand across the road network."
    return "This alternative route helps share demand across the road network."


def route_traffic_reason(route1_congested: bool, route_index: int, rolling_score: float) -> str:
    if route1_congested and route_index == 1:
        return "Traffic is heavy on the shortest route, so this alternative helps keep total travel time down."
    if route1_congested and rolling_score > 5:
        return "The shortest route is busy but still drivable; higher equity priority keeps it assigned to you."
    if route1_congested:
        return "The shortest route is congested; traffic and capacity are being balanced across alternatives."
    return "The shortest route is below the congestion threshold and remains the quickest option."


@app.get("/api/roads")
def get_roads(
    west: float = Query(ge=-180, le=180),
    south: float = Query(ge=-90, le=90),
    east: float = Query(ge=-180, le=180),
    north: float = Query(ge=-90, le=90),
    limit: int = Query(default=12000, ge=1, le=20000),
    _user: dict[str, Any] = Depends(require_firebase_user),
) -> dict[str, Any]:
    if west >= east or south >= north:
        raise HTTPException(status_code=422, detail="The map bounds are invalid.")

    with require_pool().connection() as connection:
        rows = connection.execute(
            """
            SELECT id, osm_id, name, highway, capacity, active_vehicles,
                   tomtom_vehicles, user_vehicles, tomtom_congestion_ratio,
                   tomtom_current_speed,
                   tomtom_free_flow_speed, tomtom_confidence, last_tomtom_sync,
                   ST_AsGeoJSON(geom)::json AS geometry
            FROM public.road_segments
            WHERE geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)
            ORDER BY highway, id
            LIMIT %s
            """,
            (west, south, east, north, limit),
        ).fetchall()

    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": row["id"],
                "properties": {
                    "id": row["id"],
                    "osm_id": row["osm_id"],
                    "name": row["name"],
                    "highway": row["highway"],
                    "capacity": row["capacity"],
                    "active_vehicles": int(row["active_vehicles"]) + round(
                        max(int(row["capacity"]), 1) * segment_simulated_ratio.get(int(row["id"]), 0.0)
                    ),
                    "tomtom_vehicles": int(row["tomtom_vehicles"]),
                    "user_vehicles": int(row["user_vehicles"]),
                    "tomtom_congestion_ratio": row["tomtom_congestion_ratio"],
                    "tomtom_current_speed": row["tomtom_current_speed"],
                    "tomtom_free_flow_speed": row["tomtom_free_flow_speed"],
                    "tomtom_confidence": row["tomtom_confidence"],
                    "last_tomtom_sync": row["last_tomtom_sync"].isoformat()
                    if row["last_tomtom_sync"] else None,
                },
                "geometry": row["geometry"],
            }
            for row in rows
        ],
        "traffic_mode": current_traffic_mode(),
        "traffic_updated_at": last_tomtom_sync_at.isoformat() if last_tomtom_sync_at else None,
    }


@app.patch("/api/roads/{segment_id}/capacity")
def update_road_capacity(
    segment_id: int,
    request: RoadCapacityUpdate,
    _user: dict[str, Any] = Depends(require_admin_user),
) -> dict[str, int]:
    with graph_lock:
        with require_pool().connection() as connection:
            row = connection.execute(
                """
                UPDATE public.road_segments
                SET capacity = %s,
                    tomtom_vehicles = ROUND(%s * COALESCE(tomtom_congestion_ratio, 0))::INTEGER,
                    active_vehicles = ROUND(%s * COALESCE(tomtom_congestion_ratio, 0))::INTEGER
                      + user_vehicles
                WHERE id = %s
                RETURNING id, capacity, active_vehicles, tomtom_vehicles, user_vehicles,
                          tomtom_congestion_ratio
                """,
                (request.capacity, request.capacity, request.capacity, segment_id),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Road segment not found.")
        apply_traffic_rows([row])

    return {
        "id": int(row["id"]),
        "capacity": int(row["capacity"]),
        "active_vehicles": int(row["active_vehicles"]),
    }


@app.post("/api/route")
def get_and_update_route(
    request: RouteRequest,
    user: dict[str, Any] = Depends(require_firebase_user),
) -> dict[str, Any]:
    if not graph.number_of_nodes():
        raise HTTPException(status_code=503, detail="No road network is loaded.")

    db_pool = require_pool()
    with graph_lock:
        if math.hypot(
            (request.start_lon - request.end_lon) * LONGITUDE_SCALE * 111_320,
            (request.start_lat - request.end_lat) * 111_320,
        ) < 30:
            raise HTTPException(status_code=422, detail="Choose different start and destination points.")
        start_node, end_node, start_snap_m, end_snap_m, selected_path = connected_route(
            request.start_lon,
            request.start_lat,
            request.end_lon,
            request.end_lat,
        )
        try:
            fastest_path = nx.shortest_path(graph, start_node, end_node, weight=base_weight)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            fastest_path = selected_path

        selected_edges = route_edges(selected_path, "weight")
        fastest_edges = route_edges(fastest_path, "base_time")
        segment_ids = [int(edge["segment_id"]) for edge in selected_edges]
        snap_distance_m = start_snap_m + end_snap_m
        snap_seconds = snap_distance_m / 1.4
        fastest_eta_seconds = sum(float(edge["base_time"]) for edge in fastest_edges) + snap_seconds

        route_paths = [selected_path]
        route_path_edges = [selected_edges]
        seen_routes = {tuple(segment_ids)}
        avoided_segments: set[int] = set()
        while len(route_paths) < 3:
            previous_edges = route_path_edges[-1]
            previous_ids = [int(edge["segment_id"]) for edge in previous_edges]
            middle_ids = previous_ids[1:-1] if len(previous_ids) > 2 else previous_ids
            if not middle_ids:
                break
            avoided_segments.update(middle_ids)
            try:
                alternative_path = nx.shortest_path(
                    graph,
                    start_node,
                    end_node,
                    weight=penalized_route_weight(avoided_segments),
                )
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                break
            alternative_edges = route_edges(alternative_path, "weight", avoided_segments, penalty=8.0)
            signature = tuple(int(edge["segment_id"]) for edge in alternative_edges)
            if signature in seen_routes:
                break
            seen_routes.add(signature)
            route_paths.append(alternative_path)
            route_path_edges.append(alternative_edges)

        route_options = []
        for index, path in enumerate(route_paths):
            edges = route_path_edges[index]
            coordinates = route_coordinates(edges)
            if len(coordinates) < 2:
                continue
            if math.hypot(coordinates[0][0] - request.start_lon, coordinates[0][1] - request.start_lat) > 1e-7:
                coordinates.insert(0, [request.start_lon, request.start_lat])
            if math.hypot(coordinates[-1][0] - request.end_lon, coordinates[-1][1] - request.end_lat) > 1e-7:
                coordinates.append([request.end_lon, request.end_lat])
            edges_distance = sum(float(edge["length_m"]) for edge in edges)
            edges_eta = sum(float(edge["weight"]) for edge in edges)
            edge_ids = [int(edge["segment_id"]) for edge in edges]
            utilization = [
                max(float(edge.get("active", 0)), 0) / max(float(edge.get("capacity", 1)), 1)
                for edge in edges
            ]
            route_options.append({
                "route_geojson": {"type": "LineString", "coordinates": coordinates},
                "eta_seconds": edges_eta + snap_seconds,
                "distance_m": edges_distance + snap_distance_m,
                "segment_ids": edge_ids,
                "average_utilization": sum(utilization) / len(utilization) if utilization else 0,
                "max_utilization": max(utilization, default=0),
                "is_recommended": index == 0,
            })
        route_options.sort(key=lambda option: option["eta_seconds"])
        if not route_options:
            raise HTTPException(status_code=500, detail="The road graph returned a route without drawable geometry.")
        route1_congested = route1_is_congested(route_options)
        for index, option in enumerate(route_options):
            option["route_rank"] = index + 1
            option["equity_delta"] = (
                -2 if route1_congested else -1
            ) if index == 0 else 1 if index == 1 else 3

        rolling_score = 0.0
        recommended_index = 0
        quote_id = None
        active_trip_id = None
        updated_rows: list[dict[str, Any]] = []
        expires_at: datetime | None = None
        with db_pool.connection() as connection:
            with connection.transaction():
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (user["id"],),
                )
                rolling_score = rolling_equity_for_user(connection, user["id"])
                recommended_index = recommended_route_index(
                    rolling_score,
                    len(route_options),
                    route1_congested,
                )
                equity_delta = equity_for_route_index(recommended_index, route_options)
                for index, option in enumerate(route_options):
                    option["is_recommended"] = index == recommended_index

                primary_option = route_options[recommended_index]
                segment_ids = primary_option["segment_ids"]
                eta_seconds = float(primary_option["eta_seconds"])
                distance_m = float(primary_option["distance_m"])
                message = route_assignment_reason(rolling_score, recommended_index, route1_congested)
                reason = route_traffic_reason(route1_congested, recommended_index, rolling_score)
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(eta_seconds, 30))

                updated_rows = connection.execute(
                    """
                    UPDATE public.road_segments
                    SET user_vehicles = user_vehicles + 1,
                        active_vehicles = tomtom_vehicles + user_vehicles + 1
                    WHERE id = ANY(%s::BIGINT[])
                    RETURNING id, capacity, active_vehicles, tomtom_vehicles,
                              user_vehicles, tomtom_congestion_ratio,
                              tomtom_current_speed, tomtom_free_flow_speed,
                              tomtom_confidence, last_tomtom_sync
                    """,
                    (segment_ids,),
                ).fetchall()
                if len(updated_rows) != len(set(segment_ids)):
                    raise HTTPException(status_code=409, detail="The road network changed; request a new route.")

                active_trip_id = connection.execute(
                    """
                    INSERT INTO public.active_trips (user_id, segment_ids, expires_at)
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    (user["id"], segment_ids, expires_at),
                ).fetchone()["id"]
                quote_id = connection.execute(
                    """
                    INSERT INTO public.route_quotes (
                      user_id, active_trip_id, start_lon, start_lat, end_lon, end_lat,
                      from_address, to_address, route_options, recommended_index,
                      equity_score, fastest_eta_seconds
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        user["id"], active_trip_id,
                        request.start_lon, request.start_lat,
                        request.end_lon, request.end_lat,
                        request.from_address, request.to_address,
                        Jsonb(route_options), recommended_index,
                        rolling_score, fastest_eta_seconds,
                    ),
                ).fetchone()["id"]

        apply_traffic_rows(updated_rows)

    return {
        "eta_minutes": round(eta_seconds / 60, 1),
        "eta_seconds": eta_seconds,
        "fastest_eta_minutes": round(fastest_eta_seconds / 60, 1),
        "distance_m": round(distance_m, 1),
        "route_geojson": primary_option["route_geojson"],
        "segment_ids": segment_ids,
        "quote_id": str(quote_id),
        "recommended_route_index": recommended_index,
        "routes": [
            {
                **option,
                "eta_minutes": round(option["eta_seconds"] / 60, 1),
                "fastest_eta_seconds": fastest_eta_seconds,
            }
            for option in route_options
        ],
        "expires_at": expires_at.isoformat(),
        "message": message,
        "assignment_reason": message,
        "reason": reason,
        "route1_congested": route1_congested,
        "equity_delta": equity_delta,
        "rolling_equity": rolling_score,
    }


@app.post("/api/navigation/end")
def end_navigation(
    request: EndNavigationRequest,
    user: dict[str, Any] = Depends(require_firebase_user),
) -> dict[str, Any]:
    db_pool = require_pool()
    updated_rows: list[dict[str, Any]] = []
    with db_pool.connection() as connection:
        with connection.transaction():
            quote = connection.execute(
                """
                SELECT * FROM public.route_quotes
                WHERE id = %s AND user_id = %s
                FOR UPDATE
                """,
                (request.quote_id, user["id"]),
            ).fetchone()
            if quote is None:
                raise HTTPException(status_code=404, detail="This navigation has already ended or expired.")

            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (user["id"],),
            )
            route_index = int(quote["recommended_index"])
            route_option = quote["route_options"][route_index]
            segment_ids = [int(segment_id) for segment_id in route_option["segment_ids"]]
            route1_congested = route1_is_congested(quote["route_options"])
            equity_delta = equity_for_route_index(route_index, quote["route_options"])
            eta_seconds = float(route_option["eta_seconds"])
            distance_m = float(route_option["distance_m"])
            rolling_score_before = float(quote["equity_score"])
            message = route_assignment_reason(
                rolling_score_before,
                route_index,
                route1_congested,
            )
            reason = route_traffic_reason(route1_congested, route_index, rolling_score_before)

            active_trip = connection.execute(
                """
                SELECT id, segment_ids
                FROM public.active_trips
                WHERE id = %s AND user_id = %s
                FOR UPDATE
                """,
                (quote["active_trip_id"], user["id"]),
            ).fetchone() if quote["active_trip_id"] else None
            if active_trip is not None:
                active_segment_ids = active_trip["segment_ids"]
                updated_rows = connection.execute(
                    """
                    UPDATE public.road_segments AS roads
                    SET user_vehicles = GREATEST(roads.user_vehicles - counts.decrement_by, 0),
                        active_vehicles = roads.tomtom_vehicles
                          + GREATEST(roads.user_vehicles - counts.decrement_by, 0)
                    FROM (
                      SELECT segment_id, COUNT(*)::INTEGER AS decrement_by
                      FROM unnest(%s::BIGINT[]) AS items(segment_id)
                      GROUP BY segment_id
                    ) AS counts
                    WHERE roads.id = counts.segment_id
                    RETURNING roads.id, roads.capacity, roads.active_vehicles,
                              roads.tomtom_vehicles, roads.user_vehicles,
                              roads.tomtom_congestion_ratio, roads.tomtom_current_speed,
                              roads.tomtom_free_flow_speed, roads.tomtom_confidence,
                              roads.last_tomtom_sync
                    """,
                    (active_segment_ids,),
                ).fetchall()
                connection.execute(
                    "DELETE FROM public.active_trips WHERE id = %s",
                    (active_trip["id"],),
                )

            connection.execute(
                """
                INSERT INTO public.trip_history (
                  user_id, start_lon, start_lat, end_lon, end_lat,
                  from_address, to_address, segment_ids, distance_m,
                  eta_seconds, fastest_eta_seconds, equity_delta, route_rank,
                  reason, message
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user["id"], quote["start_lon"], quote["start_lat"],
                    quote["end_lon"], quote["end_lat"], quote["from_address"],
                    quote["to_address"], segment_ids, distance_m, eta_seconds,
                    quote["fastest_eta_seconds"], equity_delta, route_index + 1,
                    reason, message,
                ),
            )
            rolling_score = rolling_equity_for_user(connection, user["id"])
            connection.execute(
                """
                INSERT INTO public.user_equity (user_id, rolling_score, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (user_id) DO UPDATE
                SET rolling_score = EXCLUDED.rolling_score,
                    updated_at = EXCLUDED.updated_at
                """,
                (user["id"], rolling_score),
            )
            connection.execute(
                "DELETE FROM public.route_quotes WHERE id = %s",
                (request.quote_id,),
            )

    apply_traffic_rows(updated_rows)
    return {
        "message": message,
        "assignment_reason": message,
        "reason": reason,
        "route_rank": route_index + 1,
        "equity_delta": equity_delta,
        "rolling_equity": rolling_score,
    }
