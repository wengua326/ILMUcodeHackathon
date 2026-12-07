"""Core Bus ETA & 'When to Leave' Decision Engine (AGENTS.md Section 4)."""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Any

from .config import (
    DWELL_TIME_PER_STOP_SEC,
    MYT,
    OFFPEAK_BASE_SPEED_KMH,
    PEAK_BASE_SPEED_KMH,
    SAFETY_BUFFER_SEC,
    STALE_GPS_THRESHOLD_SEC,
)
from .db import Database
from .gtfs_realtime import GTFSRealtimeClient, LiveVehicle, is_ended_trip_ghost
from .gtfs_static import GTFSStaticStore, _hms_to_sec
from .walking import WalkingService
from .weather import WeatherService


def is_kl_peak_hour(now_ts: int) -> bool:
    """KL peak traffic windows: 07:00-09:30 & 17:00-20:00 MYT (weekdays)."""
    dt = datetime.fromtimestamp(now_ts, tz=MYT)
    if dt.weekday() >= 5:
        return False
    mins = dt.hour * 60 + dt.minute
    return (7 * 60 <= mins <= 9 * 60 + 30) or (17 * 60 <= mins <= 20 * 60)


def compute_effective_speed(
    v_rolling_kmh: float | None,
    v_base_kmh: float,
) -> tuple[float, bool]:
    """Blend rolling GPS speed with KL baseline speed; never divide by zero.

    Returns (v_effective_kmh, possible_traffic_delay).
    """
    if v_rolling_kmh is None:
        return v_base_kmh, False

    if v_rolling_kmh < 5.0:
        # Stopped at red light or traffic jam: rely primarily on KL baseline & flag delay
        v_eff = max(6.0, 0.25 * max(v_rolling_kmh, 4.0) + 0.75 * v_base_kmh)
        return round(v_eff, 2), True

    v_eff = 0.65 * v_rolling_kmh + 0.35 * v_base_kmh
    v_eff = max(6.0, min(55.0, v_eff))
    possible_delay = v_rolling_kmh < (0.6 * v_base_kmh)
    return round(v_eff, 2), possible_delay


def classify_leave_state(
    leave_in_sec: float,
    eta_min: int,
    next_bus_eta_min: int | None,
    now_ts: int,
) -> dict[str, Any]:
    """Map leave_in_sec into the 4 actionable commuter states from AGENTS.md Section 4B."""
    leave_at_ts = int(now_ts + max(0.0, leave_in_sec))
    leave_at_str = datetime.fromtimestamp(leave_at_ts, tz=MYT).strftime("%H:%M")
    leave_min = max(0, int(round(leave_in_sec / 60.0)))

    if leave_in_sec > 300:
        return {
            "state": "wait",
            "severity": "emerald",
            "headline": f"Leave in {leave_min} min (at {leave_at_str})",
            "subtext": f"Relax — bus is ~{eta_min} min away. We'll alert you before it's time to walk.",
            "leave_in_sec": round(leave_in_sec),
            "leave_at_myt": leave_at_str,
        }
    if 0 <= leave_in_sec <= 300:
        return {
            "state": "get_ready",
            "severity": "amber",
            "headline": f"Get ready — leave in {max(1, leave_min)} min" if leave_min > 0 else "Get ready — leave in <1 min",
            "subtext": f"Grab your things and head out by {leave_at_str}.",
            "leave_in_sec": round(leave_in_sec),
            "leave_at_myt": leave_at_str,
        }
    if -60 <= leave_in_sec < 0:
        return {
            "state": "leave_now",
            "severity": "amber",
            "headline": f"Leave NOW! Bus is ~{eta_min} min away",
            "subtext": "Start walking right now to catch this bus with minimal waiting.",
            "leave_in_sec": round(leave_in_sec),
            "leave_at_myt": datetime.fromtimestamp(now_ts, tz=MYT).strftime("%H:%M"),
        }

    # leave_in_sec < -60 -> Too Late for first bus
    if next_bus_eta_min is not None:
        headline = f"You'll likely miss this bus. Next bus in ~{next_bus_eta_min} min"
    else:
        headline = "You'll likely miss this bus — too close to reach the stop in time"
    return {
        "state": "too_late",
        "severity": "red",
        "headline": headline,
        "subtext": "Avoid rushing in traffic; prepare for the next bus or check an alternative.",
        "leave_in_sec": round(leave_in_sec),
        "leave_at_myt": None,
    }


class ETAEngine:
    """Combines GTFS Static geometry, GTFS-RT positions, weather, OSRM walk, and SQLite history."""

    def __init__(
        self,
        gtfs: GTFSStaticStore,
        rt: GTFSRealtimeClient,
        weather: WeatherService,
        walking: WalkingService,
        db: Database,
    ) -> None:
        self.gtfs = gtfs
        self.rt = rt
        self.weather = weather
        self.walking = walking
        self.db = db

    def evaluate(
        self,
        route_id: str,
        stop_id: str,
        user_lat: float,
        user_lon: float,
        demo_mode: bool = False,
        replay_tick: int = 0,
        simulate_rain: bool = False,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        route_info = self.gtfs.routes.get(route_id)
        stop_info = self.gtfs.stops.get(stop_id)
        if not route_info or not stop_info:
            raise ValueError(f"Unknown route_id={route_id!r} or stop_id={stop_id!r}")

        weather_info = self.weather.get_weather(
            stop_info["lat"], stop_info["lon"], simulate_rain=simulate_rain
        )
        walk_base = self.walking.estimate_walk(
            user_lat, user_lon, stop_info["lat"], stop_info["lon"]
        )
        # Apply KL rain walk adjustment (+20% or minimum +2 min buffer when raining)
        raw_walk_sec = float(walk_base["base_walk_sec"])
        walk_sec = max(
            raw_walk_sec * weather_info["rain_walk_factor"],
            raw_walk_sec + weather_info["min_extra_walk_sec"],
        )

        history_info = self.db.get_historical_reliability(
            route_id=route_id, stop_id=stop_id, now_ts=ts
        )

        # Select live vehicles vs Peak-Hour Replay Mode
        replay_speeds: dict[str, float] = {}
        mode = "live"
        if demo_mode:
            vehicles, replay_speeds = self.rt.build_replay_vehicles(
                self.gtfs, route_id, stop_id, replay_tick=replay_tick, now_ts=ts
            )
            mode = "replay"
        else:
            vehicles = [v for v in self.rt.latest_vehicles if v.route_id == route_id]
            # Drop Prasarana ghost buses (finished trips still broadcast while
            # parked in the depot) so they never reach upcoming_buses or the map.
            vehicles = [
                v
                for v in vehicles
                if not is_ended_trip_ghost(
                    self.gtfs, v, self.rt.get_rolling_speed_kmh(v.vehicle_id), ts
                )
            ]

        # In replay mode, simulate peak-hour KL traffic baseline (15 km/h)
        peak_now = True if mode == "replay" else is_kl_peak_hour(ts)
        v_base_kmh = PEAK_BASE_SPEED_KMH if peak_now else OFFPEAK_BASE_SPEED_KMH

        upcoming_buses: list[dict[str, Any]] = []
        excluded_buses: list[dict[str, Any]] = []

        for v in vehicles:
            bus_eval = self._evaluate_single_bus(
                vehicle=v,
                stop_id=stop_id,
                v_base_kmh=v_base_kmh,
                weather_info=weather_info,
                history_info=history_info,
                replay_speeds=replay_speeds,
                now_ts=ts,
            )
            if bus_eval["status"] == "upcoming":
                upcoming_buses.append(bus_eval)
            else:
                excluded_buses.append(bus_eval)

        upcoming_buses.sort(key=lambda b: b["eta_sec"])

        # Determine actionable recommendation (never trigger Leave Now on a stale bus!)
        fresh_upcoming = [b for b in upcoming_buses if not b["is_stale"]]
        primary_bus = fresh_upcoming[0] if fresh_upcoming else None
        secondary_bus = fresh_upcoming[1] if len(fresh_upcoming) > 1 else None

        if primary_bus is not None:
            leave_in_sec = primary_bus["eta_sec"] - walk_sec - SAFETY_BUFFER_SEC
            next_eta_min = (
                int(round(secondary_bus["eta_sec"] / 60.0))
                if secondary_bus is not None
                else None
            )
            decision = classify_leave_state(
                leave_in_sec=leave_in_sec,
                eta_min=primary_bus["eta_mid_min"],
                next_bus_eta_min=next_eta_min,
                now_ts=ts,
            )
            # If user is too late for bus 1, also compute when to leave for bus 2
            if decision["state"] == "too_late" and secondary_bus is not None:
                bus2_leave_sec = secondary_bus["eta_sec"] - walk_sec - SAFETY_BUFFER_SEC
                bus2_leave_at = datetime.fromtimestamp(
                    int(ts + max(0.0, bus2_leave_sec)), tz=MYT
                ).strftime("%H:%M")
                decision["next_bus_leave_at_myt"] = bus2_leave_at
                decision["subtext"] = (
                    f"Catch the next bus ({secondary_bus['license_plate']}) instead — "
                    f"leave around {bus2_leave_at}."
                )
        elif upcoming_buses and all(b["is_stale"] for b in upcoming_buses):
            decision = {
                "state": "stale_only",
                "severity": "amber",
                "headline": "Bus GPS signal is stale (>3 min old)",
                "subtext": "Holding 'Leave Now' alert until fresh GPS coordinates arrive.",
                "leave_in_sec": None,
                "leave_at_myt": None,
            }
        else:
            dt_myt = datetime.fromtimestamp(ts, tz=MYT)
            off_hours = dt_myt.hour >= 23 or dt_myt.hour < 6
            decision = {
                "state": "no_buses",
                "severity": "neutral",
                "headline": (
                    "Rapid KL off-hours (11 PM – 6 AM)"
                    if off_hours
                    else f"No live Route {route_info['route_short_name']} buses approaching yet"
                ),
                "subtext": (
                    "Switch to Recorded Peak-Hour Replay to preview live tracking & Leave Now timing."
                ),
                "leave_in_sec": None,
                "leave_at_myt": None,
                "offer_replay": True,
            }

        # P1: Bus Bunching & Long-Gap Detection (<3 min apart or >20 min gap)
        bunching_alert = None
        if len(fresh_upcoming) >= 2:
            gap_sec = fresh_upcoming[1]["eta_sec"] - fresh_upcoming[0]["eta_sec"]
            if gap_sec < 180:
                bunching_alert = {
                    "type": "bunching",
                    "message": (
                        f"Bus bunching detected: {fresh_upcoming[0]['license_plate']} & "
                        f"{fresh_upcoming[1]['license_plate']} are only {max(1, round(gap_sec/60))} min apart — "
                        "expect a longer gap afterward."
                    ),
                }
            elif gap_sec > 1200:
                bunching_alert = {
                    "type": "long_gap",
                    "message": (
                        f"Long gap warning: ~{round(gap_sec/60)} min between the next two buses. "
                        "Try not to miss the first one!"
                    ),
                }

        # P1: Last-Bus Alert from GTFS Static stop_times.txt
        last_bus_info = self.gtfs.get_last_bus_info(route_id, stop_id, now_ts=ts)

        # Schedule accuracy vs live GPS/stop_arrivals anomaly check
        schedule_anomaly = self.detect_schedule_anomaly(
            route_id=route_id,
            stop_id=stop_id,
            now_ts=ts,
            fresh_upcoming=fresh_upcoming,
            demo_mode=demo_mode,
        )

        return {
            "mode": mode,
            "replay_tick": replay_tick if mode == "replay" else None,
            "generated_at": ts,
            "generated_at_myt": datetime.fromtimestamp(ts, tz=MYT).strftime("%H:%M:%S MYT"),
            "is_peak_hour": peak_now,
            "route": route_info,
            "stop": stop_info,
            "user_location": {"lat": user_lat, "lon": user_lon},
            "walking": {
                "distance_m": walk_base["distance_m"],
                "base_walk_sec": walk_base["base_walk_sec"],
                "adjusted_walk_sec": round(walk_sec),
                "adjusted_walk_min": max(1, int(round(walk_sec / 60.0))),
                "safety_buffer_sec": SAFETY_BUFFER_SEC,
                "source": walk_base["source"],
                "walk_geometry": walk_base.get("walk_geometry", []),
            },
            "weather": weather_info,
            "history": history_info,
            "decision": decision,
            "upcoming_buses": upcoming_buses,
            "excluded_buses_count": len(excluded_buses),
            "all_route_vehicles": [
                {
                    "vehicle_id": v.vehicle_id,
                    "license_plate": v.license_plate,
                    "lat": v.lat,
                    "lon": v.lon,
                    "bearing": v.bearing,
                    "timestamp": v.timestamp,
                    "is_replay": v.is_replay,
                }
                for v in vehicles
            ],
            "bunching_alert": bunching_alert,
            "last_bus": last_bus_info,
            "schedule_anomaly": schedule_anomaly,
        }

    def _terminal_departure_for_slot(
        self,
        route_id: str,
        stop_id: str,
        service_ids: list[str],
        stop_arr_sec: int,
    ) -> str | None:
        """Resolve the terminal departure HH:MM for a stop-level scheduled arrival."""
        active_sids = set(service_ids)
        for tid, rows in getattr(self.gtfs, "trip_stop_times", {}).items():
            trip_meta = self.gtfs.trips.get(tid) or {}
            if trip_meta.get("route_id") != route_id or trip_meta.get("service_id") not in active_sids:
                continue
            if not rows:
                continue
            for _, sid, arr, _ in rows:
                if sid == stop_id:
                    arr_sec = _hms_to_sec(arr)
                    if arr_sec >= 0 and abs(arr_sec - stop_arr_sec) <= 30:
                        dep = rows[0][3] or rows[0][2]
                        if dep and len(dep) >= 5:
                            return dep[:5]
        return None

    def detect_schedule_anomaly(
        self,
        route_id: str,
        stop_id: str,
        now_ts: int,
        fresh_upcoming: list[dict[str, Any]],
        demo_mode: bool = False,
    ) -> dict[str, Any] | None:
        """Cross-check scheduled timetable slots against live GPS & observed stop arrivals."""
        if demo_mode:
            return None

        service_ids = self.gtfs.get_active_service_ids(now_ts)
        sched_secs = sorted(
            {
                sec
                for sid in service_ids
                for hms in self.gtfs.scheduled_times.get((route_id, stop_id, sid), [])
                if (sec := _hms_to_sec(hms)) >= 0
            }
        )
        if not sched_secs:
            return None

        dt_now = datetime.fromtimestamp(now_ts, tz=MYT)
        midnight_ts = int(dt_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        now_sec = now_ts - midnight_ts

        # Ignore times well outside the route's operating span at this stop
        if now_sec < sched_secs[0] - 600 or now_sec > sched_secs[-1] + 1800:
            return None

        last_sched_sec = max((s for s in sched_secs if s <= now_sec), default=None)
        next_sched_sec = min((s for s in sched_secs if s > now_sec), default=None)
        headway_sec = (
            next_sched_sec - last_sched_sec
            if (last_sched_sec is not None and next_sched_sec is not None)
            else 1800
        )

        route_short = self.gtfs.routes.get(route_id, {}).get("route_short_name", route_id)
        next_live_eta_sec = fresh_upcoming[0]["eta_sec"] if fresh_upcoming else None

        def _fmt_hhmm(sec_of_day: int) -> str:
            return datetime.fromtimestamp(midnight_ts + sec_of_day, tz=MYT).strftime("%H:%M")

        recent_arrival = False
        if last_sched_sec is not None:
            recent_arrival = self.db.has_recent_stop_arrival(
                route_id=route_id,
                stop_id=stop_id,
                since_ts=midnight_ts + last_sched_sec - 300,
                until_ts=now_ts,
            )

        # 1. Missing bus: scheduled departure is overdue (>= 7 min) with no observed arrival
        if last_sched_sec is not None:
            overdue_sec = now_ts - (midnight_ts + last_sched_sec)
            upper_bound = (
                min(1800, max(480, headway_sec - 120)) if next_sched_sec is not None else 1800
            )
            if (
                420 <= overdue_sec <= upper_bound
                and not recent_arrival
                and (next_live_eta_sec is None or next_live_eta_sec > 300)
            ):
                sched_str = _fmt_hhmm(last_sched_sec)
                term_str = self._terminal_departure_for_slot(
                    route_id, stop_id, service_ids, last_sched_sec
                )
                label_time = term_str if term_str and term_str != sched_str else sched_str
                overdue_min = max(7, round(overdue_sec / 60.0))
                if term_str and term_str != sched_str:
                    title = f"{term_str} bus may be delayed or skipped"
                    if next_live_eta_sec is None:
                        msg = (
                            f"Expected here ~{sched_str} ({overdue_min} min ago). "
                            f"No live {route_short} bus approaching."
                        )
                    else:
                        next_min = max(1, round(next_live_eta_sec / 60.0))
                        msg = (
                            f"Expected here ~{sched_str} ({overdue_min} min ago) "
                            f"· Next tracked bus in ~{next_min} min."
                        )
                else:
                    title = f"Expected ~{sched_str} arrival overdue"
                    if next_live_eta_sec is None:
                        msg = (
                            f"No live {route_short} bus passed this stop "
                            f"({overdue_min} min overdue). Timetable may be off."
                        )
                    else:
                        next_min = max(1, round(next_live_eta_sec / 60.0))
                        msg = (
                            f"No bus passed this stop ({overdue_min} min overdue) "
                            f"· Next tracked bus in ~{next_min} min."
                        )
                return {
                    "type": "missing_bus",
                    "severity": "high",
                    "scheduled_myt": label_time,
                    "overdue_min": overdue_min,
                    "next_scheduled_myt": _fmt_hhmm(next_sched_sec) if next_sched_sec is not None else None,
                    "title": title,
                    "message": msg,
                }

        # 2. Untracked upcoming: scheduled slot due within 12 min, yet 0 live GPS buses approaching
        if next_sched_sec is not None and len(fresh_upcoming) == 0:
            until_next_sec = (midnight_ts + next_sched_sec) - now_ts
            if 0 < until_next_sec <= 720:
                next_str = _fmt_hhmm(next_sched_sec)
                term_str = self._terminal_departure_for_slot(
                    route_id, stop_id, service_ids, next_sched_sec
                )
                label_time = term_str if term_str and term_str != next_str else next_str
                due_min = max(1, round(until_next_sec / 60.0))
                if term_str and term_str != next_str:
                    title = f"{term_str} bus not on GPS"
                    msg = (
                        f"Expected here in ~{due_min} min (~{next_str}), "
                        f"with 0 live {route_short} buses approaching."
                    )
                else:
                    title = f"Expected ~{next_str} arrival not on GPS"
                    msg = f"Due in ~{due_min} min at this stop, with 0 live {route_short} buses approaching."
                return {
                    "type": "untracked_upcoming",
                    "severity": "medium",
                    "scheduled_myt": label_time,
                    "due_in_min": due_min,
                    "title": title,
                    "message": msg,
                }

        # 3. Delayed bus: live bus approaching, but landing >= 10 min behind the missed slot
        if last_sched_sec is not None and not recent_arrival and next_live_eta_sec is not None:
            overdue_sec = now_ts - (midnight_ts + last_sched_sec)
            predicted_arrival_ts = now_ts + next_live_eta_sec
            delay_sec = predicted_arrival_ts - (midnight_ts + last_sched_sec)
            if (
                overdue_sec >= 480
                and delay_sec >= 600
                and (next_sched_sec is None or predicted_arrival_ts < (midnight_ts + next_sched_sec) - 300)
            ):
                sched_str = _fmt_hhmm(last_sched_sec)
                term_str = self._terminal_departure_for_slot(
                    route_id, stop_id, service_ids, last_sched_sec
                )
                label_time = term_str if term_str and term_str != sched_str else sched_str
                delay_min = max(10, round(delay_sec / 60.0))
                plate = fresh_upcoming[0].get("license_plate", "Live bus")
                if term_str and term_str != sched_str:
                    title = f"{term_str} bus running ~{delay_min} min late"
                    msg = f"Bus {plate} is tracking behind the ~{sched_str} arrival here."
                else:
                    title = f"Expected ~{sched_str} arrival ~{delay_min} min late"
                    msg = f"Bus {plate} is tracking behind this stop's {sched_str} timetable."
                return {
                    "type": "delayed_bus",
                    "severity": "medium",
                    "scheduled_myt": label_time,
                    "delay_min": delay_min,
                    "title": title,
                    "message": msg,
                }

        return None

    def _evaluate_single_bus(
        self,
        vehicle: LiveVehicle,
        stop_id: str,
        v_base_kmh: float,
        weather_info: dict[str, Any],
        history_info: dict[str, Any],
        replay_speeds: dict[str, float],
        now_ts: int,
    ) -> dict[str, Any]:
        shape_id = self.gtfs.resolve_shape_for_vehicle(
            vehicle.trip_id, vehicle.route_id, vehicle.lat, vehicle.lon
        )
        if not shape_id:
            return {"status": "excluded", "reason": "no_shape", "vehicle_id": vehicle.vehicle_id}

        target_stop = self.gtfs.find_stop_on_shape(shape_id, stop_id)
        if target_stop is None:
            return {
                "status": "excluded",
                "reason": "opposite_direction_or_different_variant",
                "vehicle_id": vehicle.vehicle_id,
            }

        d_bus, cross_track_m = self.gtfs.project_point_onto_shape(
            shape_id, vehicle.lat, vehicle.lon
        )
        d_stop = target_stop.dist_along_shape_m

        if cross_track_m > 400.0:
            return {
                "status": "excluded",
                "reason": f"off_route_{round(cross_track_m)}m",
                "vehicle_id": vehicle.vehicle_id,
            }

        if d_bus > d_stop + 40.0:
            return {
                "status": "excluded",
                "reason": "already_passed_stop",
                "vehicle_id": vehicle.vehicle_id,
            }

        d_remaining = max(0.0, d_stop - d_bus)

        # Count intermediate stops strictly between d_bus and d_stop
        stops_on_shape = self.gtfs.shape_stops.get(shape_id, [])
        n_stops = sum(
            1
            for s in stops_on_shape
            if (d_bus + 30.0) < s.dist_along_shape_m < (d_stop - 20.0)
        )

        ping_age = max(0, now_ts - vehicle.timestamp)
        is_stale = ping_age > STALE_GPS_THRESHOLD_SEC

        if vehicle.is_replay and vehicle.vehicle_id in replay_speeds:
            v_rolling = replay_speeds[vehicle.vehicle_id]
        else:
            v_rolling = self.rt.get_rolling_speed_kmh(vehicle.vehicle_id)

        v_effective_kmh, possible_traffic_delay = compute_effective_speed(
            v_rolling_kmh=v_rolling, v_base_kmh=v_base_kmh
        )
        v_effective_mps = v_effective_kmh / 3.6

        # AGENTS.md Section 4A formula:
        # eta_sec = (d_remaining / v_effective) * rain_bus_factor + (n_stops * 25) - ping_age
        raw_travel_sec = (
            (d_remaining / v_effective_mps)
            * weather_info["rain_bus_factor"]
            * history_info["reliability_multiplier"]
        )
        dwell_sec = n_stops * DWELL_TIME_PER_STOP_SEC
        eta_sec = max(15.0, raw_travel_sec + dwell_sec - ping_age)

        # Honest ETA range (wider for traffic delay, rain, or longer distance)
        spread_pct = 0.14
        if weather_info["is_raining"]:
            spread_pct += 0.06
        if possible_traffic_delay:
            spread_pct += 0.08
        low_min = max(1, int(math.floor((eta_sec * (1.0 - spread_pct)) / 60.0)))
        high_min = max(low_min + 1, int(math.ceil((eta_sec * (1.0 + spread_pct)) / 60.0)))
        mid_min = max(1, int(round(eta_sec / 60.0)))

        dist_km = round(d_remaining / 1000.0, 2)
        stops_label = f"{n_stops} stop{'s' if n_stops != 1 else ''} away"
        age_label = f"updated {ping_age}s ago" if ping_age < 120 else f"updated {ping_age // 60}m ago"
        context_line = f"~{low_min}–{high_min} min · {stops_label} ({dist_km:.1f} km) · {age_label}"

        return {
            "status": "upcoming",
            "vehicle_id": vehicle.vehicle_id,
            "license_plate": vehicle.license_plate,
            "trip_id": vehicle.trip_id,
            "shape_id": shape_id,
            "lat": vehicle.lat,
            "lon": vehicle.lon,
            "bearing": vehicle.bearing,
            "distance_remaining_m": round(d_remaining),
            "distance_remaining_km": dist_km,
            "stops_away": n_stops,
            "ping_age_sec": ping_age,
            "is_stale": is_stale,
            "v_rolling_kmh": v_rolling,
            "v_effective_kmh": v_effective_kmh,
            "possible_traffic_delay": possible_traffic_delay,
            "eta_sec": round(eta_sec),
            "eta_min_low": low_min,
            "eta_min_high": high_min,
            "eta_mid_min": mid_min,
            "eta_range_label": f"~{low_min}–{high_min} min",
            "context_line": context_line,
            "is_replay": vehicle.is_replay,
        }
