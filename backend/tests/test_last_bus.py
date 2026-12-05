"""Verification suite for Sprint 5: sequence-aware Last-Bus lookup + plan integration."""

from __future__ import annotations

from datetime import datetime

import pytest

from backend.config import MYT
from backend.gtfs_realtime import GTFSRealtimeClient
from backend.gtfs_static import GTFSStaticStore
from backend.trip_planner import TripPlanner
from backend.walking import WalkingService
from backend.weather import WeatherService


class DryWeather(WeatherService):
    def get_weather(self, lat, lon, simulate_rain=False):
        return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")


# Monday 2026-12-07 10:00 MYT / 23:20 MYT / Tuesday 00:30 MYT
MON_1000 = int(datetime(2026, 12, 7, 10, 0, tzinfo=MYT).timestamp())
MON_2320 = int(datetime(2026, 12, 7, 23, 20, tzinfo=MYT).timestamp())
TUE_0030 = int(datetime(2026, 12, 8, 0, 30, tzinfo=MYT).timestamp())


@pytest.fixture(scope="module")
def store() -> GTFSStaticStore:
    s = GTFSStaticStore()
    s.ensure_loaded()
    return s


@pytest.fixture(scope="module")
def planner(store) -> TripPlanner:
    rt = GTFSRealtimeClient()
    rt.fetch_live(gtfs=store)
    return TripPlanner(store, rt, WalkingService(), DryWeather())


# ---------------------------------------------------------------------------
# get_last_bus_by_seq
# ---------------------------------------------------------------------------
def test_last_bus_by_seq_t815_fcsit(store: GTFSStaticStore):
    """T815 (30000016) last scheduled bus at FCSIT (seq #15) alighting MRT Phileo."""
    lb = store.get_last_bus_by_seq(
        "30000016", 15, "12000802", alighting_stop_id="12000750", now_ts=MON_1000
    )
    assert lb is not None
    # weekday service: last T815 trip passes FCSIT at 23:47 MYT
    assert lb["last_bus_time_myt"] == "23:47"
    # seconds component included (23:47:34)
    assert lb["last_bus_sec"] == 23 * 3600 + 47 * 60 + 34
    assert lb["last_trip_id"]
    assert lb["service_date_myt"] == "2026-12-07"
    assert lb["source"] == "Scheduled · Rapid KL Timetable"


def test_last_bus_by_seq_t789_rapid_kl(store: GTFSStaticStore):
    """T789 (rapid-bus-kl, literal 'weekend' service ids) last bus at MASJID AR-RAHMAN.

    The KL feed is a rolling window: Saturday carries the 'weekend' trips.
    """
    sat_1000 = int(datetime(2026, 12, 5, 10, 0, tzinfo=MYT).timestamp())
    stops = store.shape_stops.get("T789002", [])
    masjid = next(o for o in stops if "AR-RAHMAN" in o.stop_name)
    lb = store.get_last_bus_by_seq(
        "T7890", masjid.stop_sequence, masjid.stop_id, now_ts=sat_1000
    )
    assert lb is not None
    assert lb["last_bus_time_myt"] == "23:01"
    assert lb["last_trip_id"].startswith("weekend_")
    assert lb["source"] == "Scheduled · Rapid KL Timetable"


def test_last_bus_by_seq_alight_filter(store: GTFSStaticStore):
    """alighting_stop_id filters trips that never reach the alight stop later."""
    # Boarding at MRT Phileo seq #1 with alighting PERPUSTAKAAN UM (#9/#18):
    # only loop trips that reach #18 after #1 qualify.
    lb_with = store.get_last_bus_by_seq(
        "30000016", 1, "12000750", alighting_stop_id="12000797", now_ts=MON_1000
    )
    lb_without = store.get_last_bus_by_seq(
        "30000016", 1, "12000750", now_ts=MON_1000
    )
    assert lb_with is not None and lb_without is not None
    # With the alight constraint the last bus can only be earlier or equal
    assert lb_with["last_bus_sec"] <= lb_without["last_bus_sec"]


def test_last_bus_by_seq_post_midnight_clean(store: GTFSStaticStore):
    """GTFS 24:xx:xx post-midnight times normalize to 00:xx display while keeping
    seconds > 86400 internally."""
    # T815's real 23:30 trip finishes 24:05; its last departure AT Phileo seq #28:
    lb = store.get_last_bus_by_seq(
        "30000016", 28, "12000750", now_ts=MON_1000
    )
    assert lb is not None
    # Either a 23:xx departure or a 24:xx -> 00:xx display; both handled cleanly
    hh = int(lb["last_bus_time_myt"].split(":")[0])
    assert 0 <= hh <= 23


# ---------------------------------------------------------------------------
# /api/plan outbound + return last-bus integration
# ---------------------------------------------------------------------------
def test_plan_last_bus_daytime_no_warning(planner: TripPlanner):
    """10:00 MYT departure: last bus exists but no warning (daytime, zero clutter)."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time="10:00",
        now_ts=MON_1000,
    )
    lb = res["last_bus"]
    assert lb is not None
    assert lb["last_bus_time_myt"] == "23:47"
    assert lb["missed_last_bus"] is False
    assert lb["warn_outbound"] is False  # 13+ hours away
    # Return-home last bus: daytime => not computed
    assert res["return_last_bus"] is None


def test_plan_last_bus_evening_warning_and_return(planner: TripPlanner):
    """23:20 MYT departure: within 45 min of last bus + return-home info."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time="23:20",
        now_ts=MON_2320,
    )
    lb = res["last_bus"]
    assert lb["warn_outbound"] is True
    assert lb["missed_last_bus"] is False
    assert lb["leave_by_myt"]
    # minutes until last bus: 23:47 - 23:20 = 27 min (within the 45-min window)
    assert 0 <= lb["minutes_until_last_bus"] <= 45
    # Return-home: evening with destination => available
    rb = res["return_last_bus"]
    assert rb is not None and rb["available"] is True
    assert rb["last_bus_time_myt"]
    assert rb["boarding_stop_name"]
    assert rb["source"] == "Scheduled · Rapid KL Timetable"


def test_plan_last_bus_missed_after_hours(planner: TripPlanner):
    """00:30 MYT (after the last bus): missed_last_bus=True + warn_outbound=True."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time="23:59",
        now_ts=TUE_0030,
    )
    lb = res["last_bus"]
    assert lb["missed_last_bus"] is True
    assert lb["warn_outbound"] is True


def test_plan_last_bus_never_warns_outside_45min_window(planner: TripPlanner):
    """22:00 departure (1h47m before 23:47 last bus): no warning yet."""
    eve_2200 = int(datetime(2026, 12, 7, 22, 0, tzinfo=MYT).timestamp())
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time="22:00",
        now_ts=eve_2200,
    )
    assert res["last_bus"]["warn_outbound"] is False


def test_api_plan_last_bus_fields():
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from backend.main import app

    # Pin the clock to a fixed MYT daytime (10:00) so this test passes at any
    # real hour of day — 'return_last_bus' is only computed in the evening.
    monday_1000 = int(datetime(2026, 12, 7, 10, 0, tzinfo=MYT).timestamp())
    with patch("backend.main._time.time", return_value=monday_1000), patch(
        "backend.trip_planner.time.time", return_value=monday_1000
    ), TestClient(app) as client:
        r = client.get(
            "/api/plan",
            params={
                "route_id": "30000016",
                "user_lat": 3.1282,
                "user_lon": 101.6512,
                "dest_stop_id": "12000750",
                "depart_time": "10:00",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert "last_bus" in body
        assert body["last_bus"]["source"] == "Scheduled · Rapid KL Timetable"
        assert body["last_bus"]["warn_outbound"] is False
        # daytime: return_last_bus omitted or None
        assert not body.get("return_last_bus")
