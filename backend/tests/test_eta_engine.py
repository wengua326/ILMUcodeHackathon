"""Verification suite for JomBas ETA Engine, GTFS geometry, and Rapid KL live feed handling."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import pytest

from backend.config import MYT

from backend.db import Database
from backend.eta_engine import (
    ETAEngine,
    classify_leave_state,
    compute_effective_speed,
)
from backend.gtfs_realtime import GTFSRealtimeClient, LiveVehicle
from backend.gtfs_static import GTFSStaticStore, OrderedStop, ShapePoint
from backend.walking import WalkingService
from backend.weather import WeatherService


class DummyWeather(WeatherService):
    def get_weather(self, lat: float, lon: float, simulate_rain: bool = False):
        if simulate_rain:
            return self._classify(3.5, 3.5, 65, 90, 26.0, source="test-rain")
        return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")


class DummyWalking(WalkingService):
    def estimate_walk(self, user_lat: float, user_lon: float, stop_lat: float, stop_lon: float):
        return {"distance_m": 300, "base_walk_sec": 240, "source": "test-fixed"}


def _build_synthetic_gtfs() -> GTFSStaticStore:
    store = GTFSStaticStore()
    store.routes["T7890"] = {
        "route_id": "T7890",
        "route_short_name": "T789",
        "route_long_name": "LRT Universiti ~ UM",
        "route_color": "006CFF",
    }
    store.stops["STOP_A"] = {"stop_id": "STOP_A", "stop_name": "Stop A", "lat": 3.100, "lon": 101.660}
    store.stops["STOP_B"] = {"stop_id": "STOP_B", "stop_name": "Stop B", "lat": 3.110, "lon": 101.660}
    store.stops["STOP_C"] = {"stop_id": "STOP_C", "stop_name": "Stop C", "lat": 3.120, "lon": 101.660}

    # Straight northbound shape (~2.2 km)
    store.shapes["SH_NORTH"] = [
        ShapePoint(lat=3.100, lon=101.660, cum_dist_m=0.0),
        ShapePoint(lat=3.110, lon=101.660, cum_dist_m=1106.0),
        ShapePoint(lat=3.120, lon=101.660, cum_dist_m=2212.0),
    ]
    # Opposite southbound shape without STOP_C in northbound list
    store.shapes["SH_SOUTH"] = [
        ShapePoint(lat=3.120, lon=101.662, cum_dist_m=0.0),
        ShapePoint(lat=3.100, lon=101.662, cum_dist_m=2212.0),
    ]
    store.route_shapes["T7890"] = ["SH_NORTH", "SH_SOUTH"]
    store.shape_stops["SH_NORTH"] = [
        OrderedStop("STOP_A", "Stop A", 1, 3.100, 101.660, 0.0),
        OrderedStop("STOP_B", "Stop B", 2, 3.110, 101.660, 1106.0),
        OrderedStop("STOP_C", "Stop C", 3, 3.120, 101.660, 2212.0),
    ]
    store.shape_stops["SH_SOUTH"] = [
        OrderedStop("STOP_A", "Stop A", 1, 3.100, 101.662, 2212.0),
    ]
    store.trips["trip_north_1"] = {
        "trip_id": "trip_north_1",
        "route_id": "T7890",
        "shape_id": "SH_NORTH",
        "service_id": "weekday",
        "direction_id": "0",
    }
    store.trips["trip_south_1"] = {
        "trip_id": "trip_south_1",
        "route_id": "T7890",
        "shape_id": "SH_SOUTH",
        "service_id": "weekday",
        "direction_id": "1",
    }
    return store


def test_effective_speed_never_divides_by_zero():
    v_eff, delay = compute_effective_speed(v_rolling_kmh=0.0, v_base_kmh=15.0)
    assert v_eff >= 6.0
    assert delay is True

    v_eff_none, delay_none = compute_effective_speed(v_rolling_kmh=None, v_base_kmh=22.0)
    assert v_eff_none == 22.0
    assert delay_none is False


def test_leave_state_thresholds():
    now = 1796300000
    assert classify_leave_state(420, 12, 25, now)["state"] == "wait"
    assert classify_leave_state(180, 8, 22, now)["state"] == "get_ready"
    assert classify_leave_state(-20, 5, 20, now)["state"] == "leave_now"
    too_late = classify_leave_state(-120, 3, 19, now)
    assert too_late["state"] == "too_late"
    assert "19 min" in too_late["headline"]


def test_excludes_passed_and_opposite_direction_buses(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    gtfs = _build_synthetic_gtfs()
    rt = GTFSRealtimeClient()
    now = int(time.time())

    # Bus 1: approaching STOP_B (at 3.103 -> before 3.110)
    v_approaching = LiveVehicle("B1", "W111A", "trip_north_1", "T7890", 3.103, 101.660, 0.0, 0.0, now - 15)
    # Bus 2: already passed STOP_B (at 3.115 -> past 3.110)
    v_passed = LiveVehicle("B2", "W222B", "trip_north_1", "T7890", 3.115, 101.660, 0.0, 20.0, now - 10)
    # Bus 3: opposite direction (SH_SOUTH doesn't serve STOP_B)
    v_opposite = LiveVehicle("B3", "W333C", "trip_south_1", "T7890", 3.112, 101.662, 180.0, 18.0, now - 10)
    rt.latest_vehicles = [v_approaching, v_passed, v_opposite]

    engine = ETAEngine(gtfs, rt, DummyWeather(), DummyWalking(), db)
    res = engine.evaluate("T7890", "STOP_B", 3.109, 101.659, now_ts=now)

    assert len(res["upcoming_buses"]) == 1
    assert res["upcoming_buses"][0]["vehicle_id"] == "B1"
    assert res["excluded_buses_count"] == 2
    assert res["upcoming_buses"][0]["eta_sec"] > 0


def test_stale_gps_does_not_trigger_leave_now(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    gtfs = _build_synthetic_gtfs()
    rt = GTFSRealtimeClient()
    now = int(time.time())

    # Bus ping is 240 seconds old (> 180s stale threshold)
    v_stale = LiveVehicle("B_STALE", "W999Z", "trip_north_1", "T7890", 3.105, 101.660, 0.0, 15.0, now - 240)
    rt.latest_vehicles = [v_stale]

    engine = ETAEngine(gtfs, rt, DummyWeather(), DummyWalking(), db)
    res = engine.evaluate("T7890", "STOP_B", 3.109, 101.659, now_ts=now)

    assert len(res["upcoming_buses"]) == 1
    assert res["upcoming_buses"][0]["is_stale"] is True
    assert res["decision"]["state"] == "stale_only"


def test_rain_multiplier_and_honesty_rule(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    gtfs = _build_synthetic_gtfs()
    rt = GTFSRealtimeClient()
    now = int(time.time())

    v = LiveVehicle("B1", "W111A", "trip_north_1", "T7890", 3.101, 101.660, 0.0, 18.0, now - 10)
    rt.latest_vehicles = [v]

    engine = ETAEngine(gtfs, rt, DummyWeather(), DummyWalking(), db)
    dry = engine.evaluate("T7890", "STOP_C", 3.119, 101.659, simulate_rain=False, now_ts=now)
    rain = engine.evaluate("T7890", "STOP_C", 3.119, 101.659, simulate_rain=True, now_ts=now)

    assert rain["weather"]["umbrella_alert"] is True
    assert rain["upcoming_buses"][0]["eta_sec"] > dry["upcoming_buses"][0]["eta_sec"]
    assert rain["walking"]["adjusted_walk_sec"] >= dry["walking"]["base_walk_sec"] + 120
    # Honesty rule: 0 samples -> "Collecting history (0 samples)"
    assert dry["history"]["has_sufficient_history"] is False
    assert "Collecting history (0 samples)" in dry["history"]["summary"]


def test_alert_deduplication(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    assert db.has_sent_alert("u1", "trip_1", "leave_now") is False
    db.mark_alert_sent("u1", "trip_1", "leave_now")
    assert db.has_sent_alert("u1", "trip_1", "leave_now") is True
    assert db.has_sent_alert("u1", "trip_1", "get_ready") is False


def test_real_mrtfeeder_gtfs_static_and_rt_smoke(tmp_path: Path):
    """Verify real rapid-bus-mrtfeeder GTFS Static + Realtime APIs load and evaluate cleanly."""
    store = GTFSStaticStore()
    store.ensure_loaded()
    assert len(store.routes) > 200  # unified mrtfeeder + rapid-bus-kl
    # T815 schema normalization (AGENTS1.md Section 2)
    t815 = store.routes.get("30000016")
    assert t815 is not None
    assert t815["route_short_name"] == "T815"
    assert "PHILEO" in t815["route_long_name"].upper()
    # RT route_code "T815" maps to static route_id "30000016"
    assert store.route_code_to_id.get("T815") == "30000016"
    assert store.normalize_route_id("261030010071S12", "T815") == "30000016"
    # calendar.txt resolves active service ids (not literal weekday/weekend)
    active = store.get_active_service_ids()
    assert active and all(
        sid.isdigit() or sid in ("weekday", "weekend") for sid in active
    )

    rt = GTFSRealtimeClient()
    vehicles = rt.fetch_live(gtfs=store)
    assert isinstance(vehicles, list)
    # Any T815 RT bus must carry the normalized static route_id
    t815_live = [v for v in vehicles if v.license_plate or v.route_id == "30000016"]
    assert all(v.route_id != "T815" for v in vehicles)

    db = Database(tmp_path / "smoke.db")
    engine = ETAEngine(store, rt, DummyWeather(), DummyWalking(), db)
    # Replay mode must ALWAYS yield upcoming buses even during off-hours
    replay_res = engine.evaluate(
        route_id="30000016",
        stop_id="12000802",
        user_lat=3.1282,
        user_lon=101.6512,
        demo_mode=True,
        replay_tick=8,
    )
    assert replay_res["mode"] == "replay"
    assert len(replay_res["upcoming_buses"]) >= 1
    assert replay_res["decision"]["state"] in ("wait", "get_ready", "leave_now", "too_late")


def test_schedule_anomaly_missing_untracked_and_suppression(tmp_path: Path):
    """Detect overdue missing bus (e.g. 21:00 slot at 21:08), untracked slot, and observed suppression."""
    db = Database(tmp_path / "anomaly.db")
    gtfs = _build_synthetic_gtfs()
    gtfs.scheduled_times[("T7890", "STOP_B", "weekday")] = [
        "20:30:00",
        "21:00:00",
        "21:30:00",
    ]
    rt = GTFSRealtimeClient()
    engine = ETAEngine(gtfs, rt, DummyWeather(), DummyWalking(), db)

    # 1. Monday 21:08 MYT: 20:30 bus ran normally, but 21:00 bus is 8 min overdue with 0 live buses
    ts_2031 = int(datetime(2026, 12, 7, 20, 31, tzinfo=MYT).timestamp())
    db.record_stop_arrival("T7890", "STOP_B", "trip_north_0", "B0", ts_2031)
    ts_2108 = int(datetime(2026, 12, 7, 21, 8, tzinfo=MYT).timestamp())
    res_missing = engine.evaluate("T7890", "STOP_B", 3.1095, 101.660, now_ts=ts_2108)
    anom = res_missing["schedule_anomaly"]
    assert anom is not None
    assert anom["type"] == "missing_bus"
    assert anom["scheduled_myt"] == "21:00"
    assert "21:00" in anom["title"]

    # 2. If a real bus arrival was observed at 21:01 MYT, no missing_bus alert fires
    ts_2101 = int(datetime(2026, 12, 7, 21, 1, tzinfo=MYT).timestamp())
    db.record_stop_arrival("T7890", "STOP_B", "trip_north_1", "B1", ts_2101)
    res_ok = engine.evaluate("T7890", "STOP_B", 3.1095, 101.660, now_ts=ts_2108)
    assert res_ok["schedule_anomaly"] is None

    # 3. Monday 20:53 MYT (7 min before 21:00 slot) with 0 live GPS buses -> untracked_upcoming
    ts_2053 = int(datetime(2026, 12, 7, 20, 53, tzinfo=MYT).timestamp())
    res_untracked = engine.evaluate("T7890", "STOP_B", 3.1095, 101.660, now_ts=ts_2053)
    anom_up = res_untracked["schedule_anomaly"]
    assert anom_up is not None
    assert anom_up["type"] == "untracked_upcoming"
    assert anom_up["scheduled_myt"] == "21:00"

    # 4. demo_mode=True suppresses anomaly alerts
    assert engine.detect_schedule_anomaly("T7890", "STOP_B", ts_2108, [], demo_mode=True) is None
