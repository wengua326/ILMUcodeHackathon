"""Rapid KL GTFS-Realtime protobuf fetcher, rolling GPS window, and Peak-Hour Replay engine."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import requests
from google.transit import gtfs_realtime_pb2

from .config import GTFS_CATEGORIES, MYT, gtfs_realtime_url
from .gtfs_static import GTFSStaticStore, ShapePoint
from .walking import haversine_m

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VehiclePing:
    timestamp: int
    lat: float
    lon: float
    speed_raw: float


@dataclass
class LiveVehicle:
    vehicle_id: str
    license_plate: str
    trip_id: str
    route_id: str
    lat: float
    lon: float
    bearing: float
    speed_raw: float
    timestamp: int
    is_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "vehicle_id": self.vehicle_id,
            "license_plate": self.license_plate,
            "trip_id": self.trip_id,
            "route_id": self.route_id,
            "lat": self.lat,
            "lon": self.lon,
            "bearing": self.bearing,
            "speed_raw": self.speed_raw,
            "timestamp": self.timestamp,
            "is_replay": self.is_replay,
        }


def _interpolate_along_shape(
    pts: list[ShapePoint], target_dist_m: float
) -> tuple[float, float, float]:
    """Return (lat, lon, bearing_deg) at `target_dist_m` along a GTFS shape polyline."""
    if not pts:
        return 3.139, 101.6869, 0.0
    if target_dist_m <= 0.0 or len(pts) == 1:
        return pts[0].lat, pts[0].lon, 0.0
    if target_dist_m >= pts[-1].cum_dist_m:
        return pts[-1].lat, pts[-1].lon, 0.0

    for i in range(len(pts) - 1):
        p0, p1 = pts[i], pts[i + 1]
        if p0.cum_dist_m <= target_dist_m <= p1.cum_dist_m:
            span = max(1e-6, p1.cum_dist_m - p0.cum_dist_m)
            frac = (target_dist_m - p0.cum_dist_m) / span
            lat = p0.lat + frac * (p1.lat - p0.lat)
            lon = p0.lon + frac * (p1.lon - p0.lon)
            dlat = p1.lat - p0.lat
            dlon = (p1.lon - p0.lon) * math.cos(math.radians(lat))
            bearing = (math.degrees(math.atan2(dlon, dlat)) + 360.0) % 360.0
            return lat, lon, round(bearing, 1)

    return pts[-1].lat, pts[-1].lon, 0.0


def is_ended_trip_ghost(
    gtfs: GTFSStaticStore,
    vehicle: LiveVehicle,
    rolling_speed_kmh: float | None,
    now_ts: int,
) -> bool:
    """Detect Prasarana 'ghost buses': finished trips still broadcast by GTFS-RT.

    Real T815 buses legitimately run until ~00:05 MYT (last trip 23:30 + loop);
    the filter only excludes a bus when its trip's SCHEDULED end passed by more
    than 30 minutes AND the bus is effectively stationary (depot / parked).
    """
    if vehicle.is_replay:
        return False
    if not vehicle.trip_id:
        return False
    end_sec = gtfs.get_trip_end_sec(vehicle.trip_id)
    if end_sec is None:
        return False
    dt = datetime.fromtimestamp(now_ts, tz=MYT)
    now_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
    # Post-midnight (00:00-02:59) reads as 24:00-26:59 when the trip ends late
    # (>= 20:00), so a 23:30 trip finishing 00:05 compares 24:05 vs 25:xx fairly.
    if now_sec < 3 * 3600 and end_sec >= 20 * 3600:
        now_sec += 24 * 3600
    if now_sec <= end_sec + 1800:
        return False
    stationary = vehicle.speed_raw <= 1.0 and (
        rolling_speed_kmh is None or rolling_speed_kmh < 2.0
    )
    return stationary


class GTFSRealtimeClient:
    """Polls Rapid KL GTFS-RT, tracks rolling 5-ping speed windows, and provides Replay Mode.

    The realtime feed reports `vehicle.trip.route_id` as the route CODE (e.g. "T815"),
    not the static route_id (e.g. "30000016"). The client accepts an optional
    `gtfs` store at fetch time to normalize incoming route_ids so live vehicles
    match GTFS Static routes cleanly.
    """

    def __init__(self, max_pings: int = 5) -> None:
        self.max_pings = max_pings
        self.latest_vehicles: list[LiveVehicle] = []
        self.last_fetched_at: int = 0
        self.last_error: str | None = None
        # vehicle_id -> deque of recent distinct-timestamp VehiclePing
        self._ping_history: dict[str, deque[VehiclePing]] = {}

    def fetch_live(self, gtfs: GTFSStaticStore | None = None) -> list[LiveVehicle]:
        """Fetch live vehicle positions for ALL configured categories and combine them."""
        now = int(time.time())
        vehicles: list[LiveVehicle] = []
        errors: list[str] = []
        for category in GTFS_CATEGORIES:
            try:
                resp = requests.get(gtfs_realtime_url(category), timeout=12)
                resp.raise_for_status()
                feed = gtfs_realtime_pb2.FeedMessage()
                feed.ParseFromString(resp.content)

                for entity in feed.entity:
                    if not entity.HasField("vehicle"):
                        continue
                    v = entity.vehicle
                    pos = v.position
                    if pos.latitude == 0.0 and pos.longitude == 0.0:
                        continue

                    vid = v.vehicle.id or v.vehicle.license_plate or entity.id
                    plate = v.vehicle.license_plate or vid
                    ts = int(v.timestamp) if v.timestamp else now
                    raw_route_id = str(v.trip.route_id or "")
                    # Normalization: mrtfeeder "T815" -> "30000016";
                    # rapid-bus-kl "T7890" already matches static and passes through.
                    route_id = (
                        gtfs.normalize_route_id(str(v.trip.trip_id or ""), raw_route_id)
                        if gtfs is not None
                        else raw_route_id
                    )
                    vehicle = LiveVehicle(
                        vehicle_id=str(vid),
                        license_plate=str(plate),
                        trip_id=str(v.trip.trip_id or ""),
                        route_id=route_id,
                        lat=float(pos.latitude),
                        lon=float(pos.longitude),
                        bearing=float(pos.bearing or 0.0),
                        speed_raw=float(pos.speed or 0.0),
                        timestamp=ts,
                        is_replay=False,
                    )
                    vehicles.append(vehicle)
                    self._record_ping(vehicle)
            except Exception as exc:
                errors.append(f"{category}: {exc}")
                logger.warning("GTFS-RT fetch failed for %s: %s", category, exc)

        if not vehicles and errors and self.latest_vehicles:
            # total failure: keep serving the last known positions
            self.last_error = "; ".join(errors)
            return self.latest_vehicles
        self.last_error = "; ".join(errors) if errors else None
        self.latest_vehicles = vehicles
        self.last_fetched_at = now
        return vehicles

    def _record_ping(self, vehicle: LiveVehicle) -> None:
        hist = self._ping_history.setdefault(
            vehicle.vehicle_id, deque(maxlen=self.max_pings)
        )
        if hist and hist[-1].timestamp == vehicle.timestamp:
            return
        hist.append(
            VehiclePing(
                timestamp=vehicle.timestamp,
                lat=vehicle.lat,
                lon=vehicle.lon,
                speed_raw=vehicle.speed_raw,
            )
        )

    def get_rolling_speed_kmh(self, vehicle_id: str) -> float | None:
        """Compute rolling speed (km/h) over the last 2–5 GPS pings."""
        hist = self._ping_history.get(vehicle_id)
        if not hist or len(hist) < 2:
            return None

        dt_sec = hist[-1].timestamp - hist[0].timestamp
        if dt_sec < 15:
            return None

        total_dist_m = 0.0
        for i in range(len(hist) - 1):
            total_dist_m += haversine_m(
                hist[i].lat, hist[i].lon, hist[i + 1].lat, hist[i + 1].lon
            )

        speed_kmh = (total_dist_m / dt_sec) * 3.6
        # Filter GPS teleport glitches (> 85 km/h urban bus)
        if speed_kmh > 85.0:
            return None
        return round(speed_kmh, 2)

    def get_active_route_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for v in self.latest_vehicles:
            if v.route_id:
                counts[v.route_id] = counts.get(v.route_id, 0) + 1
        return counts

    def build_replay_vehicles(
        self,
        gtfs: GTFSStaticStore,
        route_id: str,
        stop_id: str,
        replay_tick: int = 0,
        boarding_stop_sequence: int | None = None,
        now_ts: int | None = None,
    ) -> tuple[list[LiveVehicle], dict[str, float]]:
        """Generate a deterministic peak-hour replay along the real Rapid KL GTFS polyline.

        Uses genuine Rapid KL shapes.txt geometry and stop_times.txt stop distances so judges
        testing outside 06:00–23:00 MYT can experience real Wait -> Get Ready -> Leave NOW flows.
        `replay_tick` advances 0..60 (each tick = ~15 seconds of simulated peak-hour progress).
        `boarding_stop_sequence` disambiguates the exact loop occurrence for routes with
        repeated stops (e.g. PERPUSTAKAAN UM seq #9 vs #18 on T815).
        Returns (vehicles, rolling_speeds_by_vehicle_id).
        """
        ts = now_ts or int(time.time())
        target_shape = None
        target_stop = None

        for shid in gtfs.route_shapes.get(route_id, []):
            occurrences = gtfs.find_stop_occurrences_on_shape(shid, stop_id)
            if occurrences:
                target_shape = shid
                if boarding_stop_sequence is not None:
                    target_stop = next(
                        (o for o in occurrences if o.stop_sequence == boarding_stop_sequence),
                        occurrences[0],
                    )
                else:
                    target_stop = occurrences[0]
                break

        if not target_shape or not target_stop:
            shapes = gtfs.route_shapes.get(route_id, [])
            if not shapes:
                return [], {}
            target_shape = shapes[0]
            stops = gtfs.shape_stops.get(target_shape, [])
            target_stop = stops[len(stops) // 2] if stops else None

        pts = gtfs.shapes.get(target_shape, [])
        if len(pts) < 2 or target_stop is None:
            return [], {}

        total_len = pts[-1].cum_dist_m
        stop_dist = target_stop.dist_along_shape_m
        # Advance smoothly at ~16 km/h (~4.44 m/s -> ~66m per 15s tick), wrapping cleanly
        tick_mod = replay_tick % 48
        advance_m = tick_mod * 68.0

        # Bus 1: approaches user's stop from ~3.3 km upstream -> crosses Wait -> Get Ready -> Leave NOW!
        b1_start = max(80.0, stop_dist - 3300.0)
        b1_dist = min(total_len - 20.0, b1_start + advance_m)
        if stop_dist < 900.0:
            # Near route start: place bus upstream of stop proportionally
            b1_dist = max(20.0, stop_dist * (0.15 + 0.017 * tick_mod))

        # Bus 2: trailing ~3.6 km behind Bus 1 (realistic KL 15–18 min peak headway)
        b2_dist = max(40.0, b1_dist - 3600.0)

        lat1, lon1, brg1 = _interpolate_along_shape(pts, b1_dist)
        lat2, lon2, brg2 = _interpolate_along_shape(pts, b2_dist)

        # Simulate brief KL traffic light slowdown on ticks 10..13 for Bus 1
        b1_speed = 3.5 if 10 <= tick_mod <= 13 else 17.4
        b2_speed = 19.2

        v1 = LiveVehicle(
            vehicle_id=f"REPLAY-{route_id}-1",
            license_plate="WVB7891",
            trip_id=f"replay_{route_id}_{target_shape}_1",
            route_id=route_id,
            lat=lat1,
            lon=lon1,
            bearing=brg1,
            speed_raw=b1_speed,
            timestamp=ts - 14,
            is_replay=True,
        )
        v2 = LiveVehicle(
            vehicle_id=f"REPLAY-{route_id}-2",
            license_plate="VJH4312",
            trip_id=f"replay_{route_id}_{target_shape}_2",
            route_id=route_id,
            lat=lat2,
            lon=lon2,
            bearing=brg2,
            speed_raw=b2_speed,
            timestamp=ts - 22,
            is_replay=True,
        )

        vehicles = [v1]
        if b2_dist < b1_dist - 250.0:
            vehicles.append(v2)

        rolling_speeds = {
            v1.vehicle_id: b1_speed,
            v2.vehicle_id: b2_speed,
        }
        return vehicles, rolling_speeds
