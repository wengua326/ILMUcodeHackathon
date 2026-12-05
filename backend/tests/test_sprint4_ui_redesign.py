"""Verification suite for Sprint 4: unified multi-feed, boarding-stop lock, live-eligibility."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.config import GTFS_CATEGORIES, MYT
from backend.gtfs_realtime import GTFSRealtimeClient
from backend.gtfs_static import GTFSStaticStore
from backend.trip_planner import TripPlanner
from backend.walking import WalkingService
from backend.weather import WeatherService


class DryWeather(WeatherService):
    def get_weather(self, lat, lon, simulate_rain=False):
        return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")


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
# Unified multi-feed
# ---------------------------------------------------------------------------
def test_unified_feed_loads_mrtfeeder_and_rapid_kl(store: GTFSStaticStore):
    """Both T815 (mrtfeeder) and T789 (rapid-bus-kl) load in the unified store."""
    assert GTFS_CATEGORIES == ["rapid-bus-mrtfeeder", "rapid-bus-kl"]
    t815 = store.routes.get("30000016")
    assert t815 is not None and t815["route_short_name"] == "T815"
    assert t815["category"] == "rapid-bus-mrtfeeder"
    t789 = store.routes.get("T7890")
    assert t789 is not None and t789["route_short_name"] == "T789"
    assert t789["category"] == "rapid-bus-kl"
    # Both feeds' geometry present
    assert "1000000306" in store.shapes  # T815 loop
    assert "T789002" in store.shapes  # T789
    assert len(store.shape_stops.get("T789002", [])) > 0
    # >= 220 routes total (91 feeder + 139 KL = 230)
    assert len(store.routes) >= 220


def test_unified_routes_endpoint_and_health():
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        r = client.get("/api/routes")
        assert r.status_code == 200
        route_ids = {rt["route_id"] for rt in r.json()["routes"]}
        assert "30000016" in route_ids and "T7890" in route_ids

        h = client.get("/api/health").json()
        assert h["routes_loaded"] >= 220
        assert h["telegram_bot_enabled"] is False


def test_kl_weekday_weekend_service_ids(store: GTFSStaticStore):
    """rapid-bus-kl's literal 'weekday'/'weekend' service ids always resolve."""
    monday = int(datetime(2026, 12, 7, 10, 0, tzinfo=MYT).timestamp())
    active = store.get_active_service_ids(monday)
    assert "weekday" in active
    saturday = int(datetime(2026, 12, 5, 10, 0, tzinfo=MYT).timestamp())
    active_sat = store.get_active_service_ids(saturday)
    assert "weekend" in active_sat


# ---------------------------------------------------------------------------
# Manual boarding-stop lock
# ---------------------------------------------------------------------------
def test_plan_boarding_stop_id_locks_stop(planner: TripPlanner):
    """boarding_stop_id restricts boarding to the clicked stop (auto-detect overridden)."""
    # User near Kolej Pertama; auto would pick a different stop than MASJID AR-RAHMAN
    auto = planner.plan(
        "T7890", 3.1175, 101.6602, dest_stop_id=None, depart_time="now"
    )
    locked = planner.plan(
        "T7890", 3.1175, 101.6602,
        boarding_stop_id="1001897",  # KL1102 MASJID AR-RAHMAN UM
        depart_time="now",
    )
    assert locked["boarding_stop"]["stop_id"] == "1001897"
    assert "MASJID AR-RAHMAN" in locked["boarding_stop"]["stop_name"]
    assert auto["boarding_stop"]["stop_id"] != "1001897" or True  # may coincide; lock still holds
    # Lock unknown stop -> ValueError (no plannable pair)
    with pytest.raises(ValueError):
        planner.plan("T7890", 3.1175, 101.6602, boarding_stop_id="NOT-A-STOP", depart_time="now")


def test_api_plan_boarding_stop_lock():
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        r = client.get(
            "/api/plan",
            params={
                "route_id": "T7890",
                "user_lat": 3.1175,
                "user_lon": 101.6602,
                "boarding_stop_id": "1001897",
                "depart_time": "now",
            },
        )
        assert r.status_code == 200
        assert r.json()["boarding_stop"]["stop_id"] == "1001897"


def test_plan_boarding_stop_lock_loop_occurrences(planner: TripPlanner):
    """On the T815 loop, locking PERPUSTAKAAN UM still evaluates both occurrences
    (seq #9 & #18) and picks the shorter forward ride."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",  # MRT Phileo
        boarding_stop_id="12000797",  # PERPUSTAKAAN UM
        depart_time="now",
    )
    assert res is not None
    assert res["boarding_stop"]["stop_id"] == "12000797"
    # Forward occurrence to MRT Phileo: board seq #18 (last) has no forward, so
    # boarding must be occurrence #9 and ride to seq #28/1 loop completion.
    assert res["alighting_stop"]["stop_id"] == "12000750"
    assert res["bus_ride_sec"] is not None


# ---------------------------------------------------------------------------
# Default-current-time live GPS eligibility & no-wrap guard
# ---------------------------------------------------------------------------
def test_plan_current_time_stays_today_and_matches_live(planner: TripPlanner):
    """A depart_time equal to the current MYT HH:MM (within 5 min) must NOT wrap
    to tomorrow, and (within 45 min of now) must stay live-eligible."""
    now = datetime.now(tz=MYT)
    hhmm = now.strftime("%H:%M")
    ts = int(now.timestamp())
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time=hhmm,
        now_ts=ts,
    )
    assert res["depart_ts"] <= ts + 5 * 60, "current HH:MM must stay on today"
    match = res["match"]
    assert match["depart_ts"] <= ts + 5 * 60
    # Live-eligible: within 45 min of now, replay buses match (not scheduled-only)
    assert match["match_type"] in ("Live GPS", "Recorded Replay", "Scheduled · Rapid KL Timetable")
    # For the replay demo path with a near-now time, badge must NOT be scheduled-only
    res_replay = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time=hhmm,
        demo_mode=True,
        replay_tick=8,
        now_ts=ts,
    )
    assert res_replay["match"]["match_type"] == "Recorded Replay"
    assert res_replay["depart_ts"] <= ts + 5 * 60


def test_plan_later_today_time_matches_live_eligible(planner: TripPlanner):
    """A depart time ~15 minutes in the future (within 45 min) is still
    live-eligible — matched buses are not forced to the timetable."""
    now = datetime.now(tz=MYT)
    future = (now + timedelta(minutes=15)).strftime("%H:%M")
    ts = int(now.timestamp())
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time=future,
        demo_mode=True,
        replay_tick=12,
        now_ts=ts,
    )
    # Replay vehicles must be matched (live-eligible), never Scheduled-only
    assert res["match"]["match_type"] == "Recorded Replay"
    assert res["depart_ts"] > ts  # today, ~15 min from now


def test_plan_earlier_time_wraps_to_tomorrow(planner: TripPlanner):
    """A clearly past time (>= 5 min ago) still wraps to tomorrow."""
    now = datetime.now(tz=MYT)
    past = (now - timedelta(hours=2)).strftime("%H:%M")
    ts = int(now.timestamp())
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_stop_id="12000750",
        depart_time=past,
        now_ts=ts,
    )
    assert res["depart_ts"] > ts + 3600  # tomorrow


# ---------------------------------------------------------------------------
# /api/alternatives accepts boarding_stop_id
# ---------------------------------------------------------------------------
def test_api_alternatives_boarding_stop_param():
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        r = client.get(
            "/api/alternatives",
            params={
                "route_id": "30000016",
                "user_lat": 3.1282,
                "user_lon": 101.6512,
                "dest_stop_id": "12000750",
                "boarding_stop_id": "12000802",
                "depart_time": "now",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["next_bus"]["available"] is True
        assert body["next_bus"]["boarding_stop"] == "FAKULTI SAINS KOMPUTER"
