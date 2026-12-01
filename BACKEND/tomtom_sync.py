"""Pull sampled live flow from TomTom and apply it to matching road segments."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import requests
from psycopg_pool import ConnectionPool


logger = logging.getLogger("smart_maps.tomtom")
FLOW_URL = "https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/14/json"
MAJOR_HIGHWAYS = [
    "motorway",
    "motorway_link",
    "trunk",
    "trunk_link",
    "primary",
    "primary_link",
    "secondary",
    "secondary_link",
    "tertiary",
    "tertiary_link",
]

# Coordinates are latitude, longitude, as required by TomTom's Flow Segment API.
BENGALURU_CHECKPOINTS = [
    ("Banashankari Bus Stand", 12.9255, 77.5468),
    ("Silk Board Junction", 12.9177, 77.6238),
    ("Jayadeva Flyover", 12.9165, 77.5996),
    ("Nayandahalli Junction", 12.9422, 77.5218),
    ("Marathahalli Bridge", 12.9592, 77.6974),
    ("Bellandur EcoSpace", 12.9260, 77.6762),
    ("KR Puram Hanging Bridge", 13.0012, 77.6780),
    ("Tin Factory", 12.9968, 77.6611),
    ("Hebbal Flyover", 13.0358, 77.5970),
    ("Mekhri Circle", 13.0127, 77.5847),
    ("Yeshwanthpur Circle", 13.0226, 77.5562),
    ("Electronic City Flyover", 12.8452, 77.6602),
    ("MG Road / Trinity", 12.9733, 77.6197),
    ("Koramangala Sony World", 12.9365, 77.6269),
    ("Indiranagar 100ft Rd", 12.9784, 77.6408),
]


@dataclass(slots=True)
class TomTomSyncResult:
    updated_rows: list[dict[str, Any]]
    successful_checkpoints: int
    matched_segments: int
    latest_sync_at: datetime | None


def _flow_geometry(flow: dict[str, Any], lat: float, lon: float) -> tuple[str, float]:
    coordinate_data = flow.get("coordinates", {}).get("coordinate", [])
    if isinstance(coordinate_data, dict):
        coordinate_data = [coordinate_data]
    if not isinstance(coordinate_data, list):
        coordinate_data = []

    coordinates: list[list[float]] = []
    for coordinate in coordinate_data:
        try:
            point_lon = float(coordinate["longitude"])
            point_lat = float(coordinate["latitude"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(point_lon) and math.isfinite(point_lat):
            coordinates.append([point_lon, point_lat])

    if len(coordinates) >= 2:
        shape = {"type": "LineString", "coordinates": coordinates}
        return json.dumps(shape, separators=(",", ":")), 100.0

    point = {"type": "Point", "coordinates": [lon, lat]}
    return json.dumps(point, separators=(",", ":")), 300.0


def sync_tomtom_batch(
    db_pool: ConnectionPool,
    api_key: str,
    start_index: int,
    batch_size: int,
) -> TomTomSyncResult:
    """Fetch a slice of checkpoints and update matching major roads.

    TomTom reports speed and travel time, not vehicle counts. We convert the
    speed deficit into a capacity-scaled pressure value for the app's existing
    BPR routing model. It is an equivalent load, not a measured vehicle count.
    """
    if not api_key:
        return TomTomSyncResult([], 0, 0, None)

    selected = [
        BENGALURU_CHECKPOINTS[(start_index + offset) % len(BENGALURU_CHECKPOINTS)]
        for offset in range(min(batch_size, len(BENGALURU_CHECKPOINTS)))
    ]
    updated_by_id: dict[int, dict[str, Any]] = {}
    successful_checkpoints = 0
    latest_sync_at: datetime | None = None

    with requests.Session() as session:
        for name, lat, lon in selected:
            try:
                response = session.get(
                    FLOW_URL,
                    params={
                        "key": api_key,
                        "point": f"{lat},{lon}",
                        "unit": "kmph",
                    },
                    headers={"Accept": "application/json"},
                    timeout=(3.05, 8),
                )
            except requests.RequestException as error:
                # Do not log the exception text: request URLs include the API key.
                logger.warning("TomTom request failed at %s (%s)", name, type(error).__name__)
                continue

            if response.status_code != 200:
                logger.warning("TomTom returned HTTP %s at %s", response.status_code, name)
                if response.status_code in {401, 403, 429}:
                    break
                continue

            try:
                flow = response.json().get("flowSegmentData", {})
                current_speed = float(flow["currentSpeed"])
                free_flow_speed = float(flow["freeFlowSpeed"])
                confidence = float(flow.get("confidence", 0.0))
            except (ValueError, TypeError, KeyError, AttributeError):
                logger.warning("TomTom returned incomplete flow data at %s", name)
                continue

            if (
                not all(math.isfinite(value) for value in (current_speed, free_flow_speed, confidence))
                or free_flow_speed <= 0
                or current_speed < 0
                or not 0 <= confidence <= 1
            ):
                logger.warning("TomTom returned invalid flow values at %s", name)
                continue

            congestion_ratio = max(0.0, min(1.25, (free_flow_speed - current_speed) / free_flow_speed))
            flow_geojson, match_radius_m = _flow_geometry(flow, lat, lon)
            sync_time = datetime.now(timezone.utc)
            try:
                with db_pool.connection() as connection:
                    with connection.transaction():
                        rows = connection.execute(
                            """
                            UPDATE public.road_segments AS roads
                            SET tomtom_vehicles = ROUND(roads.capacity::NUMERIC * %s::NUMERIC)::INTEGER,
                                active_vehicles = ROUND(roads.capacity::NUMERIC * %s::NUMERIC)::INTEGER
                                  + roads.user_vehicles,
                                tomtom_congestion_ratio = %s,
                                tomtom_current_speed = %s,
                                tomtom_free_flow_speed = %s,
                                tomtom_confidence = %s,
                                last_tomtom_sync = %s
                            FROM (
                              SELECT ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326) AS geom
                            ) AS flow_shape
                            WHERE roads.highway = ANY(%s::TEXT[])
                              AND ST_DWithin(
                                roads.geom::geography,
                                flow_shape.geom::geography,
                                %s
                              )
                            RETURNING roads.id, roads.capacity, roads.active_vehicles,
                                      roads.tomtom_vehicles, roads.user_vehicles,
                                      roads.tomtom_congestion_ratio,
                                      roads.tomtom_current_speed, roads.tomtom_free_flow_speed,
                                      roads.tomtom_confidence, roads.last_tomtom_sync
                            """,
                            (
                                congestion_ratio,
                                congestion_ratio,
                                congestion_ratio,
                                current_speed,
                                free_flow_speed,
                                confidence,
                                sync_time,
                                flow_geojson,
                                MAJOR_HIGHWAYS,
                                match_radius_m,
                            ),
                        ).fetchall()
            except Exception as error:
                logger.warning("TomTom traffic could not be saved for %s (%s)", name, type(error).__name__)
                continue

            successful_checkpoints += 1
            latest_sync_at = sync_time
            if not rows:
                logger.info("TomTom returned flow at %s but no matching major road segment was found", name)
            for row in rows:
                updated_by_id[int(row["id"])] = row

    matched_segments = len(updated_by_id)
    logger.info(
        "TomTom batch finished: %s/%s checkpoints, %s matched road segments",
        successful_checkpoints,
        len(selected),
        matched_segments,
    )
    return TomTomSyncResult(
        updated_rows=list(updated_by_id.values()),
        successful_checkpoints=successful_checkpoints,
        matched_segments=matched_segments,
        latest_sync_at=latest_sync_at if matched_segments else None,
    )


def expire_stale_tomtom_rows(db_pool: ConnectionPool, max_age_minutes: int) -> list[dict[str, Any]]:
    """Remove old TomTom baselines while preserving user-booked vehicle counts."""
    with db_pool.connection() as connection:
        with connection.transaction():
            return connection.execute(
                """
                UPDATE public.road_segments
                SET tomtom_vehicles = 0,
                    active_vehicles = user_vehicles,
                    tomtom_congestion_ratio = NULL,
                    tomtom_current_speed = NULL,
                    tomtom_free_flow_speed = NULL,
                    tomtom_confidence = NULL
                WHERE last_tomtom_sync < NOW() - (%s * INTERVAL '1 minute')
                  AND (tomtom_vehicles > 0 OR tomtom_current_speed IS NOT NULL)
                RETURNING id, capacity, active_vehicles, tomtom_vehicles, user_vehicles,
                          tomtom_congestion_ratio,
                          tomtom_current_speed, tomtom_free_flow_speed,
                          tomtom_confidence, last_tomtom_sync
                """,
                (max_age_minutes,),
            ).fetchall()
