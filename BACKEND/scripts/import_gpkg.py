"""Import the routable lines from the Bengaluru GeoPackage into public.road_segments."""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from uuid import uuid4

import geopandas as gpd
import pandas as pd
import pyogrio
from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text


BACKEND_DIR = Path(__file__).resolve().parents[1]
GPKG_PATH = BACKEND_DIR / "Data" / "bengaluru.gpkg"
ROAD_TABLE = "road_segments"

DRIVABLE_TYPES = {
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
    "unclassified",
    "residential",
    "living_street",
}


def first_tag(value: object) -> object:
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def fallback_speed(highway: str) -> float:
    if highway in {"motorway", "trunk", "primary", "motorway_link", "trunk_link", "primary_link"}:
        return 45.0
    if highway in {"secondary", "tertiary", "secondary_link", "tertiary_link"}:
        return 30.0
    return 20.0


def road_capacity(highway: str) -> int:
    if highway in {"motorway", "trunk", "primary", "motorway_link", "trunk_link", "primary_link"}:
        return 60
    if highway in {"secondary", "tertiary", "secondary_link", "tertiary_link"}:
        return 35
    return 15


def parse_speed(value: object, fallback: float) -> float:
    value = first_tag(value)
    if value is None or pd.isna(value):
        return fallback

    speed_text = str(value).strip().lower()
    match = re.search(r"\d+(?:\.\d+)?", speed_text)
    if not match:
        return fallback

    speed = float(match.group())
    if "mph" in speed_text:
        speed *= 1.609344
    return speed if speed > 0 else fallback


def row_speed(row: pd.Series, direction: str, fallback: float) -> float:
    if direction == "forward":
        fields = ("maxspeed:forward", "maxspeed_forward", "maxspeed")
    else:
        fields = ("maxspeed:backward", "maxspeed_backward", "maxspeed")

    for field in fields:
        if field in row.index:
            value = row[field]
            if value is not None and not pd.isna(value):
                return parse_speed(value, fallback)
    return fallback


def read_roads(layer: str) -> gpd.GeoDataFrame:
    if not GPKG_PATH.is_file():
        raise FileNotFoundError(f"GeoPackage not found: {GPKG_PATH}")

    available_layers = {str(name) for name, _geometry_type in pyogrio.list_layers(GPKG_PATH)}
    if layer not in available_layers:
        raise ValueError(f"Layer '{layer}' not found. Available layers: {', '.join(sorted(available_layers))}")

    print(f"Reading {GPKG_PATH.name}, layer '{layer}'...")
    roads = gpd.read_file(GPKG_PATH, layer=layer, engine="pyogrio")
    if "highway" not in roads.columns:
        raise ValueError(f"Layer '{layer}' has no 'highway' attribute.")

    roads["highway"] = roads["highway"].map(first_tag)
    roads = roads.loc[
        roads["highway"].isin(DRIVABLE_TYPES)
        & roads.geometry.notna()
        & ~roads.geometry.is_empty
    ].copy()
    if roads.empty:
        raise ValueError("No drivable road features were found in the selected layer.")

    if roads.crs is None:
        raise ValueError("The GeoPackage layer has no CRS; assign its source CRS before importing.")

    roads = roads.to_crs("EPSG:4326")
    roads = roads.explode(index_parts=False).reset_index(drop=True)
    roads = roads.loc[roads.geometry.geom_type == "LineString"].copy()

    # Bengaluru is in UTM zone 43N, which gives a useful metric length estimate.
    roads_metric = roads.to_crs("EPSG:32643")
    roads["length_m"] = roads_metric.geometry.length.astype(float)
    roads = roads.loc[roads["length_m"] > 0].copy()

    roads["_fallback_speed"] = roads["highway"].map(fallback_speed)
    roads["_forward_speed"] = roads.apply(
        lambda row: row_speed(row, "forward", row["_fallback_speed"]), axis=1
    )
    roads["_backward_speed"] = roads.apply(
        lambda row: row_speed(row, "backward", row["_forward_speed"]), axis=1
    )
    roads["road_capacity"] = roads["highway"].map(road_capacity).astype(int)

    start_coords = roads.geometry.map(lambda geometry: (round(geometry.coords[0][0], 6), round(geometry.coords[0][1], 6)))
    end_coords = roads.geometry.map(lambda geometry: (round(geometry.coords[-1][0], 6), round(geometry.coords[-1][1], 6)))
    node_to_id = {coordinate: index + 1 for index, coordinate in enumerate(sorted(set(start_coords) | set(end_coords)))}
    roads["u"] = start_coords.map(node_to_id).astype("int64")
    roads["v"] = end_coords.map(node_to_id).astype("int64")
    roads["maxspeed_forward"] = roads["_forward_speed"]

    oneway = roads.get("oneway", pd.Series("no", index=roads.index)).fillna("no").astype(str).str.strip().str.lower()
    forward = roads.loc[~oneway.isin({"-1", "reverse"})].copy()
    reverse = roads.loc[~oneway.isin({"yes", "1", "true"})].copy()
    reverse["u"], reverse["v"] = reverse["v"].copy(), reverse["u"].copy()
    reverse["geometry"] = reverse.geometry.reverse()
    reverse["maxspeed_forward"] = reverse["_backward_speed"]

    edges = pd.concat([forward, reverse], ignore_index=True)
    edges["base_time_sec"] = edges["length_m"] / (edges["maxspeed_forward"] * 1000.0 / 3600.0)
    edges["active_vehicles"] = 0

    if "osm_id" in edges.columns:
        osm_id = pd.to_numeric(edges["osm_id"], errors="coerce").fillna(0).astype("int64")
    else:
        osm_id = pd.Series(0, index=edges.index, dtype="int64")

    if "name" in edges.columns:
        name = edges["name"].map(first_tag).fillna("Unnamed Road").astype(str)
    else:
        name = pd.Series("Unnamed Road", index=edges.index, dtype="object")

    return gpd.GeoDataFrame(
        {
            "osm_id": osm_id,
            "u": edges["u"].astype("int64"),
            "v": edges["v"].astype("int64"),
            "name": name,
            "highway": edges["highway"].astype(str),
            "length_m": edges["length_m"].astype(float),
            "base_time_sec": edges["base_time_sec"].astype(float),
            "maxspeed_forward": edges["maxspeed_forward"].astype(float),
            "active_vehicles": edges["active_vehicles"].astype(int),
            "capacity": edges["road_capacity"].astype(int),
            "geom": edges.geometry,
        },
        geometry="geom",
        crs="EPSG:4326",
    )


def database_url() -> str:
    url = os.getenv("SUPABASE_DB_URL", "").strip()
    if not url:
        raise RuntimeError("Set SUPABASE_DB_URL in BACKEND/.env before uploading.")
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def import_roads(roads: gpd.GeoDataFrame, force: bool) -> None:
    engine = create_engine(database_url(), pool_pre_ping=True)
    stage_table = f"road_segments_import_{uuid4().hex[:12]}"

    try:
        if not inspect(engine).has_table(ROAD_TABLE, schema="public"):
            raise RuntimeError("public.road_segments does not exist. Apply the Supabase migration first.")

        with engine.connect() as connection:
            existing_rows = int(connection.execute(text("SELECT COUNT(*) FROM public.road_segments")).scalar_one())

        if existing_rows and not force:
            print(f"public.road_segments already has {existing_rows:,} rows; skipping to prevent duplicate imports.")
            print("Use --force to replace its rows with this GeoPackage import.")
            return

        print(f"Preparing {len(roads):,} directed road segments...")
        roads.to_postgis(stage_table, engine, schema="public", if_exists="fail", index=False)

        columns = (
            "osm_id, u, v, name, highway, length_m, base_time_sec, "
            "capacity, active_vehicles, geom"
        )
        with engine.begin() as connection:
            if force:
                connection.execute(text("DELETE FROM public.road_segments"))
            connection.execute(
                text(
                    f"INSERT INTO public.road_segments ({columns}) "
                    f"SELECT {columns} FROM public.{stage_table}"
                )
            )

        print(f"Imported {len(roads):,} directed road segments into public.road_segments.")
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"DROP TABLE IF EXISTS public.{stage_table}"))
        engine.dispose()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layer", default=os.getenv("GPKG_LAYER", "lines"), help="GeoPackage layer to import.")
    parser.add_argument("--dry-run", action="store_true", help="Prepare features without connecting to Supabase.")
    parser.add_argument("--force", action="store_true", help="Replace rows already in public.road_segments.")
    return parser.parse_args()


def main() -> None:
    load_dotenv(BACKEND_DIR / ".env")
    args = parse_args()
    roads = read_roads(args.layer)

    if args.dry_run:
        print(f"Dry run: prepared {len(roads):,} directed road segments; no database changes made.")
        return

    import_roads(roads, force=args.force)


if __name__ == "__main__":
    main()
