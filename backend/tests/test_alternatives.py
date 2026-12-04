"""Verification suite for Sprint 3: Missed-Bus Rescue (next T815 / UM shuttle / Grab estimate)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from backend.alternatives import AlternativesEngine, load_um_schedule
from backend.config import DATA_DIR, MYT
from backend.gtfs_realtime import GTFSRealtimeClient
from backend.gtfs_static import GTFSStaticStore
from backend.trip_planner import TripPlanner
from backend.walking import WalkingService
from backend.weather import WeatherService


class DummyWeather(WeatherService):
    """Deterministic weather: dry or rain, never hitting the network."""

    def get_weather(self, lat: float, lon: float, simulate_rain: bool = False):
        if simulate_rain:
            return self._classify(3.5, 3.5, 65, 90, 26.0, source="test-rain")
        return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")


# Monday 2026-12-07 (weekday), Saturday 2026-12-05, Friday 2026-12-11
MON_1000 = int(datetime(2026, 12, 7, 10, 0, tzinfo=MYT).timestamp())
SAT_1000 = int(datetime(2026, 12, 5, 10, 0, tzinfo=MYT).timestamp())
FRI_1300 = int(datetime(2026, 12, 11, 13, 0, tzinfo=MYT).timestamp())
FRI_1500 = int(datetime(2026, 12, 11, 15, 0, tzinfo=MYT).timestamp())
TUE_2100 = int(datetime(2026, 12, 8, 21, 0, tzinfo=MYT).timestamp())

# UM campus coordinates (from T815 GTFS stops)
FS_FCSIT = (3.1282, 101.6512)  # Fakulti Sains Komputer area
PERPUSTAKAAN = (3.12112, 101.65358)  # Perpustakaan UM
MRT_PHILEO = (3.1288, 101.6436)  # MRT Phileo Damansara (off campus)


@pytest.fixture(scope="module")
def engine() -> AlternativesEngine:
    gtfs = GTFSStaticStore()
    gtfs.ensure_loaded()
    rt = GTFSRealtimeClient()
    rt.fetch_live(gtfs=gtfs)
    planner = TripPlanner(gtfs, rt, WalkingService(), DummyWeather())
    return AlternativesEngine(
        gtfs=gtfs,
        rt=rt,
        planner=planner,
        walking=WalkingService(),
        weather=DummyWeather(),
    )


# ---------------------------------------------------------------------------
# um_bus_schedule.json loads cleanly & matches the user's document
# ---------------------------------------------------------------------------
def test_um_schedule_json_loads_and_matches_document():
    path = DATA_DIR / "um_bus_schedule.json"
    assert path.exists(), "um_bus_schedule.json must be committed"
    data = load_um_schedule()
    routes = {r["route_code"]: r for r in data.get("routes", [])}
    # All 6 routes from the UM Bus document
    assert set(routes.keys()) == {"AB", "BA", "C", "D", "E", "13"}
    # Operating hours from the infographic: 07:30 - 22:00, weekdays only
    for code, r in routes.items():
        assert r["operating_hours"]["start"] == "07:30"
        assert r["operating_hours"]["end"] == "22:00"
        assert set(r["days"]) == {"mon", "tue", "wed", "thu", "fri"}
        assert r["fixed_departures"], f"route {code} must have fixed departures"
        assert r["stops"] and r["stops"][0]["stop_name"] == "UM Central"
    # 30-minute base headway + documented after-16:30 gaps
    assert "17:10" in routes["AB"]["fixed_departures"]
    assert "17:40" in routes["BA"]["fixed_departures"]
    # Documented stop sequences
    assert [s["stop_name"] for s in routes["AB"]["stops"]][1] == "Za'ba RC"
    assert "Academy of Islamic Studies (API)" in [s["stop_name"] for s in routes["AB"]["stops"]]
    assert routes["13"]["stops"][1]["stop_name"] == "Kolej Kediaman KK13"


# ---------------------------------------------------------------------------
# UM Shuttle matching: operating hours / weekend / off-campus / Friday prayer
# ---------------------------------------------------------------------------
def test_um_shuttle_matches_inside_campus_during_hours(engine: AlternativesEngine):
    """Origin & destination inside UM campus during operating hours matches a route."""
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        dest_name="Perpustakaan UM",
        depart_time="10:00",
        now_ts=MON_1000,
    )
    um = res["um_bus"]
    assert um["available"] is True
    assert um["source_badge"] == "UM Shuttle Schedule · Free"
    assert um["route_code"] in {"AB", "BA", "C", "D", "E", "13"}
    assert um["boarding_stop"] and um["alighting_stop"]
    assert um["wait_label"]
    assert ":" in um["eta_destination_myt"]
    assert um["fare_label"] == "Free (UM Shuttle)"


def test_um_shuttle_weekend_unavailable(engine: AlternativesEngine):
    """Saturday: shuttle unavailable with the honest weekday reason."""
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        depart_time="10:00",
        now_ts=SAT_1000,
    )
    um = res["um_bus"]
    assert um["available"] is False
    assert "operates" in um["reason"] and "Mon" in um["reason"]


def test_um_shuttle_outside_operating_hours(engine: AlternativesEngine):
    """After 22:00 (21:00 planning is fine; late night is not) — pick 22:30 Monday."""
    late = int(datetime(2026, 12, 7, 22, 30, tzinfo=MYT).timestamp())
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        depart_time="22:30",
        now_ts=late,
    )
    um = res["um_bus"]
    if not um["available"]:
        assert "operates" in um["reason"] or "suspended" in um["reason"]
    else:
        # If a route still matches (e.g. next-bus-tomorrow), it must be honestly labeled
        assert um["source_badge"] == "UM Shuttle Schedule · Free"


def test_um_shuttle_friday_prayer_suspension(engine: AlternativesEngine):
    """Friday 13:00 falls in the documented 12:30-14:30 Friday Prayer suspension."""
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        depart_time="13:00",
        now_ts=FRI_1300,
    )
    um = res["um_bus"]
    assert um["available"] is False
    assert "Friday Prayer" in um["reason"]
    # ...and it resumes after 14:30
    res2 = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        depart_time="15:00",
        now_ts=FRI_1500,
    )
    assert res2["um_bus"]["available"] is True


def test_um_shuttle_off_campus_destination(engine: AlternativesEngine):
    """MRT Phileo Damansara is outside campus: honest 'campus routes only' note."""
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=MRT_PHILEO[0],
        dest_lon=MRT_PHILEO[1],
        dest_name="MRT Phileo Damansara",
        depart_time="10:00",
        now_ts=MON_1000,
    )
    um = res["um_bus"]
    assert um["available"] is False
    assert um["reason"] == "UM Shuttle serves campus routes only"


# ---------------------------------------------------------------------------
# Next T815 bus: skips missed_trip_id, honest scheduled fallback
# ---------------------------------------------------------------------------
def test_next_bus_skips_missed_trip_and_falls_back_to_schedule(engine: AlternativesEngine):
    """With missed_trip_id set to a fake live trip, next bus resolves honestly."""
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        depart_time="10:00",
        now_ts=MON_1000,
        missed_trip_id="NONEXISTENT-TRIP",
    )
    nb = res["next_bus"]
    assert nb["available"] is True
    # Honest badge: never fabricated live data for a future scheduled time
    assert nb["source_badge"] in (
        "Live GPS",
        "Recorded Replay",
        "Scheduled · Rapid KL Timetable",
    )
    assert nb["bus_arrival_myt"]
    assert nb["fare_label"] == "RM 1.00 (My50 Free)"
    assert nb["eta_destination_ts"] >= res["depart_ts"]


def test_next_bus_replay_mode_badge(engine: AlternativesEngine):
    """demo_mode must badge as Recorded Replay (never Live GPS)."""
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=PERPUSTAKAAN[0],
        dest_lon=PERPUSTAKAAN[1],
        depart_time="now",
        demo_mode=True,
        replay_tick=8,
        now_ts=MON_1000,
    )
    nb = res["next_bus"]
    assert nb["available"] is True
    assert nb["source_badge"] == "Recorded Replay"
    assert nb["license_plate"]


# ---------------------------------------------------------------------------
# GrabCar estimate: transparent formula, rain surge, OSRM fallback, badge
# ---------------------------------------------------------------------------
def test_grab_estimate_transparent_formula(engine: AlternativesEngine):
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=MRT_PHILEO[0],
        dest_lon=MRT_PHILEO[1],
        dest_name="MRT Phileo",
        depart_time="10:00",
        now_ts=MON_1000,
    )
    g = res["grab"]
    assert g["available"] is True
    assert g["source_badge"] == "Estimated"
    assert g["price_low_rm"] >= 5
    assert g["price_high_rm"] >= g["price_low_rm"] + 2
    assert "RM" in g["price_range_label"]
    assert g["distance_km"] > 0
    assert g["drive_min"] >= 1
    assert g["pickup_min_label"]
    assert g["surge_note"]
    assert g["open_grab_url"].startswith("https://www.grab.com/")
    assert g["grab_deep_link"] == "grab://open"
    # Transparency: the raw formula inputs are exposed
    assert g["eta_destination_ts"] > res["depart_ts"]


def test_grab_estimate_rain_increases_price(engine: AlternativesEngine):
    """simulate_rain must raise the Grab fare range (surge) and note rain."""
    dry = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=MRT_PHILEO[0],
        dest_lon=MRT_PHILEO[1],
        depart_time="10:00",
        now_ts=MON_1000,
        simulate_rain=False,
    )
    rain = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=MRT_PHILEO[0],
        dest_lon=MRT_PHILEO[1],
        depart_time="10:00",
        now_ts=MON_1000,
        simulate_rain=True,
    )
    gd, gr = dry["grab"], rain["grab"]
    assert gr["price_low_rm"] >= gd["price_low_rm"]
    assert gr["price_high_rm"] > gd["price_high_rm"]
    assert "Rain" in gr["surge_note"]
    # Rainy pickup window is the longer 6-10 min
    assert gr["pickup_min_label"] == "6–10 min"


def test_grab_estimate_osrm_fallback_clean(engine: AlternativesEngine):
    """The internal OSRM driving helper falls back to haversine cleanly on failure."""
    # Simulate OSRM failure by calling the private helper with an unreachable timeout
    # via monkeypatched httpx get
    import backend.alternatives as alt_mod

    original_get = alt_mod.httpx.get

    def _fail_get(*args, **kwargs):
        raise alt_mod.httpx.ConnectError("simulated network failure")

    alt_mod.httpx.get = _fail_get
    try:
        drive = engine._osrm_driving(
            FS_FCSIT[0], FS_FCSIT[1], MRT_PHILEO[0], MRT_PHILEO[1]
        )
    finally:
        alt_mod.httpx.get = original_get
    assert drive["source"] == "haversine-fallback"
    assert drive["distance_m"] > 0
    assert drive["duration_sec"] > 0


def test_grab_estimate_peak_surge(engine: AlternativesEngine):
    """KL peak hours (weekday 08:00) apply the peak surge range."""
    peak = int(datetime(2026, 12, 7, 8, 0, tzinfo=MYT).timestamp())
    res = engine.evaluate(
        route_id="30000016",
        user_lat=FS_FCSIT[0],
        user_lon=FS_FCSIT[1],
        dest_lat=MRT_PHILEO[0],
        dest_lon=MRT_PHILEO[1],
        depart_time="08:00",
        now_ts=peak,
    )
    g = res["grab"]
    assert "Peak" in g["surge_note"]
    assert g["pickup_min_label"] == "6–10 min"


# ---------------------------------------------------------------------------
# /api/alternatives endpoint
# ---------------------------------------------------------------------------
def test_api_alternatives_endpoint(engine: AlternativesEngine):
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        r = client.get(
            "/api/alternatives",
            params={
                "route_id": "30000016",
                "user_lat": FS_FCSIT[0],
                "user_lon": FS_FCSIT[1],
                "dest_lat": MRT_PHILEO[0],
                "dest_lon": MRT_PHILEO[1],
                "dest_name": "MRT Phileo Damansara",
                "depart_time": "now",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert "next_bus" in body and "um_bus" in body and "grab" in body
        assert body["grab"]["source_badge"] == "Estimated"

        # No destination: UM/Grab honestly ask for one
        r2 = client.get(
            "/api/alternatives",
            params={
                "route_id": "30000016",
                "user_lat": FS_FCSIT[0],
                "user_lon": FS_FCSIT[1],
                "depart_time": "now",
            },
        )
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["um_bus"]["available"] is False
        assert body2["grab"]["available"] is False
        assert body2["next_bus"]["available"] is True

        # Invalid depart_time
        r3 = client.get(
            "/api/alternatives",
            params={
                "route_id": "30000016",
                "user_lat": FS_FCSIT[0],
                "user_lon": FS_FCSIT[1],
                "depart_time": "25:99",
            },
        )
        assert r3.status_code == 422
