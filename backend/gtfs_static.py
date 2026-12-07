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

from .config import (
    GTFS_CACHE_DIR,
    GTFS_CATEGORY,
    GTFS_CATEGORIES,
    GTFS_STATIC_MAX_AGE_SEC,
    gtfs_static_url,
    MYT,
)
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


def _hms_to_sec(hms: str) -> int:
    try:
        h, m, s = hms.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    except Exception:
        return -1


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
        # (route_id, stop_sequence, stop_id, service_id) -> list of "HH:MM:SS"
        self.scheduled_times_by_seq: dict[tuple[str, int, str, str], list[str]] = defaultdict(list)
        # trip_id -> ordered [(stop_sequence, stop_id, arrival, departure)]
        self.trip_stop_times: dict[str, list[tuple[int, str, str, str]]] = {}
        # calendar.txt rows: service_id -> day-of-week flags + date range
        self.calendar: dict[str, dict[str, Any]] = {}
        # route_code (e.g. "T815") -> static route_id (e.g. "30000016")
        self.route_code_to_id: dict[str, str] = {}
        self.loaded_at: float = 0.0

    def ensure_loaded(self, force_refresh: bool = False) -> None:
        if self.routes and not force_refresh:
            if (time.time() - self.loaded_at) < GTFS_STATIC_MAX_AGE_SEC:
                return

        for category in GTFS_CATEGORIES:
            zip_path = self.cache_dir / f"{category}.zip"
            need_download = force_refresh or not zip_path.exists()
            if not need_download:
                age = time.time() - zip_path.stat().st_mtime
                if age > GTFS_STATIC_MAX_AGE_SEC:
                    need_download = True
            if need_download:
                try:
                    url = gtfs_static_url(category)
                    logger.info("Downloading GTFS Static from %s ...", url)
                    resp = requests.get(url, timeout=60)
                    resp.raise_for_status()
                    tmp_path = zip_path.with_suffix(".zip.tmp")
                    tmp_path.write_bytes(resp.content)
                    tmp_path.replace(zip_path)
                    logger.info("Cached %s GTFS Static ZIP (%d bytes)", category, len(resp.content))
                except Exception as exc:
                    logger.warning("GTFS Static download failed for %s: %s", category, exc)
                    if not zip_path.exists():
                        if category == GTFS_CATEGORIES[0]:
                            raise
                        continue  # secondary category is best-effort

            if zip_path.exists():
                self._parse_zip(zip_path, category)

        self.loaded_at = time.time()

    def _parse_zip(self, zip_path: Path, category: str = "") -> None:
        routes: dict[str, dict[str, Any]] = self.routes
        stops: dict[str, dict[str, Any]] = self.stops
        trips: dict[str, dict[str, Any]] = self.trips
        route_shapes: dict[str, list[str]] = self.route_shapes
        representative_trip_for_shape: dict[str, str] = {}
        headsigns: dict[str, str] = {}  # route_id -> first trip_headsign seen
        calendar: dict[str, dict[str, Any]] = {}
        shapes: dict[str, list[ShapePoint]] = {}
        trip_stop_times: dict[str, list[tuple[int, str, str, str]]] = {}
        scheduled_times: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        scheduled_times_by_seq: dict[tuple[str, int, str, str], list[str]] = defaultdict(list)
        shape_stops: dict[str, list[OrderedStop]] = {}

        with zipfile.ZipFile(zip_path, "r") as zf:
            with zf.open("routes.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    rid = row["route_id"].strip()
                    if rid in routes:
                        continue  # first feed wins on collisions
                    routes[rid] = {
                        "route_id": rid,
                        "route_short_name": row.get("route_short_name", rid).strip() or rid,
                        "route_long_name": row.get("route_long_name", "").strip(),
                        "route_color": row.get("route_color", "006CFF").strip() or "006CFF",
                        "category": category,
                    }

            with zf.open("stops.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    sid = row["stop_id"].strip()
                    try:
                        lat = float(row["stop_lat"])
                        lon = float(row["stop_lon"])
                    except (ValueError, TypeError):
                        continue
                    if sid in stops:
                        continue  # first feed wins
                    stops[sid] = {
                        "stop_id": sid,
                        "stop_name": row.get("stop_name", sid).strip(),
                        "stop_desc": row.get("stop_desc", "").strip(),
                        "lat": lat,
                        "lon": lon,
                    }

            # calendar.txt: service_id -> weekday flags (supports both numeric
            # rapid-bus-mrtfeeder ids and rapid-bus-kl's absence of calendar.txt)
            if "calendar.txt" in zf.namelist():
                with zf.open("calendar.txt") as f:
                    day_fields = [
                        "monday",
                        "tuesday",
                        "wednesday",
                        "thursday",
                        "friday",
                        "saturday",
                        "sunday",
                    ]
                    for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                        sid = row["service_id"].strip()
                        calendar[sid] = {
                            "days": {
                                i: row.get(day_fields[i], "0").strip() == "1"
                                for i in range(7)
                            },
                            "start_date": row.get("start_date", "").strip(),
                            "end_date": row.get("end_date", "").strip(),
                        }

            with zf.open("trips.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    tid = row["trip_id"].strip()
                    rid = row["route_id"].strip()
                    if tid in trips:
                        continue  # first feed wins
                    shid = row.get("shape_id", "").strip()
                    sid = row.get("service_id", "weekday").strip()
                    direction = row.get("direction_id", "0").strip()
                    headsign = row.get("trip_headsign", "").strip()
                    trips[tid] = {
                        "trip_id": tid,
                        "route_id": rid,
                        "shape_id": shid,
                        "service_id": sid,
                        "direction_id": direction,
                        "trip_headsign": headsign,
                    }
                    if shid and shid not in route_shapes[rid]:
                        route_shapes[rid].append(shid)
                    if shid and shid not in representative_trip_for_shape:
                        representative_trip_for_shape[shid] = tid
                    if headsign and rid not in headsigns:
                        headsigns[rid] = headsign

            # Parse shapes.txt -> ordered ShapePoint with cumulative meters
            raw_shapes: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
            with zf.open("shapes.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    shid = row["shape_id"].strip()
                    if shid in shapes:
                        continue  # first feed wins
                    try:
                        seq = int(row["shape_pt_sequence"])
                        lat = float(row["shape_pt_lat"])
                        lon = float(row["shape_pt_lon"])
                    except (ValueError, TypeError):
                        continue
                    raw_shapes[shid].append((seq, lat, lon))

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

            # Parse stop_times.txt: full per-trip sequences (loop-aware) + scheduled times
            rep_trips = set(representative_trip_for_shape.values())
            rep_stop_rows: dict[str, list[tuple[int, str]]] = defaultdict(list)
            trip_stop_times: dict[str, list[tuple[int, str, str, str]]] = defaultdict(list)

            with zf.open("stop_times.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    tid = row["trip_id"].strip()
                    sid = row["stop_id"].strip()
                    trip = trips.get(tid)
                    if trip is None:
                        continue
                    try:
                        seq = int(row["stop_sequence"])
                    except (ValueError, TypeError):
                        continue
                    dep = row.get("departure_time", "").strip() or row.get(
                        "arrival_time", ""
                    ).strip()
                    arr = row.get("arrival_time", "").strip()
                    trip_stop_times[tid].append((seq, sid, arr, dep))
                    if dep:
                        scheduled_times[(trip["route_id"], sid, trip["service_id"])].append(dep)
                        scheduled_times_by_seq[
                            (trip["route_id"], seq, sid, trip["service_id"])
                        ].append(dep)
                    if tid in rep_trips:
                        rep_stop_rows[tid].append((seq, sid))

        # Normalize MRT-feeder schema: route_short_name is empty and route_long_name
        # holds the route code (e.g. "T815"); derive human names from trip_headsign.
        # rapid-bus-kl routes keep their own short names (e.g. "T789").
        route_code_to_id: dict[str, str] = dict(self.route_code_to_id)
        for rid, r in routes.items():
            long_name = r["route_long_name"]
            if long_name and long_name not in route_code_to_id:
                route_code_to_id[long_name] = rid
            headsign = headsigns.get(rid, "")
            if not r["route_short_name"] or r["route_short_name"] == rid:
                if long_name and not long_name.isdigit():
                    r["route_short_name"] = long_name  # e.g. "T815"
                elif headsign:
                    r["route_short_name"] = rid
            if long_name and long_name == r["route_short_name"]:
                # Replace empty/code-only long_name with the human headsign
                r["route_long_name"] = headsign or long_name

        self.routes = routes
        self.stops = stops
        self.trips = trips
        # merge (not overwrite) so multi-category loads accumulate
        self.shapes = {**self.shapes, **shapes}
        for rid, shids in route_shapes.items():
            existing = self.route_shapes.get(rid, [])
            for shid in shids:
                if shid not in existing:
                    existing.append(shid)
            self.route_shapes[rid] = existing
        for k, v in scheduled_times.items():
            self.scheduled_times[k].extend(v)
        for k, v in scheduled_times_by_seq.items():
            self.scheduled_times_by_seq[k].extend(v)
        merged_trip_times = {
            tid: sorted(rows, key=lambda x: x[0])
            for tid, rows in trip_stop_times.items()
        }
        self.trip_stop_times = {**merged_trip_times, **self.trip_stop_times}
        self.calendar = {**self.calendar, **calendar}
        self.route_code_to_id = route_code_to_id

        # Build monotonically increasing stop projections along each shape
        for shid, tid in representative_trip_for_shape.items():
            if shid in self.shape_stops:
                continue  # first feed wins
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

        self.shape_stops = {**self.shape_stops, **shape_stops}
        logger.info(
            "GTFS Static loaded (%s): %d routes, %d stops, %d trips, %d shapes (total)",
            category,
            len(self.routes),
            len(self.stops),
            len(self.trips),
            len(self.shapes),
        )

    # ------------------------------------------------------------------
    # Calendar, route-code normalization, loop-aware queries
    # ------------------------------------------------------------------
    def get_active_service_ids(self, now_ts: int | None = None) -> list[str]:
        """Resolve active service_ids for today's day-of-week (MYT) from calendar.txt.

        Works for both numeric mrtfeeder service ids and rapid-bus-kl's
        literal "weekday"/"weekend" convention (no calendar.txt -> both).
        """
        if not self.calendar:
            return ["weekday", "weekend"]
        dt = datetime.fromtimestamp(now_ts or int(time.time()), tz=MYT)
        today_yyyymmdd = dt.strftime("%Y%m%d")
        active: list[str] = []
        for sid, info in self.calendar.items():
            start = info["start_date"]
            end = info["end_date"]
            if start and today_yyyymmdd < start:
                continue
            if end and today_yyyymmdd > end:
                continue
            if info["days"].get(dt.weekday(), False):
                active.append(sid)
        if not active:
            # Fallback: any service running today regardless of date range
            active = [
                sid
                for sid, info in self.calendar.items()
                if info["days"].get(dt.weekday(), False)
            ]
        # rapid-bus-kl uses literal "weekday"/"weekend" service ids: always append
        # the matching literal so its timetable lookups resolve even without a
        # calendar.txt entry for them.
        literal = "weekend" if dt.weekday() >= 5 else "weekday"
        if literal not in active:
            active.append(literal)
        return active

    def get_last_bus_by_seq(
        self,
        route_id: str,
        stop_sequence: int,
        stop_id: str,
        alighting_stop_id: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any] | None:
        """Final scheduled departure at an exact (seq, stop) for today's services.

        Sequence- and destination-aware: when `alighting_stop_id` is given, only
        trips that reach the alighting stop at a LATER stop_sequence qualify.
        Handles GTFS 24:xx:xx post-midnight seconds (kept > 86400 internally).
        Works for both rapid-bus-mrtfeeder numeric service ids and
        rapid-bus-kl literal "weekday"/"weekend".
        """
        active = self.get_active_service_ids(now_ts)
        best_dep_sec = -1
        best_trip_id: str | None = None
        for tid, trip in self.trips.items():
            if trip["route_id"] != route_id:
                continue
            if trip["service_id"] not in active:
                continue
            rows = self.trip_stop_times.get(tid)
            if not rows:
                continue
            dep_sec = None
            alight_seq = None
            for seq, sid, arr, dep in rows:
                if seq == stop_sequence and sid == stop_id:
                    dep_sec = _hms_to_sec(dep or arr)
                elif alighting_stop_id is not None and sid == alighting_stop_id and seq > stop_sequence:
                    if alight_seq is None or seq < alight_seq:
                        alight_seq = seq
            if dep_sec is None or dep_sec < 0:
                continue
            if alighting_stop_id is not None and alight_seq is None:
                continue  # this trip never reaches the alighting stop after boarding
            if dep_sec > best_dep_sec:
                best_dep_sec = dep_sec
                best_trip_id = tid

        if best_trip_id is None or best_dep_sec < 0:
            return None

        dt = datetime.fromtimestamp(now_ts or int(time.time()), tz=MYT)
        # Normalize display time mod 24h (GTFS 24:xx -> 00:xx next day)
        hh = (best_dep_sec // 3600) % 24
        mm = (best_dep_sec % 3600) // 60
        return {
            "last_bus_time_myt": f"{hh:02d}:{mm:02d}",
            "last_bus_sec": best_dep_sec,
            "last_trip_id": best_trip_id,
            "service_date_myt": dt.strftime("%Y-%m-%d"),
            "source": "Scheduled · Rapid KL Timetable",
        }

    def get_trip_end_sec(self, trip_id: str) -> int | None:
        """Final stop's scheduled arrival/departure seconds-of-day for a trip.

        Supports GTFS 24:xx:xx post-midnight times (returned as-is, i.e. > 86400).
        """
        rows = self.trip_stop_times.get(trip_id)
        if not rows:
            return None
        last = rows[-1]
        dep = last[3] or last[2]  # (seq, stop_id, arrival, departure)
        sec = _hms_to_sec(dep)
        return sec if sec >= 0 else None

    def normalize_route_id(self, trip_id: str, rt_route_id: str) -> str:
        """Map a GTFS-RT route_id (often the route code, e.g. 'T815') to the static route_id.

        Order: trips.txt lookup via trip_id, then route_code_to_id, then pass-through.
        """
        if trip_id and trip_id in self.trips:
            return self.trips[trip_id]["route_id"]
        if rt_route_id in self.routes:
            return rt_route_id
        mapped = self.route_code_to_id.get(rt_route_id)
        if mapped:
            return mapped
        return rt_route_id

    def find_stop_occurrences_on_shape(
        self, shape_id: str, stop_id: str
    ) -> list[OrderedStop]:
        """Return ALL occurrences of stop_id on a (possibly loop) shape, in sequence order."""
        return [s for s in self.shape_stops.get(shape_id, []) if s.stop_id == stop_id]

    def get_scheduled_departures_by_seq(
        self,
        route_id: str,
        stop_sequence: int,
        stop_id: str,
        service_ids: list[str],
        earliest_sec_of_day: int,
        max_results: int = 5,
    ) -> list[int]:
        """Scheduled departure seconds-of-day at an exact (seq, stop) for given services.

        Only returns times >= earliest_sec_of_day, sorted ascending.
        """
        out: list[int] = []
        for sid in service_ids:
            for hms in self.scheduled_times_by_seq.get((route_id, stop_sequence, stop_id, sid), []):
                sec = _hms_to_sec(hms)
                if sec >= 0 and sec >= earliest_sec_of_day:
                    out.append(sec)
        out.sort()
        return out[:max_results]

    def get_representative_ride_sec(
        self, route_id: str, board_seq: int, board_stop_id: str, alight_seq: int, alight_stop_id: str
    ) -> float | None:
        """Representative scheduled ride duration (sec) between two stop occurrences.

        Scans the route's trips for a stop_times sequence containing board before alight.
        """
        for tid, trip in self.trips.items():
            if trip["route_id"] != route_id or not trip.get("shape_id"):
                continue
            rows = self.trip_stop_times.get(tid)
            if not rows:
                continue
            board_sec = alight_sec = None
            for seq, sid, _arr, dep in rows:
                if seq == board_seq and sid == board_stop_id:
                    board_sec = _hms_to_sec(dep or _arr)
                elif seq == alight_seq and sid == alight_stop_id:
                    alight_sec = _hms_to_sec(dep or _arr)
                    break
            if board_sec is not None and alight_sec is not None and alight_sec > board_sec:
                return float(alight_sec - board_sec)
        return None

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
        """Return ordered stops for all directions/shapes, preserving repeated loop stops."""
        seen: set[tuple[str, int, str]] = set()
        results: list[dict[str, Any]] = []
        for shid in self.route_shapes.get(route_id, []):
            stops = self.shape_stops.get(shid, [])
            headsign = stops[-1].stop_name if stops else ""
            totals: dict[str, int] = defaultdict(int)
            for s in stops:
                totals[s.stop_id] += 1
            seen_counts: dict[str, int] = defaultdict(int)
            for s in stops:
                key = (shid, s.stop_sequence, s.stop_id)
                if key in seen:
                    continue
                seen.add(key)
                seen_counts[s.stop_id] += 1
                results.append(
                    {
                        "stop_id": s.stop_id,
                        "stop_name": s.stop_name,
                        "stop_sequence": s.stop_sequence,
                        "pass_index": seen_counts[s.stop_id],
                        "pass_count": totals[s.stop_id],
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

        times: list[str] = []
        if self.calendar:
            for sid in self.get_active_service_ids(ts):
                times.extend(self.scheduled_times.get((route_id, stop_id, sid), []))
        else:
            service_id = "weekend" if dt.weekday() >= 5 else "weekday"
            times = list(self.scheduled_times.get((route_id, stop_id, service_id)) or [])
            if not times:
                alt = "weekday" if service_id == "weekend" else "weekend"
                times = list(self.scheduled_times.get((route_id, stop_id, alt)) or [])
        if not times:
            return None

        valid = [(t, _hms_to_sec(t)) for t in times if _hms_to_sec(t) >= 0]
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
