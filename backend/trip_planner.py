"""Loop-aware trip planner: optimal boarding stop, departure-time matching, and geocoding.

Combines GTFS Static loop geometry, OSRM foot routing, Open-Meteo rain adjustment,
Live GPS / Recorded Replay vehicles, and the real Rapid KL timetable (stop_times.txt)
into a single door-to-door plan: "Leave at HH:MM -> Walk Xm -> Board STOP -> Ride Xm -> Arrive HH:MM".
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from .config import (
    DWELL_TIME_PER_STOP_SEC,
    MYT,
    OFFPEAK_BASE_SPEED_KMH,
    PEAK_BASE_SPEED_KMH,
    SAFETY_BUFFER_SEC,
    STALE_GPS_THRESHOLD_SEC,
)
from .eta_engine import compute_effective_speed, is_kl_peak_hour
from .gtfs_realtime import GTFSRealtimeClient, is_ended_trip_ghost
from .gtfs_static import GTFSStaticStore, OrderedStop
from .walking import WalkingService, haversine_m
from .weather import WeatherService

logger = logging.getLogger(__name__)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# KL/PJ bounding box per spec: viewbox=101.50,3.28,101.80,2.95&bounded=1
NOMINATIM_VIEWBOX = "101.50,3.28,101.80,2.95"
PHOTON_URL = "https://photon.komoot.io/api/"
PHOTON_BIAS_LAT = 3.1209
PHOTON_BIAS_LON = 101.6538
PHOTON_BBOX = "101.50,2.95,101.80,3.28"
GEOCODE_CACHE_TTL_SEC = 600  # 10 minutes
MAX_BOARDING_CANDIDATES = 5


class NominatimGeocoder:
    """Proximity-biased KL/PJ geocoder (Photon primary + Nominatim fallback) with TTL cache."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _search_photon(self, q: str, limit: int) -> list[dict[str, Any]]:
        try:
            resp = httpx.get(
                PHOTON_URL,
                params={
                    "q": q,
                    "lat": PHOTON_BIAS_LAT,
                    "lon": PHOTON_BIAS_LON,
                    "limit": limit,
                    "bbox": PHOTON_BBOX,
                },
                headers={"User-Agent": "JomBas-Commute/1.0"},
                timeout=5.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                return []
            results: list[dict[str, Any]] = []
            for feat in (payload.get("features") or [])[:limit]:
                try:
                    coords = feat["geometry"]["coordinates"]
                    lon, lat = float(coords[0]), float(coords[1])
                    props = feat.get("properties") or {}
                    parts = []
                    for key in ("name", "street", "district", "city"):
                        val = (props.get(key) or "").strip()
                        if val and val not in parts:
                            parts.append(val)
                    label = ", ".join(parts) if parts else q
                    results.append({"name": label, "lat": lat, "lon": lon})
                except (KeyError, IndexError, ValueError, TypeError):
                    continue
            return results
        except Exception as exc:
            logger.warning("Photon search failed for %r: %s", q, exc)
            return []

    def _search_nominatim(self, q: str, limit: int) -> list[dict[str, Any]]:
        try:
            resp = httpx.get(
                NOMINATIM_URL,
                params={
                    "q": q,
                    "format": "jsonv2",
                    "limit": limit,
                    "viewbox": NOMINATIM_VIEWBOX,
                    "bounded": "1",
                },
                headers={"User-Agent": "JomBas-Commute/1.0"},
                timeout=6.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, list):
                return []
            results: list[dict[str, Any]] = []
            for item in payload[:limit]:
                try:
                    results.append(
                        {
                            "name": item.get("display_name", q),
                            "lat": float(item["lat"]),
                            "lon": float(item["lon"]),
                        }
                    )
                except (KeyError, ValueError, TypeError):
                    continue
            return results
        except Exception as exc:
            logger.warning("Nominatim search failed for %r: %s", q, exc)
            return []

    def search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return []
        now = time.time()
        cached = self._cache.get(q.lower())
        if cached and (now - cached[0]) < GEOCODE_CACHE_TTL_SEC:
            return cached[1]

        results = self._search_photon(q, limit)
        if len(results) < limit:
            seen = {(round(r["lat"], 4), round(r["lon"], 4)) for r in results}
            for item in self._search_nominatim(q, limit):
                key = (round(item["lat"], 4), round(item["lon"], 4))
                if key not in seen:
                    seen.add(key)
                    results.append(item)
                if len(results) >= limit:
                    break

        if results:
            self._cache[q.lower()] = (now, results)
        return results


class TripPlanner:
    """Loop-aware door-to-door trip planner for a single route (e.g. T815)."""

    def __init__(
        self,
        gtfs: GTFSStaticStore,
        rt: GTFSRealtimeClient,
        walking: WalkingService,
        weather: WeatherService,
    ) -> None:
        self.gtfs = gtfs
        self.rt = rt
        self.walking = walking
        self.weather = weather

    # ------------------------------------------------------------------
    # Geocoding
    # ------------------------------------------------------------------
    geocoder = NominatimGeocoder()

    def geocode(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        return self.geocoder.search(query, limit=limit)

    # ------------------------------------------------------------------
    # Optimal boarding / alighting detection
    # ------------------------------------------------------------------
    def find_best_plan(
        self,
        route_id: str,
        user_lat: float,
        user_lon: float,
        dest_stop_id: str | None = None,
        dest_lat: float | None = None,
        dest_lon: float | None = None,
        boarding_stop_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Pick the (boarding occurrence, alighting occurrence) pair minimizing total trip time.

        Loop-aware: repeated stops on the route (e.g. PERPUSTAKAAN UM at seq #9 & #18)
        are tracked by (stop_sequence, stop_id) and the shorter loop direction wins.
        When `boarding_stop_id` is provided (user clicked a stop on the map), restrict
        boarding to that exact stop — still evaluating all its loop occurrences.
        """
        shapes = self.gtfs.route_shapes.get(route_id, [])
        if not shapes:
            return None
        # Use the dominant shape (most stops) for planning
        shape_id = max(
            shapes,
            key=lambda s: len(self.gtfs.shape_stops.get(s, [])),
        )
        stops_on_shape: list[OrderedStop] = self.gtfs.shape_stops.get(shape_id, [])
        if not stops_on_shape:
            return None

        # 1. Prefilter nearest unique boarding stops by Haversine, then OSRM each
        unique_stops: dict[str, OrderedStop] = {}
        for s in stops_on_shape:
            unique_stops.setdefault(s.stop_id, s)
        if boarding_stop_id:
            # Manual stop lock: only the clicked stop (kept if it's on the shape)
            if boarding_stop_id not in unique_stops:
                return None
            nearest = [unique_stops[boarding_stop_id]]
        else:
            nearest = sorted(
                unique_stops.values(),
                key=lambda s: haversine_m(user_lat, user_lon, s.lat, s.lon),
            )[:MAX_BOARDING_CANDIDATES]

        walk_to_board: dict[str, dict[str, Any]] = {}
        for s in nearest:
            walk_to_board[s.stop_id] = self.walking.estimate_walk(
                user_lat, user_lon, s.lat, s.lon
            )

        # 2. Resolve alighting target: explicit stop, or nearest stop to a custom place
        walk_from_alight: dict[str, dict[str, Any]] = {}
        alight_target: dict[str, Any] | None = None
        if dest_stop_id:
            alight_target = {"stop_id": dest_stop_id, "lat": None, "lon": None, "name": None}
            info = self.gtfs.stops.get(dest_stop_id)
            if info:
                alight_target = {
                    "stop_id": dest_stop_id,
                    "lat": info["lat"],
                    "lon": info["lon"],
                    "name": info["stop_name"],
                }
        elif dest_lat is not None and dest_lon is not None:
            best_s: OrderedStop | None = None
            best_d = float("inf")
            for s in unique_stops.values():
                d = haversine_m(dest_lat, dest_lon, s.lat, s.lon)
                if d < best_d:
                    best_d = d
                    best_s = s
            if best_s is not None:
                alight_target = {
                    "stop_id": best_s.stop_id,
                    "lat": dest_lat,
                    "lon": dest_lon,
                    "name": None,
                }
                # walk from the alighting stop (nearest to destination) to the
                # custom destination pin — computed for the alight stop only,
                # never for boarding stops
                if haversine_m(dest_lat, dest_lon, best_s.lat, best_s.lon) < 15000:
                    walk_from_alight[best_s.stop_id] = self.walking.estimate_walk(
                        best_s.lat, best_s.lon, dest_lat, dest_lon
                    )

        # 3. Evaluate all (boarding occurrence, alighting occurrence) pairs
        best: dict[str, Any] | None = None
        for board in stops_on_shape:
            walk_b = walk_to_board.get(board.stop_id)
            if walk_b is None:
                continue  # not among the nearest candidates
            walk_b_sec = float(walk_b["base_walk_sec"])
            walk_b_m = float(walk_b["distance_m"])

            if alight_target is None:
                # No destination yet: nearest stop by OSRM walking time
                total = walk_b_sec
                candidate = {
                    "boarding_stop": _stop_dict(board, shape_id),
                    "alighting_stop": None,
                    "walk_to_board": walk_b,
                    "walk_from_alight": None,
                    "bus_ride_sec": None,
                    "total_trip_sec": round(total),
                    "reason": (
                        f"Nearest stop: {board.stop_name} "
                        f"({max(1, round(walk_b_sec / 60.0))} min walk)"
                    ),
                }
                if best is None or total < best["total_trip_sec"]:
                    best = candidate
                continue

            alight_occurrences = [
                s
                for s in stops_on_shape
                if s.stop_id == alight_target["stop_id"] and s.stop_sequence > board.stop_sequence
            ]
            if not alight_occurrences and board.stop_id == alight_target["stop_id"]:
                continue  # boarding == alighting with no forward occurrence

            for alight in alight_occurrences or [
                s
                for s in stops_on_shape
                if s.stop_id == alight_target["stop_id"]
            ]:
                if alight.stop_sequence <= board.stop_sequence:
                    continue
                ride_sec = self._ride_sec(shape_id, board, alight)
                walk_a_sec = 0.0
                walk_a = None
                if alight_target["lat"] is not None and alight_target["lon"] is not None:
                    walk_a = walk_from_alight.get(alight.stop_id)
                    if walk_a is not None:
                        walk_a_sec = float(walk_a["base_walk_sec"])
                total = walk_b_sec + ride_sec + walk_a_sec
                if best is None or total < best["total_trip_sec"]:
                    ride_min = max(1, round(ride_sec / 60.0))
                    reason = (
                        f"Best stop: {board.stop_name} "
                        f"({max(1, round(walk_b_sec / 60.0))} min walk) — "
                        f"shortest loop ride to {alight.stop_name}"
                    )
                    best = {
                        "boarding_stop": _stop_dict(board, shape_id),
                        "alighting_stop": _stop_dict(alight, shape_id),
                        "walk_to_board": walk_b,
                        "walk_from_alight": walk_a,
                        "bus_ride_sec": round(ride_sec),
                        "total_trip_sec": round(total),
                        "reason": reason,
                        "bus_ride_min": ride_min,
                    }

        if best is None and alight_target is not None and len(stops_on_shape) >= 2:
            # Loop wrap-around fallback (e.g. FCSIT seq 24 -> Jaya One via UIA PJ seq 5)
            is_loop = (
                haversine_m(
                    stops_on_shape[0].lat,
                    stops_on_shape[0].lon,
                    stops_on_shape[-1].lat,
                    stops_on_shape[-1].lon,
                )
                <= 600.0
            )
            if is_loop:
                shape_total_m = max(stops_on_shape[-1].dist_along_shape_m, 1.0)
                v_base = (
                    PEAK_BASE_SPEED_KMH
                    if is_kl_peak_hour(int(time.time()))
                    else OFFPEAK_BASE_SPEED_KMH
                )
                for board in stops_on_shape:
                    walk_b = walk_to_board.get(board.stop_id)
                    if walk_b is None:
                        continue
                    walk_b_sec = float(walk_b["base_walk_sec"])
                    for alight in stops_on_shape:
                        if alight.stop_id != alight_target["stop_id"] or alight.stop_id == board.stop_id:
                            continue
                        wrap_d = max(0.0, shape_total_m - board.dist_along_shape_m) + max(
                            0.0, alight.dist_along_shape_m
                        )
                        n_stops = sum(
                            1
                            for s in stops_on_shape
                            if s.dist_along_shape_m > board.dist_along_shape_m
                            or s.dist_along_shape_m < alight.dist_along_shape_m
                        )
                        ride_sec = wrap_d / (v_base / 3.6) + n_stops * DWELL_TIME_PER_STOP_SEC
                        walk_a_sec = 0.0
                        walk_a = None
                        if alight_target["lat"] is not None and alight_target["lon"] is not None:
                            walk_a = walk_from_alight.get(alight.stop_id)
                            if walk_a is not None:
                                walk_a_sec = float(walk_a["base_walk_sec"])
                        total = walk_b_sec + ride_sec + walk_a_sec
                        if best is None or total < best["total_trip_sec"]:
                            ride_min = max(1, round(ride_sec / 60.0))
                            reason = (
                                f"Best stop: {board.stop_name} "
                                f"({max(1, round(walk_b_sec / 60.0))} min walk) — "
                                f"loop wrap to {alight.stop_name}"
                            )
                            best = {
                                "boarding_stop": _stop_dict(board, shape_id),
                                "alighting_stop": _stop_dict(alight, shape_id),
                                "walk_to_board": walk_b,
                                "walk_from_alight": walk_a,
                                "bus_ride_sec": round(ride_sec),
                                "total_trip_sec": round(total),
                                "reason": reason,
                                "bus_ride_min": ride_min,
                                "is_loop_wrap": True,
                            }

        if best is not None:
            best["shape_id"] = shape_id
            best["destination"] = alight_target
        return best

    def _ride_sec(
        self, shape_id: str, board: OrderedStop, alight: OrderedStop
    ) -> float:
        """Bus ride time between two stop occurrences: GTFS stop_times first, geometric fallback."""
        scheduled = self.gtfs.get_representative_ride_sec(
            board.stop_id and self._route_for_shape(shape_id) or "",
            board.stop_sequence,
            board.stop_id,
            alight.stop_sequence,
            alight.stop_id,
        )
        if scheduled is not None:
            return scheduled
        # Geometric fallback: distance / effective speed + dwell per intermediate stop
        d = max(0.0, alight.dist_along_shape_m - board.dist_along_shape_m)
        n_stops = sum(
            1
            for s in self.gtfs.shape_stops.get(shape_id, [])
            if board.dist_along_shape_m < s.dist_along_shape_m < alight.dist_along_shape_m
        )
        v_base = PEAK_BASE_SPEED_KMH if is_kl_peak_hour(int(time.time())) else OFFPEAK_BASE_SPEED_KMH
        return d / (v_base / 3.6) + n_stops * DWELL_TIME_PER_STOP_SEC

    def _route_for_shape(self, shape_id: str) -> str:
        for rid, shids in self.gtfs.route_shapes.items():
            if shape_id in shids:
                return rid
        return ""

    # ------------------------------------------------------------------
    # Departure-time matching (Live GPS / Replay / Scheduled timetable)
    # ------------------------------------------------------------------
    def match_departure(
        self,
        route_id: str,
        shape_id: str,
        boarding: dict[str, Any],
        walk_sec: float,
        depart_ts: int,
        depart_is_now: bool,
        demo_mode: bool = False,
        replay_tick: int = 0,
        simulate_rain: bool = False,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Find the bus to catch at the boarding stop given a departure time.

        Badges honestly as Live GPS / Recorded Replay / Scheduled (never mixes them up).
        """
        ts = now_ts or int(time.time())
        board = boarding  # contains stop_sequence, stop_id, dist_along_shape_m
        ready_at_stop_ts = int(depart_ts + walk_sec + SAFETY_BUFFER_SEC)

        weather_info = self.weather.get_weather(
            board["lat"], board["lon"], simulate_rain=simulate_rain
        )
        rain_bus_factor = weather_info["rain_bus_factor"]

        v_base_kmh = PEAK_BASE_SPEED_KMH if is_kl_peak_hour(ts) else OFFPEAK_BASE_SPEED_KMH

        # --- Live / Replay vehicle matching ---
        if demo_mode:
            vehicles, replay_speeds = self.rt.build_replay_vehicles(
                self.gtfs,
                route_id,
                board["stop_id"],
                replay_tick=replay_tick,
                boarding_stop_sequence=board.get("stop_sequence"),
                now_ts=ts,
            )
            source_label = "Recorded Replay"
        else:
            vehicles = [
                v
                for v in self.rt.latest_vehicles
                if v.route_id == route_id
                and not is_ended_trip_ghost(
                    self.gtfs, v, self.rt.get_rolling_speed_kmh(v.vehicle_id), ts
                )
            ]
            replay_speeds = {}
            source_label = "Live GPS"

        candidates: list[dict[str, Any]] = []
        for v in vehicles:
            shape_id_v = self.gtfs.resolve_shape_for_vehicle(
                v.trip_id, v.route_id, v.lat, v.lon
            )
            if shape_id_v != shape_id:
                continue
            d_bus, cross_track = self.gtfs.project_point_onto_shape(
                shape_id, v.lat, v.lon
            )
            if cross_track > 400.0:
                continue
            if d_bus > board["dist_along_shape_m"] + 40.0:
                continue  # already passed this boarding occurrence
            d_remaining = max(0.0, board["dist_along_shape_m"] - d_bus)
            ping_age = max(0, ts - v.timestamp)
            is_stale = ping_age > STALE_GPS_THRESHOLD_SEC

            if v.is_replay and v.vehicle_id in replay_speeds:
                v_rolling = replay_speeds[v.vehicle_id]
            else:
                v_rolling = self.rt.get_rolling_speed_kmh(v.vehicle_id)
            v_eff, _delay = compute_effective_speed(v_rolling, v_base_kmh)
            n_stops = sum(
                1
                for s in self.gtfs.shape_stops.get(shape_id, [])
                if (d_bus + 30.0) < s.dist_along_shape_m < (board["dist_along_shape_m"] - 20.0)
            )
            eta_sec = max(
                15.0,
                (d_remaining / (v_eff / 3.6)) * rain_bus_factor
                + n_stops * DWELL_TIME_PER_STOP_SEC
                - ping_age,
            )
            candidates.append(
                {
                    "vehicle_id": v.vehicle_id,
                    "license_plate": v.license_plate,
                    "eta_sec": round(eta_sec),
                    "eta_ts": int(ts + eta_sec),
                    "is_stale": is_stale,
                }
            )
        candidates.sort(key=lambda c: c["eta_ts"])

        # Live-eligible: "now" OR any explicit time within 45 minutes of now
        # (the UI time picker defaults to the current HH:MM, which must still
        # match live/replay buses instead of falling to the timetable).
        live_eligible = depart_is_now or abs(depart_ts - ts) <= 45 * 60
        use_live = live_eligible and any(
            c["eta_ts"] >= depart_ts + 0.6 * walk_sec and not c["is_stale"]
            for c in candidates
        )

        if use_live:
            fresh = [c for c in candidates if not c["is_stale"]]
            chosen = next(
                (c for c in fresh if c["eta_ts"] >= ready_at_stop_ts),
                None,
            )
            too_close = None
            if chosen is None and fresh:
                # A bus arrives slightly before the user can reach the stop
                too_close = fresh[0]
                chosen = fresh[1] if len(fresh) > 1 else None
            if chosen is not None:
                return self._build_match_result(
                    source_label, chosen, too_close, walk_sec, depart_ts, ts
                )

        # --- Scheduled timetable fallback (honest: never disguised as live GPS) ---
        # Anchor to the departure day's MYT midnight + resolve that day's service_ids
        # (a next-day depart_time must look up tomorrow's calendar, not today's).
        dt = datetime.fromtimestamp(depart_ts, tz=MYT)
        depart_midnight = int(
            dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        )
        service_ids = self.gtfs.get_active_service_ids(depart_ts)
        earliest_sec = (
            dt.hour * 3600 + dt.minute * 60 + dt.second
            + int(walk_sec + SAFETY_BUFFER_SEC)
        )
        deps = self.gtfs.get_scheduled_departures_by_seq(
            route_id,
            int(board["stop_sequence"]),
            board["stop_id"],
            service_ids,
            earliest_sec,
        )
        if not deps:
            # try the following day's first departures (post-midnight / end of service)
            next_day_ts = depart_ts + 86400
            service_ids_next = self.gtfs.get_active_service_ids(next_day_ts)
            deps_tomorrow = self.gtfs.get_scheduled_departures_by_seq(
                route_id,
                int(board["stop_sequence"]),
                board["stop_id"],
                service_ids_next,
                0,
                max_results=3,
            )
            if deps_tomorrow and not use_live:
                dep_sec = deps_tomorrow[0]
                dep_ts = depart_midnight + 86400 + dep_sec
                return self._build_scheduled_result(
                    dep_ts, walk_sec, depart_ts, ts, source_label="Scheduled · Rapid KL Timetable"
                )
            if candidates and not demo_mode:
                return self._no_bus_result(source_label, live_vehicles=len(vehicles))
            return self._no_bus_result(source_label, live_vehicles=len(vehicles))

        dep_sec = deps[0]
        dep_ts = depart_midnight + dep_sec
        return self._build_scheduled_result(
            dep_ts, walk_sec, depart_ts, ts, source_label="Scheduled · Rapid KL Timetable"
        )

    def _build_match_result(
        self,
        source_label: str,
        chosen: dict[str, Any],
        too_close: dict[str, Any] | None,
        walk_sec: float,
        depart_ts: int,
        ts: int,
    ) -> dict[str, Any]:
        bus_arrival_ts = chosen["eta_ts"]
        raw_leave = int(bus_arrival_ts - walk_sec - SAFETY_BUFFER_SEC)
        optimal_leave_ts = max(ts, raw_leave) if depart_ts >= ts - 60 else raw_leave
        stop_wait_sec = bus_arrival_ts - int(depart_ts + walk_sec)
        result = {
            "match_type": source_label,
            "vehicle_id": chosen["vehicle_id"],
            "license_plate": chosen["license_plate"],
            "bus_arrival_ts": bus_arrival_ts,
            "bus_arrival_myt": _fmt_hm(bus_arrival_ts),
            "eta_sec": chosen["eta_sec"],
            "stop_wait_sec": round(stop_wait_sec),
            "stop_wait_min": max(0, round(stop_wait_sec / 60.0)),
            "optimal_leave_ts": optimal_leave_ts,
            "optimal_leave_myt": _fmt_hm(optimal_leave_ts),
            "depart_ts": depart_ts,
            "generated_ts": ts,
            "nudge": None,
        }
        if stop_wait_sec > 360:
            result["nudge"] = (
                f"Leave at {_fmt_hm(optimal_leave_ts)} instead of {_fmt_hm(depart_ts)} "
                f"to cut stop wait from {round(stop_wait_sec / 60.0)} min to ~2 min"
            )
        if too_close is not None:
            result["missed_close_bus"] = {
                "license_plate": too_close["license_plate"],
                "arrival_myt": _fmt_hm(too_close["eta_ts"]),
            }
        return result

    def _build_scheduled_result(
        self,
        dep_ts: int,
        walk_sec: float,
        depart_ts: int,
        ts: int,
        source_label: str,
    ) -> dict[str, Any]:
        raw_leave = int(dep_ts - walk_sec - SAFETY_BUFFER_SEC)
        optimal_leave_ts = max(ts, raw_leave) if depart_ts >= ts - 60 else raw_leave
        stop_wait_sec = dep_ts - int(depart_ts + walk_sec)
        result = {
            "match_type": source_label,
            "vehicle_id": None,
            "license_plate": None,
            "bus_arrival_ts": dep_ts,
            "bus_arrival_myt": _fmt_hm(dep_ts),
            "eta_sec": round(dep_ts - ts),
            "stop_wait_sec": round(stop_wait_sec),
            "stop_wait_min": max(0, round(stop_wait_sec / 60.0)),
            "optimal_leave_ts": optimal_leave_ts,
            "optimal_leave_myt": _fmt_hm(optimal_leave_ts),
            "depart_ts": depart_ts,
            "generated_ts": ts,
            "nudge": None,
        }
        if stop_wait_sec > 360:
            result["nudge"] = (
                f"Leave at {_fmt_hm(optimal_leave_ts)} instead of {_fmt_hm(depart_ts)} "
                f"to cut stop wait from {round(stop_wait_sec / 60.0)} min to ~2 min"
            )
        return result

    def _no_bus_result(
        self, source_label: str, live_vehicles: int = 0
    ) -> dict[str, Any]:
        return {
            "match_type": source_label,
            "vehicle_id": None,
            "license_plate": None,
            "bus_arrival_ts": None,
            "bus_arrival_myt": None,
            "eta_sec": None,
            "stop_wait_sec": None,
            "stop_wait_min": None,
            "optimal_leave_ts": None,
            "optimal_leave_myt": None,
            "depart_ts": None,
            "generated_ts": int(time.time()),
            "nudge": None,
            "live_vehicles_on_route": live_vehicles,
        }

    # ------------------------------------------------------------------
    # Full door-to-door plan
    # ------------------------------------------------------------------
    def plan(
        self,
        route_id: str,
        user_lat: float,
        user_lon: float,
        dest_stop_id: str | None = None,
        dest_lat: float | None = None,
        dest_lon: float | None = None,
        dest_name: str | None = None,
        depart_time: str = "now",
        demo_mode: bool = False,
        replay_tick: int = 0,
        simulate_rain: bool = False,
        boarding_stop_id: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())

        best = self.find_best_plan(
            route_id,
            user_lat,
            user_lon,
            dest_stop_id=dest_stop_id,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            boarding_stop_id=boarding_stop_id,
        )
        if best is None:
            raise ValueError(f"No plannable shapes for route {route_id!r}")

        # Departure timestamp
        depart_is_now = depart_time in ("", "now")
        if depart_is_now:
            depart_ts = ts
        else:
            dt_now = datetime.fromtimestamp(ts, tz=MYT)
            try:
                hh, mm = depart_time.split(":")[:2]
                if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
                    raise ValueError
                dep_dt = dt_now.replace(
                    hour=int(hh), minute=int(mm), second=0, microsecond=0
                )
            except ValueError:
                raise ValueError(f"Invalid depart_time {depart_time!r} (expected 'HH:MM')")
            # Wrap to tomorrow ONLY when clearly in the past (>=5 min), so a
            # time input pre-filled with the current HH:MM stays on TODAY.
            if dep_dt < dt_now - timedelta(minutes=5):
                dep_dt += timedelta(days=1)
            depart_ts = int(dep_dt.timestamp())

        # Rain-adjusted walk to board
        weather_info = self.weather.get_weather(
            best["boarding_stop"]["lat"], best["boarding_stop"]["lon"],
            simulate_rain=simulate_rain,
        )
        raw_walk_sec = float(best["walk_to_board"]["base_walk_sec"])
        walk_sec = max(
            raw_walk_sec * weather_info["rain_walk_factor"],
            raw_walk_sec + weather_info["min_extra_walk_sec"],
        )

        match = self.match_departure(
            route_id=route_id,
            shape_id=best["shape_id"],
            boarding=best["boarding_stop"],
            walk_sec=walk_sec,
            depart_ts=depart_ts,
            depart_is_now=depart_is_now,
            demo_mode=demo_mode,
            replay_tick=replay_tick,
            simulate_rain=simulate_rain,
            now_ts=ts,
        )

        # Itinerary timing
        walk_min = max(1, round(walk_sec / 60.0))
        arrive_ts = None
        # initialize before the match guard: line below references it even when
        # no bus matched (bus_arrival_ts is None) — prevents UnboundLocalError
        ride_sec = best.get("bus_ride_sec")
        itinerary: list[dict[str, Any]] = [
            {
                "step": "walk",
                "label": f"Walk {walk_min} min to {best['boarding_stop']['stop_name']}",
                "duration_min": walk_min,
                "geometry": best["walk_to_board"]["walk_geometry"],
            }
        ]
        if match["bus_arrival_ts"] is not None:
            # Rain multipliers: bus ride slows, and the final walk from the
            # alighting stop gets the same rain buffer as the boarding walk.
            rain_bus = weather_info["rain_bus_factor"]
            rain_walk = weather_info["rain_walk_factor"]
            if ride_sec is not None:
                ride_sec = ride_sec * rain_bus
            route_info = self.gtfs.routes.get(route_id, {})
            route_label = route_info.get("route_short_name") or route_id
            if best.get("alighting_stop"):
                ride_min = max(1, round((ride_sec or 900) / 60.0))
                n_stops = self._stops_between(best["shape_id"], best["boarding_stop"], best["alighting_stop"])
                itinerary.append(
                    {
                        "step": "ride",
                        "label": (
                            f"Ride {route_label} {ride_min} min ({n_stops} stops) to "
                            f"{best['alighting_stop']['stop_name']}"
                        ),
                        "duration_min": ride_min,
                    }
                )
                alight_ts = int(match["bus_arrival_ts"] + (ride_sec or 900))
                if best.get("walk_from_alight"):
                    raw_a_sec = float(best["walk_from_alight"]["base_walk_sec"])
                    walk_a_sec = max(
                        raw_a_sec * rain_walk,
                        raw_a_sec + weather_info["min_extra_walk_sec"],
                    )
                    walk_a_min = max(1, round(walk_a_sec / 60.0))
                    itinerary.append(
                        {
                            "step": "walk_final",
                            "label": f"Walk {walk_a_min} min to destination",
                            "duration_min": walk_a_min,
                            "geometry": best["walk_from_alight"]["walk_geometry"],
                        }
                    )
                    arrive_ts = int(alight_ts + walk_a_sec)
                else:
                    arrive_ts = alight_ts
        if arrive_ts is not None:
            itinerary.append(
                {"step": "arrive", "label": f"Arrive ~{_fmt_hm(arrive_ts)}", "duration_min": None}
            )

        headline_stop = best["boarding_stop"]["stop_name"]
        if match["optimal_leave_myt"]:
            headline = f"Leave at {match['optimal_leave_myt']} → Board at {headline_stop}"
        elif depart_is_now:
            headline = f"Leave now → Board at {headline_stop}"
        else:
            headline = f"Board at {headline_stop} (from {depart_time} MYT)"

        return {
            "generated_at": ts,
            "generated_at_myt": datetime.fromtimestamp(ts, tz=MYT).strftime("%H:%M:%S MYT"),
            "route_id": route_id,
            "route": self.gtfs.routes.get(route_id),
            "user_location": {"lat": user_lat, "lon": user_lon},
            "shape_id": best["shape_id"],
            "reason": best["reason"],
            "headline": headline,
            "boarding_stop": best["boarding_stop"],
            "alighting_stop": best.get("alighting_stop"),
            "destination": best.get("destination"),
            "walk_to_board": {
                **best["walk_to_board"],
                "adjusted_walk_sec": round(walk_sec),
                "adjusted_walk_min": walk_min,
                "safety_buffer_sec": SAFETY_BUFFER_SEC,
            },
            "walk_from_alight": best.get("walk_from_alight"),
            "bus_ride_sec": round(ride_sec, 1) if ride_sec is not None else best.get("bus_ride_sec"),
            "bus_ride_min": best.get("bus_ride_min"),
            "depart_time": depart_time,
            "depart_ts": depart_ts,
            "match": match,
            "itinerary": itinerary,
            "arrival_ts": arrive_ts,
            "arrival_myt": _fmt_hm(arrive_ts) if arrive_ts is not None else None,
            "total_trip_sec": best.get("total_trip_sec"),
            "weather": weather_info,
            "last_bus": self._last_bus_info(best, route_id, walk_sec, depart_ts, ts),
            "return_last_bus": self._return_last_bus_info(
                best, route_id, user_lat, user_lon, dest_stop_id, dest_lat, dest_lon, ts
            ),
        }

    def _last_bus_info(
        self,
        best: dict[str, Any],
        route_id: str,
        walk_sec: float,
        depart_ts: int,
        ts: int,
    ) -> dict[str, Any] | None:
        """Outbound last-bus: final scheduled departure at the boarding stop tonight."""
        board = best["boarding_stop"]
        alight_id = (
            None
            if best.get("is_loop_wrap")
            else (best.get("alighting_stop", {}).get("stop_id") if best.get("alighting_stop") else None)
        )
        lb = self.gtfs.get_last_bus_by_seq(
            route_id,
            int(board["stop_sequence"]),
            board["stop_id"],
            alighting_stop_id=alight_id,
            now_ts=ts,
        )
        if lb is None:
            return None
        dt = datetime.fromtimestamp(depart_ts, tz=MYT)
        depart_midnight = int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        last_bus_ts = depart_midnight + lb["last_bus_sec"]
        recommended_leave_by_ts = int(last_bus_ts - walk_sec - SAFETY_BUFFER_SEC)
        minutes_until = round((last_bus_ts - depart_ts) / 60.0, 1)
        missed = (depart_ts + walk_sec + SAFETY_BUFFER_SEC) > last_bus_ts
        is_live = any(
            v.trip_id == lb["last_trip_id"] for v in self.rt.latest_vehicles
        ) if self.rt is not None else False
        return {
            "last_bus_time_myt": lb["last_bus_time_myt"],
            "last_bus_sec": lb["last_bus_sec"],
            "last_trip_id": lb["last_trip_id"],
            "service_date_myt": lb["service_date_myt"],
            "last_bus_ts": last_bus_ts,
            "recommended_leave_by_ts": recommended_leave_by_ts,
            "leave_by_myt": _fmt_hm(recommended_leave_by_ts),
            "minutes_until_last_bus": minutes_until,
            "missed_last_bus": missed,
            "warn_outbound": missed or (0 <= minutes_until <= 45),
            "is_live_on_road": is_live,
            "source": lb["source"],
        }

    def _return_last_bus_info(
        self,
        best: dict[str, Any],
        route_id: str,
        user_lat: float,
        user_lon: float,
        dest_stop_id: str | None,
        dest_lat: float | None,
        dest_lon: float | None,
        ts: int,
    ) -> dict[str, Any] | None:
        """Return-home last-bus: only for evening/night trips (>= 19:00 or < 02:00 MYT)."""
        dt = datetime.fromtimestamp(ts, tz=MYT)
        if not (dt.hour >= 19 or dt.hour < 2):
            return None
        if not best.get("alighting_stop"):
            return None
        # Resolve destination coordinates for the return trip's origin
        if dest_lat is None or dest_lon is None:
            if dest_stop_id:
                info = self.gtfs.stops.get(dest_stop_id)
                if info:
                    dest_lat, dest_lon = info["lat"], info["lon"]
        if dest_lat is None or dest_lon is None:
            return None
        # Swap: origin = destination, destination = user's origin
        try:
            # For the return, the user's origin acts as a custom destination
            return_best = self.find_best_plan(
                route_id,
                dest_lat,
                dest_lon,
                dest_stop_id=None,
                dest_lat=user_lat,
                dest_lon=user_lon,
            )
        except Exception:
            return None
        if not return_best or not return_best.get("boarding_stop"):
            return None
        return_board = return_best["boarding_stop"]
        # Alighting for return trip: stop nearest the user's origin going back
        return_alight = return_best.get("alighting_stop")
        lb = self.gtfs.get_last_bus_by_seq(
            route_id,
            int(return_board["stop_sequence"]),
            return_board["stop_id"],
            alighting_stop_id=return_alight["stop_id"] if return_alight else None,
            now_ts=ts,
        )
        if lb is None:
            return None
        return_midnight = int(
            dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        )
        last_bus_ts = return_midnight + lb["last_bus_sec"]
        walk_sec = float(return_best["walk_to_board"]["base_walk_sec"])
        leave_by_ts = int(last_bus_ts - walk_sec - 300)
        return {
            "available": True,
            "boarding_stop_name": return_board["stop_name"],
            "last_bus_time_myt": lb["last_bus_time_myt"],
            "leave_by_myt": _fmt_hm(leave_by_ts),
            "source": lb["source"],
        }

    def _stops_between(
        self, shape_id: str, boarding: dict[str, Any], alighting: dict[str, Any]
    ) -> int:
        stops = self.gtfs.shape_stops.get(shape_id, [])
        if alighting["dist_along_shape_m"] < boarding["dist_along_shape_m"]:
            return sum(
                1
                for s in stops
                if s.dist_along_shape_m > boarding["dist_along_shape_m"]
                or s.dist_along_shape_m < alighting["dist_along_shape_m"]
            )
        return sum(
            1
            for s in stops
            if boarding["dist_along_shape_m"] < s.dist_along_shape_m < alighting["dist_along_shape_m"]
        )


def _stop_dict(s: OrderedStop, shape_id: str) -> dict[str, Any]:
    return {
        "stop_id": s.stop_id,
        "stop_name": s.stop_name,
        "stop_sequence": s.stop_sequence,
        "lat": s.lat,
        "lon": s.lon,
        "dist_along_shape_m": round(s.dist_along_shape_m, 1),
        "shape_id": shape_id,
    }


def _fmt_hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=MYT).strftime("%H:%M")
