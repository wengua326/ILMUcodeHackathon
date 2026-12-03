"""Rapid KL GTFS Static loader, daily cache, polyline geometry, and stop projection."""

from __future__ import annotations

import csv
import io
import logging
import math
import time
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from .config import GTFS_CACHE_DIR, GTFS_CATEGORY, GTFS_STATIC_MAX_AGE_SEC, GTFS_STATIC_URL, MYT
from .walking import haversine_m

logger = logging.getLogger(__name__)

# Equirectangular projection constants around Kuala Lumpur (~3.14 deg N)
METERS_PER_DEG_LAT = 110574.0
COS_KL_LAT = math.cos(math.radians(3.14))
METERS_PER_DEG_LON = 111320.0 * COS_KL_LAT


@dataclass(frozen=True)
class ShapePoint:
    lat: float
    lon: float
    cum_dist_m: float


@dataclass(frozen=True)
class OrderedStop:
    stop_id: str
    stop_name: str
    stop_sequence: int
    lat: float
    lon: float
    dist_along_shape_m: float


def _project_point_to_segment(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> tuple[float, float]:
    """Return (t in [0, 1], squared_distance) of point P projected onto segment AB."""
    dx = bx - ax
    dy = by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-9:
        return 0.0, (px - ax) ** 2 + (py - ay) ** 2
    t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
    t = max(0.0, min(1.0, t))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    dist_sq = (px - proj_x) ** 2 + (py - proj_y) ** 2
    return t, dist_sq


class GTFSStaticStore:
    """Loads, caches, and indexes Rapid KL GTFS Static data in memory."""

    def __init__(self, cache_dir: Path = GTFS_CACHE_DIR) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.zip_path = self.cache_dir / f"{GTFS_CATEGORY}.zip"

        self.routes: dict[str, dict[str, Any]] = {}
        self.stops: dict[str, dict[str, Any]] = {}
        self.trips: dict[str, dict[str, Any]] = {}
        self.shapes: dict[str, list[ShapePoint]] = {}
        self.shape_stops: dict[str, list[OrderedStop]] = {}
        self.route_shapes: dict[str, list[str]] = defaultdict(list)
        # (route_id, stop_id, service_id) -> list of "HH:MM:SS" strings
        self.scheduled_times: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        self.loaded_at: float = 0.0

    def ensure_loaded(self, force_refresh: bool = False) -> None:
        if self.routes and not force_refresh:
            if (time.time() - self.loaded_at) < GTFS_STATIC_MAX_AGE_SEC:
                return

        need_download = force_refresh or not self.zip_path.exists()
        if not need_download:
            age = time.time() - self.zip_path.stat().st_mtime
            if age > GTFS_STATIC_MAX_AGE_SEC:
                need_download = True

        if need_download:
            try:
                logger.info("Downloading Rapid KL GTFS Static from %s ...", GTFS_STATIC_URL)
                resp = requests.get(GTFS_STATIC_URL, timeout=30)
                resp.raise_for_status()
                tmp_path = self.zip_path.with_suffix(".zip.tmp")
                tmp_path.write_bytes(resp.content)
                tmp_path.replace(self.zip_path)
                logger.info("Cached GTFS Static ZIP (%d bytes)", len(resp.content))
            except Exception as exc:
                logger.warning("GTFS Static download failed: %s", exc)
                if not self.zip_path.exists():
                    raise

        self._parse_zip(self.zip_path)
        self.loaded_at = time.time()

    def _parse_zip(self, zip_path: Path) -> None:
        routes: dict[str, dict[str, Any]] = {}
        stops: dict[str, dict[str, Any]] = {}
        trips: dict[str, dict[str, Any]] = {}
        route_shapes: dict[str, list[str]] = defaultdict(list)
        representative_trip_for_shape: dict[str, str] = {}

        with zipfile.ZipFile(zip_path, "r") as zf:
            with zf.open("routes.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    rid = row["route_id"].strip()
                    routes[rid] = {
                        "route_id": rid,
                        "route_short_name": row.get("route_short_name", rid).strip() or rid,
                        "route_long_name": row.get("route_long_name", "").strip(),
                        "route_color": row.get("route_color", "006CFF").strip() or "006CFF",
                    }

            with zf.open("stops.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    sid = row["stop_id"].strip()
                    try:
                        lat = float(row["stop_lat"])
                        lon = float(row["stop_lon"])
                    except (ValueError, TypeError):
                        continue
                    stops[sid] = {
                        "stop_id": sid,
                        "stop_name": row.get("stop_name", sid).strip(),
                        "stop_desc": row.get("stop_desc", "").strip(),
                        "lat": lat,
                        "lon": lon,
                    }

            with zf.open("trips.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    tid = row["trip_id"].strip()
                    rid = row["route_id"].strip()
                    shid = row.get("shape_id", "").strip()
                    sid = row.get("service_id", "weekday").strip()
                    direction = row.get("direction_id", "0").strip()
                    trips[tid] = {
                        "trip_id": tid,
                        "route_id": rid,
                        "shape_id": shid,
                        "service_id": sid,
                        "direction_id": direction,
                    }
                    if shid and shid not in route_shapes[rid]:
                        route_shapes[rid].append(shid)
                    if shid and shid not in representative_trip_for_shape:
                        representative_trip_for_shape[shid] = tid

            # Parse shapes.txt -> ordered ShapePoint with cumulative meters
            raw_shapes: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
            with zf.open("shapes.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    shid = row["shape_id"].strip()
                    try:
                        seq = int(row["shape_pt_sequence"])
                        lat = float(row["shape_pt_lat"])
                        lon = float(row["shape_pt_lon"])
                    except (ValueError, TypeError):
                        continue
                    raw_shapes[shid].append((seq, lat, lon))

            shapes: dict[str, list[ShapePoint]] = {}
            for shid, pts in raw_shapes.items():
                pts.sort(key=lambda x: x[0])
                ordered: list[ShapePoint] = []
                cum = 0.0
                prev_lat, prev_lon = pts[0][1], pts[0][2]
                for idx, (_, lat, lon) in enumerate(pts):
                    if idx > 0:
                        cum += haversine_m(prev_lat, prev_lon, lat, lon)
                    ordered.append(ShapePoint(lat=lat, lon=lon, cum_dist_m=cum))
                    prev_lat, prev_lon = lat, lon
                shapes[shid] = ordered

            # Parse stop_times.txt for representative trip stop sequences + scheduled times (last bus)
            rep_trips = set(representative_trip_for_shape.values())
            rep_stop_rows: dict[str, list[tuple[int, str]]] = defaultdict(list)
            scheduled_times: dict[tuple[str, str, str], list[str]] = defaultdict(list)

            with zf.open("stop_times.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    tid = row["trip_id"].strip()
                    sid = row["stop_id"].strip()
                    trip = trips.get(tid)
                    if trip is None:
                        continue
                    arr = row.get("arrival_time", "").strip()
                    if arr:
                        scheduled_times[(trip["route_id"], sid, trip["service_id"])].append(arr)
                    if tid in rep_trips:
                        try:
                            seq = int(row["stop_sequence"])
                        except (ValueError, TypeError):
                            continue
                        rep_stop_rows[tid].append((seq, sid))

        self.routes = routes
        self.stops = stops
        self.trips = trips
        self.shapes = shapes
        self.route_shapes = route_shapes
        self.scheduled_times = scheduled_times

        # Build monotonically increasing stop projections along each shape
        shape_stops: dict[str, list[OrderedStop]] = {}
        for shid, tid in representative_trip_for_shape.items():
            rows = sorted(rep_stop_rows.get(tid, []), key=lambda x: x[0])
            ordered_stops: list[OrderedStop] = []
            min_dist = 0.0
            for seq, sid in rows:
                s_info = stops.get(sid)
                if not s_info:
                    continue
                if shid in shapes and len(shapes[shid]) >= 2:
                    dist_m, _ = self.project_point_onto_shape(
                        shid, s_info["lat"], s_info["lon"], min_dist_m=min_dist
                    )
                    min_dist = dist_m
                else:
                    dist_m = float(seq * 400)
                ordered_stops.append(
                    OrderedStop(
                        stop_id=sid,
                        stop_name=s_info["stop_name"],
                        stop_sequence=seq,
                        lat=s_info["lat"],
                        lon=s_info["lon"],
                        dist_along_shape_m=dist_m,
                    )
                )
            shape_stops[shid] = ordered_stops

        self.shape_stops = shape_stops
        logger.info(
            "GTFS Static loaded: %d routes, %d stops, %d trips, %d shapes",
            len(self.routes),
            len(self.stops),
            len(self.trips),
            len(self.shapes),
        )

    # ------------------------------------------------------------------
    # Geometric projection & route/stop queries
    # ------------------------------------------------------------------
    def project_point_onto_shape(
        self,
        shape_id: str,
        lat: float,
        lon: float,
        min_dist_m: float = 0.0,
    ) -> tuple[float, float]:
        """Project (lat, lon) onto polyline `shape_id`.

        Returns (distance_along_shape_m, cross_track_error_m).
        If `min_dist_m > 0`, prefers segments at or beyond `min_dist_m` (handles loops cleanly).
        """
        pts = self.shapes.get(shape_id)
        if not pts or len(pts) < 2:
            return 0.0, 99999.0

        px = lon * METERS_PER_DEG_LON
        py = lat * METERS_PER_DEG_LAT

        best_dist_sq = float("inf")
        best_along_m = 0.0

        # First pass respecting min_dist_m for monotonic loop disambiguation
        for i in range(len(pts) - 1):
            p0 = pts[i]
            p1 = pts[i + 1]
            if p1.cum_dist_m < min_dist_m - 15.0:
                continue
            ax, ay = p0.lon * METERS_PER_DEG_LON, p0.lat * METERS_PER_DEG_LAT
            bx, by = p1.lon * METERS_PER_DEG_LON, p1.lat * METERS_PER_DEG_LAT
            t, d_sq = _project_point_to_segment(px, py, ax, ay, bx, by)
            if d_sq < best_dist_sq:
                best_dist_sq = d_sq
                seg_len = p1.cum_dist_m - p0.cum_dist_m
                best_along_m = p0.cum_dist_m + t * seg_len

        # Fallback to full polyline if min_dist_m excluded everything or projection was far
        if best_dist_sq == float("inf") or (min_dist_m > 0 and best_dist_sq > 250.0 * 250.0):
            for i in range(len(pts) - 1):
                p0 = pts[i]
                p1 = pts[i + 1]
                ax, ay = p0.lon * METERS_PER_DEG_LON, p0.lat * METERS_PER_DEG_LAT
                bx, by = p1.lon * METERS_PER_DEG_LON, p1.lat * METERS_PER_DEG_LAT
                t, d_sq = _project_point_to_segment(px, py, ax, ay, bx, by)
                if d_sq < best_dist_sq:
                    best_dist_sq = d_sq
                    seg_len = p1.cum_dist_m - p0.cum_dist_m
                    best_along_m = p0.cum_dist_m + t * seg_len

        return best_along_m, math.sqrt(best_dist_sq)

    def resolve_shape_for_vehicle(
        self,
        trip_id: str,
        route_id: str,
        lat: float,
        lon: float,
    ) -> str | None:
        """Resolve a live bus's shape_id via trips.txt, trip_id convention, or geometric match."""
        if trip_id and trip_id in self.trips:
            shid = self.trips[trip_id].get("shape_id")
            if shid in self.shapes:
                return shid

        # Rapid KL trip_id format: weekday_U7830_U783002_2 -> parts[2] is shape_id
        if trip_id:
            parts = trip_id.split("_")
            if len(parts) >= 3 and parts[2] in self.shapes:
                return parts[2]

        # Geometric fallback among shapes for this route_id
        candidates = self.route_shapes.get(route_id, [])
        if len(candidates) == 1:
            return candidates[0]
        best_shid = None
        best_err = float("inf")
        for shid in candidates:
            _, err = self.project_point_onto_shape(shid, lat, lon)
            if err < best_err:
                best_err = err
                best_shid = shid
        return best_shid

    def get_route_stops(self, route_id: str) -> list[dict[str, Any]]:
        """Return ordered stops for all directions/shapes of a route."""
        seen: set[tuple[str, str]] = set()
        results: list[dict[str, Any]] = []
        for shid in self.route_shapes.get(route_id, []):
            stops = self.shape_stops.get(shid, [])
            headsign = stops[-1].stop_name if stops else ""
            for s in stops:
                key = (shid, s.stop_id)
                if key in seen:
                    continue
                seen.add(key)
                results.append(
                    {
                        "stop_id": s.stop_id,
                        "stop_name": s.stop_name,
                        "stop_sequence": s.stop_sequence,
                        "shape_id": shid,
                        "direction_label": f"Towards {headsign}" if headsign else shid,
                        "lat": s.lat,
                        "lon": s.lon,
                        "dist_along_shape_m": round(s.dist_along_shape_m, 1),
                    }
                )
        return results

    def get_shape_coords(self, shape_id: str) -> list[list[float]]:
        pts = self.shapes.get(shape_id, [])
        return [[round(p.lat, 6), round(p.lon, 6)] for p in pts]

    def get_route_shapes_geojson(self, route_id: str) -> list[dict[str, Any]]:
        out = []
        for shid in self.route_shapes.get(route_id, []):
            stops = self.shape_stops.get(shid, [])
            headsign = stops[-1].stop_name if stops else shid
            out.append(
                {
                    "shape_id": shid,
                    "direction_label": f"Towards {headsign}",
                    "coordinates": self.get_shape_coords(shid),
                    "total_length_km": round(
                        (self.shapes[shid][-1].cum_dist_m / 1000.0)
                        if self.shapes.get(shid)
                        else 0.0,
                        2,
                    ),
                }
            )
        return out

    def find_stop_on_shape(self, shape_id: str, stop_id: str) -> OrderedStop | None:
        for s in self.shape_stops.get(shape_id, []):
            if s.stop_id == stop_id:
                return s
        return None

    def get_last_bus_info(
        self, route_id: str, stop_id: str, now_ts: int | None = None
    ) -> dict[str, Any] | None:
        """Check GTFS Static stop_times.txt for the final scheduled bus of the night."""
        ts = now_ts or int(time.time())
        dt = datetime.fromtimestamp(ts, tz=MYT)
        service_id = "weekend" if dt.weekday() >= 5 else "weekday"

        times = self.scheduled_times.get((route_id, stop_id, service_id))
        if not times:
            alt = "weekday" if service_id == "weekend" else "weekend"
            times = self.scheduled_times.get((route_id, stop_id, alt))
        if not times:
            return None

        def _to_sec(hms: str) -> int:
            try:
                h, m, s = hms.split(":")
                return int(h) * 3600 + int(m) * 60 + int(s)
            except Exception:
                return -1

        valid = [(t, _to_sec(t)) for t in times if _to_sec(t) >= 0]
        if not valid:
            return None

        last_str, last_sec = max(valid, key=lambda x: x[1])
        now_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
        remaining_sec = last_sec - now_sec

        # Normalize display time (GTFS can use 24:xx for post-midnight)
        hh = (last_sec // 3600) % 24
        mm = (last_sec % 3600) // 60
        display_time = f"{hh:02d}:{mm:02d}"

        return {
            "last_bus_time": display_time,
            "minutes_until_last_bus": round(remaining_sec / 60.0, 1),
            "warn_last_bus": 0 <= remaining_sec <= 1800,  # within 30 min
            "service_ended": remaining_sec < 0 and dt.hour >= 21,
        }
