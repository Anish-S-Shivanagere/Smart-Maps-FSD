from __future__ import annotations

import asyncio
import heapq
import logging
import math
import os
import random
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import UUID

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
ROUTE1_CONGESTION_THRESHOLD = 0.35
EQUITY_PRIORITY_SCORE_THRESHOLD = 5.0
EQUITY_FASTEST_ROUTE_CHANCE = 0.20
LONGITUDE_SCALE = math.cos(math.radians(13.0))
SIMULATE_TRAFFIC = os.getenv("SIMULATE_TRAFFIC", "true").strip().lower() in {"1", "true", "yes", "on"}
TOMTOM_SYNC_INTERVAL_SECONDS = max(60, int(os.getenv("TOMTOM_SYNC_INTERVAL_SECONDS", "900")))
TOMTOM_BATCH_SIZE = max(1, min(15, int(os.getenv("TOMTOM_BATCH_SIZE", "5"))))
TOMTOM_STALE_AFTER_MINUTES = max(30, int(os.getenv("TOMTOM_STALE_AFTER_MINUTES", "120")))

logger = logging.getLogger("smart_maps.api")
bearer_auth = HTTPBearer(auto_error=False)
pool: ConnectionPool | None = None
road_adjacency: dict[int, list[RoadEdge]] = {}
road_edges_by_id: dict[int, RoadEdge] = {}
node_tree: KDNode | None = None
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


@dataclass(slots=True)
class RoadEdge:
    segment_id: int
    target: int
    base_time: float
    length_m: float
    capacity: int
    simulated_ratio: float
    has_live_traffic: bool
    active: int
    weight: float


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


def simulated_traffic_ratio() -> float:
    """Return a startup-stable estimated load for a road without fresh live data."""
    if not SIMULATE_TRAFFIC:
        return 0.0
    return random.uniform(0.05, 0.60)


def has_fresh_tomtom_traffic(row: dict[str, Any]) -> bool:
    last_sync = row.get("last_tomtom_sync")
    if last_sync is None or row.get("tomtom_current_speed") is None:
        return False
    if last_sync.tzinfo is None:
        last_sync = last_sync.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - last_sync <= timedelta(minutes=TOMTOM_STALE_AFTER_MINUTES)


def require_pool() -> ConnectionPool:
    if pool is None:
        raise HTTPException(status_code=503, detail="The routing database is not ready.")
    return pool


def load_graph() -> None:
    global road_adjacency, road_edges_by_id, node_tree, last_tomtom_sync_at
    db_pool = require_pool()
    next_adjacency: dict[int, list[RoadEdge]] = {}
    next_edges_by_id: dict[int, RoadEdge] = {}
    next_node_coords: dict[int, tuple[float, float]] = {}
    latest_sync: datetime | None = None

    with db_pool.connection() as connection:
        with connection.cursor(name="road_segments") as cursor:
            cursor.itersize = 2000
            cursor.execute(
                """
                SELECT id, u, v, base_time_sec, length_m, capacity,
                       user_vehicles, tomtom_vehicles, tomtom_current_speed,
                       ST_X(ST_StartPoint(geom)) AS u_lon,
                       ST_Y(ST_StartPoint(geom)) AS u_lat,
                       ST_X(ST_EndPoint(geom)) AS v_lon,
                       ST_Y(ST_EndPoint(geom)) AS v_lat,
                       last_tomtom_sync
                FROM public.road_segments
                WHERE geom IS NOT NULL
                """
            )
            for row in cursor:
                segment_id = int(row["id"])
                start_node = int(row["u"])
                end_node = int(row["v"])
                base_time = float(row["base_time_sec"])
                capacity = max(int(row["capacity"]), 1)
                has_live_traffic = has_fresh_tomtom_traffic(row)
                traffic_ratio = simulated_traffic_ratio()
                user_active = max(int(row["user_vehicles"]), 0)
                tomtom_active = max(int(row["tomtom_vehicles"]), 0) if has_live_traffic else 0
                estimated_active = round(capacity * traffic_ratio) if not has_live_traffic else 0
                active = user_active + tomtom_active + estimated_active
                edge = RoadEdge(
                    segment_id=segment_id,
                    target=end_node,
                    base_time=base_time,
                    length_m=float(row["length_m"]),
                    capacity=capacity,
                    simulated_ratio=traffic_ratio,
                    has_live_traffic=has_live_traffic,
                    active=active,
                    weight=bpr_cost(base_time, active, capacity),
                )
                next_adjacency.setdefault(start_node, []).append(edge)
                next_adjacency.setdefault(end_node, [])
                next_edges_by_id[segment_id] = edge
                next_node_coords[start_node] = (float(row["u_lon"]), float(row["u_lat"]))
                next_node_coords[end_node] = (float(row["v_lon"]), float(row["v_lat"]))
                segment_sync = row["last_tomtom_sync"]
                if segment_sync is not None and (latest_sync is None or segment_sync > latest_sync):
                    latest_sync = segment_sync

    with graph_lock:
        road_adjacency = next_adjacency
        road_edges_by_id = next_edges_by_id
        node_tree = build_kd_tree([
            (node, coords[0] * LONGITUDE_SCALE, coords[1])
            for node, coords in next_node_coords.items()
        ])
        last_tomtom_sync_at = latest_sync
    logger.info("Loaded %s road segments across %s nodes", len(road_edges_by_id), len(road_adjacency))


def nearest_node(lon: float, lat: float) -> int:
    if not road_adjacency or node_tree is None:
        raise HTTPException(status_code=503, detail="No road network is loaded.")
    return query_kd_tree(node_tree, lon * LONGITUDE_SCALE, lat)


def nearest_node_candidates(lon: float, lat: float, limit: int = 8) -> list[tuple[int, float]]:
    if not road_adjacency or node_tree is None:
        raise HTTPException(status_code=503, detail="No road network is loaded.")
    candidates = query_kd_tree_nearest(node_tree, lon * LONGITUDE_SCALE, lat, limit)
    candidates = [candidate for candidate in candidates if candidate[1] <= 250]
    if not candidates:
        raise HTTPException(
            status_code=422,
            detail="A selected point is more than 250 m from a routable road. Move it closer to a road or select it on the map.",
        )
    return candidates


def shortest_path_edges(
    start_node: int,
    end_node: int,
    weight_attribute: str = "weight",
    avoided_segments: set[int] | None = None,
    penalty: float = 1.0,
) -> list[RoadEdge] | None:
    if start_node not in road_adjacency or end_node not in road_adjacency:
        return None
    if start_node == end_node:
        return []

    avoided_segments = avoided_segments or set()
    distances = {start_node: 0.0}
    previous: dict[int, tuple[int, RoadEdge]] = {}
    pending = [(0.0, start_node)]

    while pending:
        distance, node = heapq.heappop(pending)
        if distance != distances.get(node):
            continue
        if node == end_node:
            break

        for edge in road_adjacency.get(node, ()):
            if weight_attribute == "base_time":
                edge_weight = edge.base_time
            else:
                edge_weight = edge.weight
                if edge.segment_id in avoided_segments:
                    edge_weight *= penalty
            next_distance = distance + edge_weight
            if next_distance < distances.get(edge.target, math.inf):
                distances[edge.target] = next_distance
                previous[edge.target] = (node, edge)
                heapq.heappush(pending, (next_distance, edge.target))

    if end_node not in previous:
        return None
    path: list[RoadEdge] = []
    node = end_node
    while node != start_node:
        previous_node, edge = previous[node]
        path.append(edge)
        node = previous_node
    path.reverse()
    return path


def connected_route(
    start_lon: float,
    start_lat: float,
    end_lon: float,
    end_lat: float,
) -> tuple[int, int, float, float, list[RoadEdge]]:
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
        attempted_pairs += 1
        path_edges = shortest_path_edges(start_node, end_node)
        if path_edges is not None:
            return start_node, end_node, start_snap_m, end_snap_m, path_edges
        else:
            if attempted_pairs >= 16:
                break
    raise HTTPException(
        status_code=404,
        detail="No drivable connection was found within 250 m of both selected points. Move either point slightly along a road and try again.",
    )


def load_route_geometries(segment_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not segment_ids:
        return {}
    with require_pool().connection() as connection:
        rows = connection.execute(
            """
            SELECT id, ST_AsGeoJSON(geom)::json AS geometry
            FROM public.road_segments
            WHERE id = ANY(%s::BIGINT[]) AND geom IS NOT NULL
            """,
            (segment_ids,),
        ).fetchall()
    return {int(row["id"]): row["geometry"] for row in rows}


def route_coordinates(
    edges: list[RoadEdge],
    geometries: dict[int, dict[str, Any]],
) -> list[list[float]]:
    coordinates: list[list[float]] = []
    for edge in edges:
        segment_geometry = geometries.get(edge.segment_id)
        if segment_geometry is None:
            continue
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
            edge = road_edges_by_id.get(segment_id)
            if edge is None:
                continue
            edge.capacity = max(int(row["capacity"]), 1)
            edge.has_live_traffic = has_fresh_tomtom_traffic(row)
            user_active = max(int(row.get("user_vehicles", 0)), 0)
            tomtom_active = max(int(row.get("tomtom_vehicles", 0)), 0) if edge.has_live_traffic else 0
            estimated_active = round(edge.capacity * edge.simulated_ratio) if not edge.has_live_traffic else 0
            edge.active = user_active + tomtom_active + estimated_active
            edge.weight = bpr_cost(edge.base_time, edge.active, edge.capacity)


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
    if TOMTOM_API_KEY and last_tomtom_sync_at is not None:
        age = datetime.now(timezone.utc) - last_tomtom_sync_at
        if age <= timedelta(minutes=TOMTOM_STALE_AFTER_MINUTES):
            return "tomtom"
    if TOMTOM_API_KEY:
        return "tomtom_pending"
    if SIMULATE_TRAFFIC:
        return "simulated"
    return "unavailable"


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
        if SIMULATE_TRAFFIC:
            logger.info("Using fresh TomTom samples where matched and estimated loads on other roads")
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
        "road_segments": len(road_edges_by_id),
        "nodes": len(road_adjacency),
        "traffic_mode": current_traffic_mode(),
        "tomtom_last_sync": last_tomtom_sync_at.isoformat() if last_tomtom_sync_at else None,
    }


@app.get("/api/auth/me")
async def current_user(user: dict[str, Any] = Depends(require_firebase_user)) -> dict[str, Any]:
    return {"id": user["id"], "email": user.get("email")}


def rolling_equity_for_user(connection: Any, user_id: str) -> float:
    row = connection.execute(
        """
        SELECT GREATEST(COALESCE(SUM(equity_delta), 0), 0) AS rolling_score
        FROM public.user_equity_daily
        WHERE user_id = %s
          AND equity_day >= CURRENT_DATE - 29
          AND equity_day <= CURRENT_DATE
        """,
        (user_id,),
    ).fetchone()
    return float(row["rolling_score"] or 0)


def apply_equity_delta(connection: Any, user_id: str, equity_delta: int) -> float:
    """Apply a score change without carrying invisible debt below the zero floor."""
    connection.execute(
        "DELETE FROM public.user_equity_daily WHERE user_id = %s AND equity_day < CURRENT_DATE - 29",
        (user_id,),
    )
    row = connection.execute(
        """
        SELECT COALESCE(SUM(equity_delta), 0) AS raw_score
        FROM public.user_equity_daily
        WHERE user_id = %s
          AND equity_day >= CURRENT_DATE - 29
          AND equity_day <= CURRENT_DATE
        """,
        (user_id,),
    ).fetchone()
    raw_score = float(row["raw_score"] or 0)

    if raw_score < 0:
        connection.execute(
            "DELETE FROM public.user_equity_daily WHERE user_id = %s AND equity_day >= CURRENT_DATE - 29",
            (user_id,),
        )
        raw_score = 0.0

    if raw_score + equity_delta < 0:
        connection.execute(
            "DELETE FROM public.user_equity_daily WHERE user_id = %s AND equity_day >= CURRENT_DATE - 29",
            (user_id,),
        )
    else:
        connection.execute(
            """
            INSERT INTO public.user_equity_daily (user_id, equity_day, equity_delta, updated_at)
            VALUES (%s, CURRENT_DATE, %s, NOW())
            ON CONFLICT (user_id, equity_day)
            DO UPDATE SET
              equity_delta = public.user_equity_daily.equity_delta + EXCLUDED.equity_delta,
              updated_at = NOW()
            """,
            (user_id, equity_delta),
        )

    return rolling_equity_for_user(connection, user_id)


def route_is_congested(route_option: dict[str, Any]) -> bool:
    return float(route_option.get("average_utilization", 0)) > ROUTE1_CONGESTION_THRESHOLD


def recommended_route_index(
    route_count: int,
    route1_congested: bool,
    rolling_score: float,
) -> int:
    if route_count <= 1 or not route1_congested:
        return 0
    if rolling_score > EQUITY_PRIORITY_SCORE_THRESHOLD and random.random() < EQUITY_FASTEST_ROUTE_CHANCE:
        return 0
    return 1


def equity_for_route_index(index: int, route_options: list[dict[str, Any]]) -> int:
    return int(route_options[index]["equity_delta"])


def route_assignment_reason(
    route_index: int,
    route_count: int,
    route1_congested: bool,
    route1_utilization: float,
    rolling_score: float,
) -> str:
    if route_index == 0 and route1_congested and route_count > 1:
        return (
            f"The quickest route averages {route1_utilization:.0%} capacity use, above 35%. "
            "Your equity score qualified for a 20% priority chance, and the quickest route was selected."
        )
    if route_index == 1 and route1_congested:
        priority_text = (
            " Your score above 5 gives a 20% chance to keep the quickest route on future requests."
            if rolling_score > EQUITY_PRIORITY_SCORE_THRESHOLD else ""
        )
        return (
            f"The quickest route averages {route1_utilization:.0%} capacity use, "
            "so this second-fastest route is assigned to spread traffic." + priority_text
        )
    if route1_congested and route_count == 1:
        return (
            f"The quickest route averages {route1_utilization:.0%} capacity use, "
            "but no alternative route is available."
        )
    return (
        f"The quickest route averages {route1_utilization:.0%} capacity use, "
        "at or below the 35% load-balancing threshold."
    )


def route_traffic_reason(
    route1_congested: bool,
    route_index: int,
    route1_utilization: float,
    assigned_utilization: float,
    route_count: int,
    rolling_score: float,
) -> str:
    if route1_congested and route_index == 0 and route_count > 1:
        return (
            f"The quickest route averages {route1_utilization:.0%} capacity use. "
            "Your equity score qualified for the 20% priority draw, which kept you on it."
        )
    if route1_congested and route_index == 1:
        priority_text = (
            " Your score above 5 gives you a 20% chance of keeping the quickest route."
            if rolling_score > EQUITY_PRIORITY_SCORE_THRESHOLD else ""
        )
        return (
            f"The quickest route averages {route1_utilization:.0%} capacity use, above the 35% threshold. "
            f"The assigned second-fastest route averages {assigned_utilization:.0%}." + priority_text
        )
    if route1_congested:
        return (
            f"The quickest route averages {route1_utilization:.0%} capacity use, but no alternative "
            "route was available to spread traffic."
        )
    return (
        f"The quickest route averages {route1_utilization:.0%} capacity use, at or below the 35% "
        "load-balancing threshold."
    )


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

    features = []
    for row in rows:
        edge = road_edges_by_id.get(int(row["id"]))
        has_live_traffic = edge.has_live_traffic if edge else has_fresh_tomtom_traffic(row)
        capacity = max(int(row["capacity"]), 1)
        user_vehicles = max(int(row["user_vehicles"]), 0)
        tomtom_vehicles = max(int(row["tomtom_vehicles"]), 0) if has_live_traffic else 0
        estimated_vehicles = round(capacity * edge.simulated_ratio) if edge and not has_live_traffic else 0
        features.append({
            "type": "Feature",
            "id": row["id"],
            "properties": {
                "id": row["id"],
                "osm_id": row["osm_id"],
                "name": row["name"],
                "highway": row["highway"],
                "capacity": row["capacity"],
                "active_vehicles": user_vehicles + tomtom_vehicles + estimated_vehicles,
                "traffic_source": "tomtom" if has_live_traffic else "estimated",
                "estimated_load_ratio": edge.simulated_ratio if edge and not has_live_traffic else None,
                "tomtom_vehicles": tomtom_vehicles,
                "user_vehicles": int(row["user_vehicles"]),
                "tomtom_congestion_ratio": row["tomtom_congestion_ratio"] if has_live_traffic else None,
                "tomtom_current_speed": row["tomtom_current_speed"] if has_live_traffic else None,
                "tomtom_free_flow_speed": row["tomtom_free_flow_speed"] if has_live_traffic else None,
                "tomtom_confidence": row["tomtom_confidence"] if has_live_traffic else None,
                "last_tomtom_sync": row["last_tomtom_sync"].isoformat()
                if has_live_traffic and row["last_tomtom_sync"] else None,
            },
            "geometry": row["geometry"],
        })

    return {
        "type": "FeatureCollection",
        "features": features,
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
                          tomtom_congestion_ratio, tomtom_current_speed,
                          tomtom_free_flow_speed, tomtom_confidence, last_tomtom_sync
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
    if not road_adjacency:
        raise HTTPException(status_code=503, detail="No road network is loaded.")

    db_pool = require_pool()
    with graph_lock:
        if math.hypot(
            (request.start_lon - request.end_lon) * LONGITUDE_SCALE * 111_320,
            (request.start_lat - request.end_lat) * 111_320,
        ) < 30:
            raise HTTPException(status_code=422, detail="Choose different start and destination points.")
        start_node, end_node, start_snap_m, end_snap_m, selected_edges = connected_route(
            request.start_lon,
            request.start_lat,
            request.end_lon,
            request.end_lat,
        )
        fastest_edges = shortest_path_edges(start_node, end_node, weight_attribute="base_time")
        if fastest_edges is None:
            fastest_edges = selected_edges

        segment_ids = [edge.segment_id for edge in selected_edges]
        snap_distance_m = start_snap_m + end_snap_m
        snap_seconds = snap_distance_m / 1.4
        fastest_eta_seconds = sum(edge.base_time for edge in fastest_edges) + snap_seconds

        route_path_edges = [selected_edges]
        seen_routes = {tuple(segment_ids)}
        avoided_segments: set[int] = set()
        while len(route_path_edges) < 3:
            previous_edges = route_path_edges[-1]
            previous_ids = [edge.segment_id for edge in previous_edges]
            middle_ids = previous_ids[1:-1] if len(previous_ids) > 2 else previous_ids
            if not middle_ids:
                break
            avoided_segments.update(middle_ids)
            alternative_edges = shortest_path_edges(
                start_node,
                end_node,
                avoided_segments=avoided_segments,
                penalty=8.0,
            )
            if alternative_edges is None:
                break
            signature = tuple(edge.segment_id for edge in alternative_edges)
            if signature in seen_routes:
                break
            seen_routes.add(signature)
            route_path_edges.append(alternative_edges)

        route_segment_ids = list(dict.fromkeys(
            edge.segment_id
            for edges in route_path_edges
            for edge in edges
        ))
        route_geometries = load_route_geometries(route_segment_ids)
        route_options = []
        for index, edges in enumerate(route_path_edges):
            coordinates = route_coordinates(edges, route_geometries)
            if len(coordinates) < 2:
                continue
            if math.hypot(coordinates[0][0] - request.start_lon, coordinates[0][1] - request.start_lat) > 1e-7:
                coordinates.insert(0, [request.start_lon, request.start_lat])
            if math.hypot(coordinates[-1][0] - request.end_lon, coordinates[-1][1] - request.end_lat) > 1e-7:
                coordinates.append([request.end_lon, request.end_lat])
            edges_distance = sum(edge.length_m for edge in edges)
            edges_eta = sum(edge.weight for edge in edges)
            edge_ids = [edge.segment_id for edge in edges]
            utilization = [
                max(edge.active, 0) / max(edge.capacity, 1)
                for edge in edges
            ]
            average_utilization = sum(utilization) / len(utilization) if utilization else 0
            live_segment_count = sum(edge.has_live_traffic for edge in edges)
            route_options.append({
                "route_geojson": {"type": "LineString", "coordinates": coordinates},
                "eta_seconds": edges_eta + snap_seconds,
                "distance_m": edges_distance + snap_distance_m,
                "segment_ids": edge_ids,
                "average_utilization": average_utilization,
                "max_utilization": max(utilization, default=0),
                "live_segment_count": live_segment_count,
                "estimated_segment_count": len(edges) - live_segment_count if SIMULATE_TRAFFIC else 0,
                "is_congested": average_utilization > ROUTE1_CONGESTION_THRESHOLD,
                "is_recommended": index == 0,
            })
        route_options.sort(key=lambda option: option["eta_seconds"])
        if not route_options:
            raise HTTPException(status_code=500, detail="The road graph returned a route without drawable geometry.")
        route1_utilization = float(route_options[0]["average_utilization"])
        route1_congested = route_is_congested(route_options[0])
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
                    len(route_options),
                    route1_congested,
                    rolling_score,
                )
                equity_delta = equity_for_route_index(recommended_index, route_options)
                for index, option in enumerate(route_options):
                    option["is_recommended"] = index == recommended_index

                primary_option = route_options[recommended_index]
                segment_ids = primary_option["segment_ids"]
                eta_seconds = float(primary_option["eta_seconds"])
                distance_m = float(primary_option["distance_m"])
                assigned_utilization = float(primary_option["average_utilization"])
                message = route_assignment_reason(
                    recommended_index,
                    len(route_options),
                    route1_congested,
                    route1_utilization,
                    rolling_score,
                )
                reason = route_traffic_reason(
                    route1_congested,
                    recommended_index,
                    route1_utilization,
                    assigned_utilization,
                    len(route_options),
                    rolling_score,
                )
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
            route1_utilization = float(quote["route_options"][0].get("average_utilization", 0))
            assigned_utilization = float(route_option.get("average_utilization", 0))
            route1_congested = route_is_congested(quote["route_options"][0])
            rolling_score_before = float(quote["equity_score"])
            equity_delta = equity_for_route_index(route_index, quote["route_options"])
            eta_seconds = float(route_option["eta_seconds"])
            distance_m = float(route_option["distance_m"])
            message = route_assignment_reason(
                route_index,
                len(quote["route_options"]),
                route1_congested,
                route1_utilization,
                rolling_score_before,
            )
            reason = route_traffic_reason(
                route1_congested,
                route_index,
                route1_utilization,
                assigned_utilization,
                len(quote["route_options"]),
                rolling_score_before,
            )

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
            rolling_score = apply_equity_delta(connection, user["id"], equity_delta)
            connection.execute(
                """
                DELETE FROM public.trip_history
                WHERE user_id = %s
                  AND id NOT IN (
                    SELECT id
                    FROM public.trip_history
                    WHERE user_id = %s
                    ORDER BY created_at DESC, id DESC
                    LIMIT 10
                  )
                """,
                (user["id"], user["id"]),
            )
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
