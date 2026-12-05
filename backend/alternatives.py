"""Missed-Bus Rescue: compares Next T815 bus, UM Campus Shuttle, and Estimated GrabCar.

Honest badges everywhere (Sprint 3 compliance):
- Next T815: "Live GPS" / "Recorded Replay" / "Scheduled · Rapid KL Timetable"
- UM Shuttle: "UM Shuttle Schedule · Free" (no live feed exists for it)
- GrabCar: "Estimated" (transparent distance/time/surge formula — never a live quote)
"""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from .config import (
    DATA_DIR,
    DWELL_TIME_PER_STOP_SEC,
    MYT,
    OFFPEAK_BASE_SPEED_KMH,
    PEAK_BASE_SPEED_KMH,
    SAFETY_BUFFER_SEC,
    STALE_GPS_THRESHOLD_SEC,
)
from .eta_engine import compute_effective_speed, is_kl_peak_hour
from .gtfs_realtime import GTFSRealtimeClient, is_ended_trip_ghost
from .gtfs_static import GTFSStaticStore
from .trip_planner import TripPlanner, _fmt_hm
from .walking import WalkingService, haversine_m
from .weather import WeatherService

logger = logging.getLogger(__name__)

OSRM_DRIVING_URL = "https://router.project-osrm.org/route/v1/driving"
GRAB_OPEN_URL = "https://www.grab.com/my/transport/"
GRAB_DEEP_LINK = "grab://open"
DRIVE_CACHE_TTL_SEC = 1800  # 30 minutes
UM_SHUTTLE_MATCH_RADIUS_M = 600.0

# Transparent KL GrabCar fare formula constants (NO scraping — honest estimate only)
GRAB_BASE_RM = 2.50
GRAB_MIN_FARE_RM = 5.0
GRAB_PER_KM_RM = 0.75
GRAB_PER_MIN_RM = 0.25


def load_um_schedule() -> dict[str, Any]:
    path = DATA_DIR / "um_bus_schedule.json"
    if not path.exists():
        return {"routes": [], "global_rules": {}}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _hm_to_sec(hm: str) -> int:
    try:
        h, m = hm.split(":")[:2]
        return int(h) * 3600 + int(m) * 60
    except (ValueError, AttributeError):
        return -1


class AlternativesEngine:
    """Builds the 3-option Missed-Bus Rescue comparison for a route & trip."""

    def __init__(
        self,
        gtfs: GTFSStaticStore,
        rt: GTFSRealtimeClient,
        planner: TripPlanner,
        walking: WalkingService,
        weather: WeatherService,
    ) -> None:
        self.gtfs = gtfs
        self.rt = rt
        self.planner = planner
        self.walking = walking
        self.weather = weather
        self.um_schedule = load_um_schedule()
        # (user_key, dest_key) -> (timestamp, drive result)
        self._drive_cache: dict[tuple[float, float, float, float], tuple[float, dict[str, Any]]] = {}

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def evaluate(
        self,
        route_id: str = "30000016",
        user_lat: float = 0.0,
        user_lon: float = 0.0,
        dest_stop_id: str | None = None,
        dest_lat: float | None = None,
        dest_lon: float | None = None,
        dest_name: str | None = None,
        depart_time: str = "now",
        missed_trip_id: str | None = None,
        demo_mode: bool = False,
        replay_tick: int = 0,
        simulate_rain: bool = False,
        boarding_stop_id: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())

        # Resolve destination coordinates (explicit stop, or custom place)
        if dest_stop_id:
            info = self.gtfs.stops.get(dest_stop_id)
            if info:
                dest_lat = info["lat"]
                dest_lon = info["lon"]
                dest_name = dest_name or info["stop_name"]
        has_destination = dest_lat is not None and dest_lon is not None

        # Departure timestamp (mirror TripPlanner semantics)
        depart_is_now = depart_time in ("", "now")
        if depart_is_now:
            depart_ts = ts
        else:
            dt_now = datetime.fromtimestamp(ts, tz=MYT)
            try:
                hh, mm = depart_time.split(":")[:2]
                if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
                    raise ValueError
                dep_dt = dt_now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            except ValueError:
                raise ValueError(f"Invalid depart_time {depart_time!r} (expected 'HH:MM')")
            # Wrap to tomorrow ONLY when clearly in the past (>=5 min) so a
            # time input pre-filled with the current HH:MM stays on TODAY.
            if dep_dt < dt_now - timedelta(minutes=5):
                dep_dt += timedelta(days=1)
            depart_ts = int(dep_dt.timestamp())

        weather_info = self.weather.get_weather(
            user_lat, user_lon, simulate_rain=simulate_rain
        )

        next_bus = self._next_rapid_bus(
            route_id=route_id,
            user_lat=user_lat,
            user_lon=user_lon,
            dest_stop_id=dest_stop_id,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            depart_ts=depart_ts,
            depart_is_now=depart_is_now,
            missed_trip_id=missed_trip_id,
            demo_mode=demo_mode,
            replay_tick=replay_tick,
            boarding_stop_id=boarding_stop_id,
            weather_info=weather_info,
            now_ts=ts,
        )
        um_bus = self._um_shuttle(
            user_lat=user_lat,
            user_lon=user_lon,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            has_destination=has_destination,
            depart_ts=depart_ts,
            weather_info=weather_info,
            now_ts=ts,
        )
        grab = self._grab_estimate(
            user_lat=user_lat,
            user_lon=user_lon,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            has_destination=has_destination,
            depart_ts=depart_ts,
            weather_info=weather_info,
            now_ts=ts,
        )

        return {
            "generated_at": ts,
            "generated_at_myt": datetime.fromtimestamp(ts, tz=MYT).strftime("%H:%M:%S MYT"),
            "route_id": route_id,
            "depart_time": depart_time,
            "depart_ts": depart_ts,
            "missed_trip_id": missed_trip_id,
            "has_destination": has_destination,
            "weather": weather_info,
            "next_bus": next_bus,
            "um_bus": um_bus,
            "grab": grab,
        }

    # ------------------------------------------------------------------
    # Option A — Next Rapid KL T815 bus (after the missed one)
    # ------------------------------------------------------------------
    def _next_rapid_bus(
        self,
        route_id: str,
        user_lat: float,
        user_lon: float,
        dest_stop_id: str | None,
        dest_lat: float | None,
        dest_lon: float | None,
        depart_ts: int,
        depart_is_now: bool,
        missed_trip_id: str | None,
        demo_mode: bool,
        replay_tick: int,
        boarding_stop_id: str | None,
        weather_info: dict[str, Any],
        now_ts: int,
    ) -> dict[str, Any]:
        try:
            best = self.planner.find_best_plan(
                route_id,
                user_lat,
                user_lon,
                dest_stop_id=dest_stop_id,
                dest_lat=dest_lat,
                dest_lon=dest_lon,
                boarding_stop_id=boarding_stop_id,
            )
        except Exception as exc:
            logger.warning("alternatives: find_best_plan failed: %s", exc)
            return {"available": False, "reason": "Could not resolve boarding stop"}
        if best is None:
            return {"available": False, "reason": "No plannable route geometry"}

        board = best["boarding_stop"]
        raw_walk_sec = float(best["walk_to_board"]["base_walk_sec"])
        walk_sec = max(
            raw_walk_sec * weather_info["rain_walk_factor"],
            raw_walk_sec + weather_info["min_extra_walk_sec"],
        )
        ready_at_stop_ts = int(depart_ts + walk_sec + SAFETY_BUFFER_SEC)

        # --- Live / Replay candidate buses (skip missed + stale) ---
        if demo_mode:
            vehicles, replay_speeds = self.rt.build_replay_vehicles(
                self.gtfs,
                route_id,
                board["stop_id"],
                replay_tick=replay_tick,
                boarding_stop_sequence=board.get("stop_sequence"),
                now_ts=now_ts,
            )
            source_label = "Recorded Replay"
        else:
            vehicles = [
                v
                for v in self.rt.latest_vehicles
                if v.route_id == route_id
                and not is_ended_trip_ghost(
                    self.gtfs, v, self.rt.get_rolling_speed_kmh(v.vehicle_id), now_ts
                )
            ]
            replay_speeds = {}
            source_label = "Live GPS"

        candidates: list[dict[str, Any]] = []
        for v in vehicles:
            if missed_trip_id and v.trip_id == missed_trip_id:
                continue  # skip the bus the user just missed
            if missed_trip_id and v.vehicle_id == missed_trip_id:
                continue
            shape_id_v = self.gtfs.resolve_shape_for_vehicle(v.trip_id, v.route_id, v.lat, v.lon)
            if shape_id_v != best.get("shape_id"):
                continue
            d_bus, cross_track = self.gtfs.project_point_onto_shape(
                best["shape_id"], v.lat, v.lon
            )
            if cross_track > 400.0:
                continue
            if d_bus > board["dist_along_shape_m"] + 40.0:
                continue
            ping_age = max(0, now_ts - v.timestamp)
            if ping_age > STALE_GPS_THRESHOLD_SEC:
                continue  # never recommend a stale bus
            d_remaining = max(0.0, board["dist_along_shape_m"] - d_bus)
            v_rolling = (
                replay_speeds.get(v.vehicle_id)
                or self.rt.get_rolling_speed_kmh(v.vehicle_id)
            )
            v_base = PEAK_BASE_SPEED_KMH if is_kl_peak_hour(now_ts) else OFFPEAK_BASE_SPEED_KMH
            v_eff, _delay = compute_effective_speed(v_rolling, v_base)
            n_stops = sum(
                1
                for s in self.gtfs.shape_stops.get(best["shape_id"], [])
                if (d_bus + 30.0) < s.dist_along_shape_m < (board["dist_along_shape_m"] - 20.0)
            )
            eta_sec = max(
                15.0,
                (d_remaining / (v_eff / 3.6)) * weather_info["rain_bus_factor"]
                + n_stops * DWELL_TIME_PER_STOP_SEC
                - ping_age,
            )
            eta_ts = int(now_ts + eta_sec)
            if eta_ts < ready_at_stop_ts:
                continue  # this is the bus being missed — user can't reach it
            candidates.append(
                {
                    "vehicle_id": v.vehicle_id,
                    "license_plate": v.license_plate,
                    "trip_id": v.trip_id,
                    "eta_sec": round(eta_sec),
                    "eta_ts": eta_ts,
                }
            )
        candidates.sort(key=lambda c: c["eta_ts"])

        if candidates:
            chosen = candidates[0]
            bus_arrival_ts = chosen["eta_ts"]
            optimal_leave_ts = int(bus_arrival_ts - walk_sec - SAFETY_BUFFER_SEC)
            stop_wait_sec = bus_arrival_ts - int(depart_ts + walk_sec)
            ride_sec = (best.get("bus_ride_sec") or 900) * weather_info["rain_bus_factor"]
            alight_walk_sec = self._alight_walk_sec(
                best, dest_lat, dest_lon, weather_info
            )
            arrive_ts = int(bus_arrival_ts + ride_sec + alight_walk_sec)
            return {
                "available": True,
                "source_badge": source_label,
                "license_plate": chosen["license_plate"],
                "boarding_stop": board["stop_name"],
                "bus_arrival_myt": _fmt_hm(bus_arrival_ts),
                "optimal_leave_myt": _fmt_hm(optimal_leave_ts),
                "wait_min": max(0, round(stop_wait_sec / 60.0)),
                "eta_destination_myt": _fmt_hm(arrive_ts),
                "eta_destination_ts": arrive_ts,
                "fare_label": "RM 1.00 (My50 Free)",
                "cost_rm": 1.0,
                "total_wait_sec": max(0, round(arrive_ts - depart_ts)),
            }

        # --- Scheduled timetable fallback (anchored to depart day's midnight) ---
        dt = datetime.fromtimestamp(depart_ts, tz=MYT)
        depart_midnight = int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        service_ids = self.gtfs.get_active_service_ids(depart_ts)
        earliest_sec = (
            dt.hour * 3600 + dt.minute * 60 + dt.second
            + int(walk_sec + SAFETY_BUFFER_SEC)
        )
        # If the user just missed a bus at "now", skip a departure within 2 min of ready time
        if missed_trip_id is None and depart_is_now:
            earliest_sec += 0
        deps = self.gtfs.get_scheduled_departures_by_seq(
            route_id,
            int(board["stop_sequence"]),
            board["stop_id"],
            service_ids,
            earliest_sec,
            max_results=8,
        )
        if not deps:
            next_day_ts = depart_ts + 86400
            service_ids_next = self.gtfs.get_active_service_ids(next_day_ts)
            deps = self.gtfs.get_scheduled_departures_by_seq(
                route_id,
                int(board["stop_sequence"]),
                board["stop_id"],
                service_ids_next,
                0,
                max_results=3,
            )
            if deps:
                depart_midnight += 86400

        if deps:
            # Skip the departure just missed: if "now" and a dep is within 2 min of
            # ready_at_stop, pick the subsequent one.
            dep_sec = deps[0]
            if depart_is_now:
                ready_sec = earliest_sec
                if dep_sec <= ready_sec + 120 and len(deps) > 1:
                    dep_sec = deps[1]
            dep_ts = depart_midnight + dep_sec
            optimal_leave_ts = int(dep_ts - walk_sec - SAFETY_BUFFER_SEC)
            stop_wait_sec = dep_ts - int(depart_ts + walk_sec)
            ride_sec = (best.get("bus_ride_sec") or 900) * weather_info["rain_bus_factor"]
            alight_walk_sec = self._alight_walk_sec(
                best, dest_lat, dest_lon, weather_info
            )
            arrive_ts = int(dep_ts + ride_sec + alight_walk_sec)
            return {
                "available": True,
                "source_badge": "Scheduled · Rapid KL Timetable",
                "license_plate": None,
                "boarding_stop": board["stop_name"],
                "bus_arrival_myt": _fmt_hm(dep_ts),
                "optimal_leave_myt": _fmt_hm(optimal_leave_ts),
                "wait_min": max(0, round(stop_wait_sec / 60.0)),
                "eta_destination_myt": _fmt_hm(arrive_ts),
                "eta_destination_ts": arrive_ts,
                "fare_label": "RM 1.00 (My50 Free)",
                "cost_rm": 1.0,
                "total_wait_sec": max(0, round(arrive_ts - depart_ts)),
            }

        return {
            "available": False,
            "reason": "No further Rapid KL departures found today at this stop",
            "source_badge": "Scheduled · Rapid KL Timetable",
        }

    def _alight_walk_sec(
        self,
        best: dict[str, Any],
        dest_lat: float | None,
        dest_lon: float | None,
        weather_info: dict[str, Any],
    ) -> float:
        """Rain-adjusted final walk from the alighting stop to a custom destination.

        Returns 0 for stop destinations (the plan's walk_from_alight is None there).
        """
        walk_a = best.get("walk_from_alight")
        if not walk_a or dest_lat is None or dest_lon is None:
            return 0.0
        raw_sec = float(walk_a.get("base_walk_sec", 0.0))
        return max(
            raw_sec * weather_info["rain_walk_factor"],
            raw_sec + weather_info["min_extra_walk_sec"],
        )

    # ------------------------------------------------------------------
    # Option B — UM Campus Shuttle (schedule-driven, never live GPS)
    # ------------------------------------------------------------------
    def _um_shuttle(
        self,
        user_lat: float,
        user_lon: float,
        dest_lat: float | None,
        dest_lon: float | None,
        has_destination: bool,
        depart_ts: int,
        weather_info: dict[str, Any],
        now_ts: int,
    ) -> dict[str, Any]:
        if not has_destination or dest_lat is None or dest_lon is None:
            return {
                "available": False,
                "reason": "Enter a destination to check the UM Shuttle",
                "source_badge": "UM Shuttle Schedule · Free",
            }

        dt = datetime.fromtimestamp(depart_ts, tz=MYT)
        day_key = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][dt.weekday()]
        day_map = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}
        depart_midnight = int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

        # Evaluate ALL matching routes (skipping board_stop == alight_stop) and
        # pick the earliest arrival, not the first in JSON order.
        candidates: list[dict[str, Any]] = []
        for route in self.um_schedule.get("routes", []):
            board = alight = None
            best_board_d = best_alight_d = float("inf")
            for i, stop in enumerate(route.get("stops", [])):
                d_user = haversine_m(user_lat, user_lon, stop["lat"], stop["lon"])
                if d_user < UM_SHUTTLE_MATCH_RADIUS_M and d_user < best_board_d:
                    best_board_d = d_user
                    board = (i, stop)
                d_dest = haversine_m(dest_lat, dest_lon, stop["lat"], stop["lon"])
                if d_dest < UM_SHUTTLE_MATCH_RADIUS_M and d_dest < best_alight_d:
                    best_alight_d = d_dest
                    alight = (i, stop)
            if board is None or alight is None:
                continue
            board_idx, board_stop = board
            alight_idx, alight_stop = alight
            if board_stop["stop_name"] == alight_stop["stop_name"] and board_idx == alight_idx:
                continue  # boarding == alighting: no ride
            if alight_idx <= board_idx and not (
                route["stops"][0]["stop_name"] == route["stops"][-1]["stop_name"]
            ):
                continue  # alighting must come after boarding (loop routes exempt)

            # Day-of-week / operating-hours / Friday-prayer rules per route
            days = route.get("days", [])
            days_label = "/".join(day_map.get(d, d) for d in days) if days else "weekdays"
            hours = route.get("operating_hours", {})
            start_sec = _hm_to_sec(hours.get("start", "07:30"))
            end_sec = _hm_to_sec(hours.get("end", "22:00"))
            now_sec = dt.hour * 3600 + dt.minute * 60
            if day_key not in days:
                candidates.append(
                    {"unavailable": f"UM Shuttle Route {route['route_code']} operates {days_label} only"}
                )
                continue
            if not (start_sec <= now_sec <= end_sec):
                candidates.append(
                    {
                        "unavailable": (
                            f"UM Shuttle Route {route['route_code']} operates "
                            f"{hours.get('start')}–{hours.get('end')} ({days_label})"
                        )
                    }
                )
                continue
            if day_key == "fri" and 12 * 3600 + 30 * 60 <= now_sec <= 14 * 3600 + 30 * 60:
                candidates.append(
                    {"unavailable": "UM Shuttle suspended for Friday Prayer (12:30–14:30)"}
                )
                continue

            # Rain-adjusted walk to the UM boarding stop
            walk = self.walking.estimate_walk(
                user_lat, user_lon, board_stop["lat"], board_stop["lon"]
            )
            raw_walk_sec = float(walk["base_walk_sec"])
            walk_sec = max(
                raw_walk_sec * weather_info["rain_walk_factor"],
                raw_walk_sec + weather_info["min_extra_walk_sec"],
            )
            ready_at_stop_ts = int(depart_ts + walk_sec + SAFETY_BUFFER_SEC)

            # Next departure: fixed schedule first (shifted by the boarding stop's
            # offset from UM Central — the schedule lists departure times AT UM
            # Central), then headway estimate.
            fixed = route.get("fixed_departures") or []
            if fixed:
                ready_dt = datetime.fromtimestamp(ready_at_stop_ts, tz=MYT)
                ready_sec_of_day = (
                    ready_dt.hour * 3600 + ready_dt.minute * 60 + ready_dt.second
                )
                board_offset_sec = int(board_stop.get("offset_min", 0)) * 60
                # bus reaches this stop offset_min after leaving UM Central
                today_deps = sorted(_hm_to_sec(t) for t in fixed if _hm_to_sec(t) >= 0)
                next_dep_sec = next(
                    (
                        d + board_offset_sec
                        for d in today_deps
                        if d + board_offset_sec >= ready_sec_of_day
                    ),
                    None,
                )
                if next_dep_sec is not None:
                    dep_ts = depart_midnight + next_dep_sec
                    wait_sec = dep_ts - ready_at_stop_ts
                    wait_label = f"Next bus {_fmt_hm(dep_ts)}"
                else:
                    # after the last departure today: first bus tomorrow (honest wait)
                    dep_ts = depart_midnight + 86400 + today_deps[0] + board_offset_sec
                    wait_sec = dep_ts - ready_at_stop_ts
                    wait_label = f"Next bus tomorrow {fixed[0]}"
            else:
                headway = route.get("headway_min", {}).get("offpeak", 30)
                mid_wait = headway * 60 / 2
                wait_sec = int(mid_wait)
                dep_ts = ready_at_stop_ts + wait_sec
                wait_label = f"~every {headway} min (freq-based)"

            # Ride duration from document offsets (fallback: haversine @ 15 km/h)
            ride_min = alight_stop.get("offset_min", 0) - board_stop.get("offset_min", 0)
            if ride_min <= 0:
                d = haversine_m(
                    board_stop["lat"], board_stop["lon"], alight_stop["lat"], alight_stop["lon"]
                )
                ride_min = max(1, round((d / 1000.0) / 15.0 * 60.0))
            ride_sec = ride_min * 60 * weather_info["rain_bus_factor"]

            # Final walk from the UM alighting stop to the destination
            final_walk = self.walking.estimate_walk(
                alight_stop["lat"], alight_stop["lon"], dest_lat, dest_lon
            )
            raw_final_sec = float(final_walk["base_walk_sec"])
            final_sec = max(
                raw_final_sec * weather_info["rain_walk_factor"],
                raw_final_sec + weather_info["min_extra_walk_sec"],
            )

            arrive_ts = int(dep_ts + ride_sec + final_sec)
            candidates.append(
                {
                    "available": True,
                    "source_badge": "UM Shuttle Schedule · Free",
                    "route_code": route["route_code"],
                    "route_name": route.get("route_name", route["route_code"]),
                    "boarding_stop": board_stop["stop_name"],
                    "alighting_stop": alight_stop["stop_name"],
                    "walk_min": max(1, round(walk_sec / 60.0)),
                    "wait_label": wait_label,
                    "ride_min": max(1, ride_min),
                    "eta_destination_myt": _fmt_hm(arrive_ts),
                    "eta_destination_ts": arrive_ts,
                    "fare_label": "Free (UM Shuttle)",
                    "cost_rm": 0.0,
                    "total_wait_sec": max(0, round(arrive_ts - depart_ts)),
                }
            )

        available = [c for c in candidates if c.get("available")]
        if available:
            # Earliest arrival wins
            best = min(available, key=lambda c: c["eta_destination_ts"])
            return best
        if candidates:
            # matched routes exist but none operate now: show the honest reason
            return {
                "available": False,
                "reason": candidates[0]["unavailable"],
                "source_badge": "UM Shuttle Schedule · Free",
            }
        return {
            "available": False,
            "reason": "UM Shuttle serves campus routes only",
            "source_badge": "UM Shuttle Schedule · Free",
        }

    # ------------------------------------------------------------------
    # Option C — Estimated GrabCar (OSRM driving + transparent formula)
    # ------------------------------------------------------------------
    def _grab_estimate(
        self,
        user_lat: float,
        user_lon: float,
        dest_lat: float | None,
        dest_lon: float | None,
        has_destination: bool,
        depart_ts: int,
        weather_info: dict[str, Any],
        now_ts: int,
    ) -> dict[str, Any]:
        if not has_destination or dest_lat is None or dest_lon is None:
            return {
                "available": False,
                "reason": "Enter a destination for a Grab estimate",
                "source_badge": "Estimated",
            }

        key = (
            round(user_lat, 4),
            round(user_lon, 4),
            round(dest_lat, 4),
            round(dest_lon, 4),
        )
        now = time.time()
        cached = self._drive_cache.get(key)
        if cached and (now - cached[0]) < DRIVE_CACHE_TTL_SEC:
            drive = cached[1]
        else:
            drive = self._osrm_driving(user_lat, user_lon, dest_lat, dest_lon)
            self._drive_cache[key] = (now, drive)

        drive_dist_m = drive["distance_m"]
        drive_sec = drive["duration_sec"]
        drive_source = drive["source"]

        # KL traffic + rain slowdowns
        peak = is_kl_peak_hour(depart_ts)
        if peak:
            drive_sec *= 1.2
        if weather_info["is_raining"]:
            drive_sec *= weather_info["rain_bus_factor"]
        drive_min = max(1, round(drive_sec / 60.0))
        drive_km = drive_dist_m / 1000.0

        # Transparent fare range (never a live quote)
        raw_rm = max(
            GRAB_MIN_FARE_RM,
            GRAB_BASE_RM + (drive_km * GRAB_PER_KM_RM) + (drive_min * GRAB_PER_MIN_RM),
        )
        low_mult, high_mult = 1.00, 1.25
        if peak:
            low_mult, high_mult = 1.20, 1.60
        if weather_info["is_raining"]:
            # WeatherService classifies heavy rain explicitly (precip >= 2 mm or heavy WMO codes)
            heavy = bool(weather_info.get("is_heavy_rain"))
            if heavy:
                low_mult += 0.35
                high_mult += 0.60
            else:
                low_mult += 0.25
                high_mult += 0.45
        price_low_rm = max(5, math.floor(raw_rm * low_mult))
        price_high_rm = max(price_low_rm + 2, math.ceil(raw_rm * high_mult))

        if peak or weather_info["is_raining"]:
            parts = []
            if peak:
                parts.append("Peak")
            if weather_info["is_raining"]:
                parts.append("Rain")
            surge_note = " + ".join(parts) + " surge possible"
            pickup_mid_sec = 8 * 60  # 6–10 min
            pickup_min_label = "6–10 min"
        else:
            surge_note = "Normal KL fare range"
            pickup_mid_sec = int(5.5 * 60)  # 4–7 min
            pickup_min_label = "4–7 min"

        eta_ts = int(depart_ts + pickup_mid_sec + drive_sec)
        return {
            "available": True,
            "source_badge": "Estimated",
            "price_range_label": f"RM {price_low_rm}–{price_high_rm}",
            "price_low_rm": price_low_rm,
            "price_high_rm": price_high_rm,
            "distance_km": round(drive_km, 1),
            "drive_min": drive_min,
            "pickup_min_label": pickup_min_label,
            "eta_destination_myt": _fmt_hm(eta_ts),
            "eta_destination_ts": eta_ts,
            "surge_note": surge_note,
            "cost_rm": float(price_low_rm),
            "total_wait_sec": max(0, round(eta_ts - depart_ts)),
            "drive_route_source": drive_source,
            "open_grab_url": GRAB_OPEN_URL,
            "grab_deep_link": GRAB_DEEP_LINK,
        }

    def _osrm_driving(
        self, user_lat: float, user_lon: float, dest_lat: float, dest_lon: float
    ) -> dict[str, Any]:
        straight_m = haversine_m(user_lat, user_lon, dest_lat, dest_lon)
        if straight_m < 15.0:
            return {"distance_m": round(straight_m), "duration_sec": 60.0, "source": "at-destination"}
        try:
            url = f"{OSRM_DRIVING_URL}/{user_lon},{user_lat};{dest_lon},{dest_lat}"
            resp = httpx.get(url, params={"overview": "false"}, timeout=4.5)
            resp.raise_for_status()
            data = resp.json()
            routes = data.get("routes") or []
            if data.get("code") == "Ok" and routes:
                dist_m = float(routes[0]["distance"])
                if dist_m <= max(straight_m * 3.0, 350.0):
                    return {
                        "distance_m": round(dist_m),
                        "duration_sec": float(routes[0]["duration"]),
                        "source": "osrm-driving",
                    }
        except Exception as exc:
            logger.warning("OSRM driving failed: %s", exc)
        # Haversine fallback: 1.35 road factor @ 25 km/h
        dist_m = straight_m * 1.35
        return {
            "distance_m": round(dist_m),
            "duration_sec": dist_m / (25.0 / 3.6),
            "source": "haversine-fallback",
        }
