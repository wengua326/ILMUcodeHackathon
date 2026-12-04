"""Verification suite: Prasarana ended-trip 'ghost bus' filter."""

from __future__ import annotations

from datetime import datetime

import pytest

from backend.config import MYT
from backend.gtfs_realtime import GTFSRealtimeClient, LiveVehicle, is_ended_trip_ghost
from backend.gtfs_static import GTFSStaticStore


@pytest.fixture(scope="module")
def store() -> GTFSStaticStore:
    s = GTFSStaticStore()
    s.ensure_loaded()
    return s


# Real T815 trips (verified against the live feed):
# - 261030010073S12 ends 23:05 MYT
# - 261030010233S12 ends 24:05 MYT (00:05 post-midnight — the real 23:30 last trip)
TRIP_END_2305 = "261030010073S12"
TRIP_END_2405 = "261030010233S12"


def test_get_trip_end_sec_resolves_scheduled_end(store: GTFSStaticStore):
    """get_trip_end_sec returns the final stop's scheduled seconds-of-day."""
    end = store.get_trip_end_sec(TRIP_END_2305)
    assert end is not None
    assert end == 23 * 3600 + 5 * 60
    # post-midnight trip end (24:xx) is supported
    end2 = store.get_trip_end_sec(TRIP_END_2405)
    assert end2 == 24 * 3600 + 5 * 60
    # unknown trip returns None (filter skips it)
    assert store.get_trip_end_sec("NONEXISTENT-TRIP") is None


def test_ghost_bus_excluded_when_past_end_and_stationary(store: GTFSStaticStore):
    """>30 min past scheduled trip end + stationary -> ended_trip_ghost."""
    # At 23:40 MYT, trip ending 23:05 is 35 minutes past its end
    now = int(datetime(2026, 12, 7, 23, 40, tzinfo=MYT).timestamp())
    ghost = LiveVehicle(
        vehicle_id="V1",
        license_plate="VAJ8974",
        trip_id=TRIP_END_2305,
        route_id="30000016",
        lat=3.1184,
        lon=101.6542,
        bearing=0.0,
        speed_raw=0.0,  # parked in depot
        timestamp=now - 60,
    )
    assert is_ended_trip_ghost(store, ghost, rolling_speed_kmh=None, now_ts=now) is True
    # Rolling window agreeing it's stationary also counts
    assert is_ended_trip_ghost(store, ghost, rolling_speed_kmh=1.2, now_ts=now) is True


def test_ghost_bus_kept_when_moving_after_end(store: GTFSStaticStore):
    """A bus slightly past its end time but still moving is NOT a ghost
    (legitimately finishing its final loop)."""
    now = int(datetime(2026, 12, 7, 23, 40, tzinfo=MYT).timestamp())
    running = LiveVehicle(
        vehicle_id="V2",
        license_plate="WVB123",
        trip_id=TRIP_END_2305,
        route_id="30000016",
        lat=3.1184,
        lon=101.6542,
        bearing=0.0,
        speed_raw=12.0,  # still driving
        timestamp=now - 60,
    )
    assert is_ended_trip_ghost(store, running, rolling_speed_kmh=12.0, now_ts=now) is False


def test_legit_last_bus_not_filtered(store: GTFSStaticStore):
    """The real 23:30 last trip (ends 00:05) running at 23:40 is legitimate —
    NOT filtered, even post-midnight-aware comparison."""
    now = int(datetime(2026, 12, 7, 23, 40, tzinfo=MYT).timestamp())
    last_bus = LiveVehicle(
        vehicle_id="V3",
        license_plate="WVB999",
        trip_id=TRIP_END_2405,
        route_id="30000016",
        lat=3.1284,
        lon=101.6428,
        bearing=180.0,
        speed_raw=18.0,
        timestamp=now - 60,
    )
    assert is_ended_trip_ghost(store, last_bus, rolling_speed_kmh=18.0, now_ts=now) is False
    # Even stationary-but-slow-rolling within 30 min of end is kept
    assert is_ended_trip_ghost(store, last_bus, rolling_speed_kmh=3.0, now_ts=now) is False


def test_post_midnight_ghost_detection(store: GTFSStaticStore):
    """A 00:50 MYT ping from a trip that ended 23:05 (105 min past) is a ghost;
    the comparison treats 00:50 as 24:50 against the 23:05 end."""
    now = int(datetime(2026, 12, 8, 0, 50, tzinfo=MYT).timestamp())
    ghost = LiveVehicle(
        vehicle_id="V4",
        license_plate="VJH4312",
        trip_id=TRIP_END_2305,
        route_id="30000016",
        lat=3.1184,
        lon=101.6542,
        bearing=0.0,
        speed_raw=0.0,
        timestamp=now - 60,
    )
    assert is_ended_trip_ghost(store, ghost, rolling_speed_kmh=None, now_ts=now) is True
    # The same-moment 00:05-ending trip at 00:10 is fine (within 30-min grace)
    early = LiveVehicle(
        vehicle_id="V5",
        license_plate="WVB777",
        trip_id=TRIP_END_2405,
        route_id="30000016",
        lat=3.1284,
        lon=101.6428,
        bearing=0.0,
        speed_raw=0.0,  # stopped at the terminal, but within grace window
        timestamp=now - 60,
    )
    now2 = int(datetime(2026, 12, 8, 0, 10, tzinfo=MYT).timestamp())
    assert is_ended_trip_ghost(store, early, rolling_speed_kmh=None, now_ts=now2) is False


def test_replay_vehicles_never_filtered(store: GTFSStaticStore):
    """Replay buses are exempt from the ghost check by design."""
    now = int(datetime(2026, 12, 7, 23, 40, tzinfo=MYT).timestamp())
    replay = LiveVehicle(
        vehicle_id="REPLAY-30000016-1",
        license_plate="WVB7891",
        trip_id="replay_30000016_1000000306_1",
        route_id="30000016",
        lat=3.1184,
        lon=101.6542,
        bearing=0.0,
        speed_raw=0.0,
        timestamp=now - 60,
        is_replay=True,
    )
    assert is_ended_trip_ghost(store, replay, rolling_speed_kmh=None, now_ts=now) is False


def test_eta_engine_excludes_ghost_from_upcoming_and_map(store: GTFSStaticStore):
    """A ghost vehicle must not appear in upcoming_buses or all_route_vehicles."""
    from backend.db import Database
    from backend.eta_engine import ETAEngine
    from backend.trip_planner import TripPlanner, _fmt_hm  # noqa: F401
    from backend.walking import WalkingService
    from backend.weather import WeatherService

    class DryWeather(WeatherService):
        def get_weather(self, lat, lon, simulate_rain=False):
            return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")

    class FixedWalking(WalkingService):
        def estimate_walk(self, user_lat, user_lon, stop_lat, stop_lon):
            return {
                "distance_m": 300,
                "base_walk_sec": 240,
                "source": "test-fixed",
                "walk_geometry": [[user_lat, user_lon], [stop_lat, stop_lon]],
            }

    now = int(datetime(2026, 12, 7, 23, 40, tzinfo=MYT).timestamp())
    rt = GTFSRealtimeClient()
    # Ghost: trip ended 23:05, now 23:40, stationary, near FCSIT on the loop shape
    ghost = LiveVehicle(
        vehicle_id="V-GHOST",
        license_plate="VGH0001",
        trip_id=TRIP_END_2305,
        route_id="30000016",
        lat=3.12769,
        lon=101.65026,  # FCSIT stop location
        bearing=0.0,
        speed_raw=0.0,
        timestamp=now - 60,
    )
    # Legit last-bus: trip ends 24:05, approaching FCSIT from upstream
    legit = LiveVehicle(
        vehicle_id="V-LEGIT",
        license_plate="WVB9999",
        trip_id=TRIP_END_2405,
        route_id="30000016",
        lat=3.11840,
        lon=101.65427,  # Fakulti Perniagaan, upstream of FCSIT on the loop
        bearing=10.0,
        speed_raw=18.0,
        timestamp=now - 60,
    )
    rt.latest_vehicles = [ghost, legit]
    rt._ping_history = {}  # no rolling speed for the ghost

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db = Database(td + "/t.db")
        engine = ETAEngine(store, rt, DryWeather(), FixedWalking(), db)
        res = engine.evaluate(
            route_id="30000016",
            stop_id="12000802",
            user_lat=3.1282,
            user_lon=101.6512,
            now_ts=now,
        )
        vehicle_ids = [b["vehicle_id"] for b in res["upcoming_buses"]]
        assert "V-GHOST" not in vehicle_ids, "ghost bus must not appear in upcoming_buses"
        map_ids = [v["vehicle_id"] for v in res["all_route_vehicles"]]
        assert "V-GHOST" not in map_ids, "ghost bus must not appear on the map"
        # The legit last bus survives
        assert "V-LEGIT" in vehicle_ids or "V-LEGIT" in map_ids
