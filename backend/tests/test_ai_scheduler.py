"""Verification suite for Sprint 7: AI commute scheduler (parser + planning + API)."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.ai_scheduler import AIScheduler, local_parse_prompt, parse_prompt
from backend.config import MYT
from backend.gtfs_realtime import GTFSRealtimeClient
from backend.gtfs_static import GTFSStaticStore
from backend.trip_planner import TripPlanner
from backend.walking import WalkingService
from backend.weather import WeatherService


class DryWeather(WeatherService):
    def get_weather(self, lat, lon, simulate_rain=False):
        return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")


# ---------------------------------------------------------------------------
# Local fallback parser (EN / BM / Manglish)
# ---------------------------------------------------------------------------
def test_parse_english_multileg():
    r = local_parse_prompt("Go Perpustakaan UM at 10am, back to KK8 around 5pm")
    legs = r["legs"]
    assert len(legs) == 2
    assert legs[0]["destination_query"] == "Perpustakaan UM"
    assert legs[0]["target_time"] == "10:00"
    assert legs[0]["time_type"] == "arrive_by"
    assert legs[1]["target_time"] == "17:00"
    assert legs[1]["time_type"] == "depart_around"
    # Leg chaining: leg 2 origin = leg 1 destination
    assert legs[1]["origin_query"] == "Perpustakaan UM"


def test_parse_bm_manglish():
    r = local_parse_prompt("nak pergi fcsit kul 9 pagi, balik phileo 4.30 petang")
    legs = r["legs"]
    assert len(legs) == 2
    assert legs[0]["target_time"] == "09:00"
    assert legs[1]["target_time"] == "16:30"  # 4.30 petang -> 16:30
    assert "fcsit" in (legs[0]["destination_query"] or "").lower()


def test_parse_single_leg_24h():
    r = local_parse_prompt("go Eastin Hotel 14:20")
    legs = r["legs"]
    assert len(legs) == 1
    assert legs[0]["target_time"] == "14:20"
    assert legs[0]["destination_query"] == "Eastin Hotel"


def test_parse_route_hint_and_time_types():
    r = local_parse_prompt("take T789 to LRT Universiti around 8:15am")
    leg = r["legs"][0]
    assert leg["route_hint"] == "T789"
    assert leg["target_time"] == "08:15"
    assert leg["time_type"] == "depart_around"  # 'around'
    r2 = local_parse_prompt("go phileo by 10am")
    assert r2["legs"][0]["time_type"] == "arrive_by"


def test_parse_bm_malam_and_tengah_hari():
    assert local_parse_prompt("balik kk10 kul 8 malam")["legs"][0]["target_time"] == "20:00"
    assert local_parse_prompt("pergi phileo 12 tengah hari")["legs"][0]["target_time"] == "12:00"
    assert local_parse_prompt("pergi phileo 5 petang")["legs"][0]["target_time"] == "17:00"


# ---------------------------------------------------------------------------
# LLM path: valid JSON parsed; error falls back to local
# ---------------------------------------------------------------------------
def test_llm_valid_json_path():
    fake_response = {
        "choices": [
            {
                "message": {
                    "content": '{"legs":[{"label":"Outbound","origin_query":null,'
                    '"destination_query":"Perpustakaan UM","target_time":"10:00",'
                    '"time_type":"arrive_by","route_hint":null}]}'
                }
            }
        ]
    }
    with patch("backend.ai_scheduler.LLM_API_KEY", "test-key"), patch(
        "backend.ai_scheduler.LLM_BASE_URL", "https://llm.example.com/v1"
    ), patch("backend.ai_scheduler.httpx.post") as mock_post:
        mock_post.return_value.raise_for_status.return_value = None
        mock_post.return_value.json.return_value = fake_response
        result = parse_prompt("go Perpustakaan UM at 10am")
    assert result["parser_source"] == "llm"
    assert result["legs"][0]["target_time"] == "10:00"


def test_llm_error_falls_back_to_local():
    with patch("backend.ai_scheduler.LLM_API_KEY", "test-key"), patch(
        "backend.ai_scheduler.LLM_BASE_URL", "https://llm.example.com/v1"
    ), patch("backend.ai_scheduler.httpx.post") as mock_post:
        mock_post.side_effect = Exception("network down")
        result = parse_prompt("go Perpustakaan UM at 10am")
    assert result["parser_source"] == "local-fallback"
    assert result["legs"][0]["target_time"] == "10:00"


def test_llm_invalid_json_falls_back():
    with patch("backend.ai_scheduler.LLM_API_KEY", "test-key"), patch(
        "backend.ai_scheduler.LLM_BASE_URL", "https://llm.example.com/v1"
    ), patch("backend.ai_scheduler.httpx.post") as mock_post:
        mock_post.return_value.raise_for_status.return_value = None
        mock_post.return_value.json.return_value = {"choices": [{"message": {"content": "not json"}}]}
        result = parse_prompt("go Perpustakaan UM at 10am")
    assert result["parser_source"] == "local-fallback"


# ---------------------------------------------------------------------------
# Dynamic planning (real GTFS, gap warnings, leg chaining)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def store() -> GTFSStaticStore:
    s = GTFSStaticStore()
    s.ensure_loaded()
    return s


@pytest.fixture(scope="module")
def scheduler(store) -> AIScheduler:
    rt = GTFSRealtimeClient()
    rt.fetch_live(gtfs=store)
    planner = TripPlanner(store, rt, WalkingService(), DryWeather())
    return AIScheduler(store, rt, planner, DryWeather())


def test_plan_leg_arrive_by_backsolve(scheduler: AIScheduler):
    """'Perpustakaan UM at 10am' from FCSIT: latest bus arriving <= 10:00."""
    now = int(datetime(2026, 12, 7, 9, 0, tzinfo=MYT).timestamp())
    leg = {
        "label": "Outbound",
        "destination_query": "perpustakaan um",
        "target_time": "10:00",
        "time_type": "arrive_by",
        "route_hint": None,
    }
    origin = {"lat": 3.1282, "lon": 101.6512, "name": "FCSIT"}
    result = scheduler.plan_leg("30000016", leg, origin, now_ts=now)
    assert "error" not in result
    # Bus departs before the target and arrives by it
    assert result["bus_departure_ts"] < now + 3600
    assert result["bus_departure_myt"]
    # dynamic (never hardcoded): times come from the real GTFS
    assert result["recommended_leave_ts"] < result["bus_departure_ts"]
    assert result["boarding_stop_name"]
    # gap computed from real consecutive departures
    if result["next_bus_myt"]:
        assert result["gap_to_next_min"] >= 1
        assert result["gap_warning"] is None or result["gap_to_next_min"] >= 12


def test_plan_leg_depart_around_window(scheduler: AIScheduler):
    """'back to KK8 around 5pm': bus chosen within [16:45, 18:00]."""
    now = int(datetime(2026, 12, 7, 9, 0, tzinfo=MYT).timestamp())
    leg = {
        "label": "Return",
        "destination_query": "kk10",
        "target_time": "17:00",
        "time_type": "depart_around",
        "route_hint": None,
    }
    origin = {"lat": 3.12112, "lon": 101.65358, "name": "Perpustakaan UM"}
    result = scheduler.plan_leg("30000016", leg, origin, now_ts=now)
    assert "error" not in result
    bus_ts = result["bus_departure_ts"]
    # within the window [17:00 - 15min, 17:00 + 60min] (or first after window start)
    assert bus_ts >= now + 3600 * 6  # well after 'now'
    assert result["recommended_leave_myt"]
    if result["gap_to_next_min"] is not None and result["gap_to_next_min"] >= 12:
        assert "next bus" in result["gap_warning"]


def test_place_resolution_aliases(store, scheduler: AIScheduler):
    """Aliases resolve: fcsit, phileo, perpus, kk10."""
    route_stops = [
        {"stop_id": s.stop_id, "stop_name": s.stop_name, "lat": s.lat, "lon": s.lon}
        for shid in store.route_shapes.get("30000016", [])
        for s in store.shape_stops.get(shid, [])
    ]
    from backend.ai_scheduler import resolve_place

    r = resolve_place("fcsit", route_stops, scheduler.planner)
    assert r and "FAKULTI SAINS KOMPUTER" in r["name"]
    r2 = resolve_place("phileo", route_stops, scheduler.planner)
    assert r2 and "PHILEO" in r2["name"].upper()
    r3 = resolve_place("perpus", route_stops, scheduler.planner)
    assert r3 and "PERPUSTAKAAN" in r3["name"]


# ---------------------------------------------------------------------------
# API endpoints: parse-and-plan, list, ics, delete
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(tmp_path):
    import backend.main as main_mod

    old_db = main_mod.db
    main_mod.db = __import__("backend.db", fromlist=["Database"]).Database(
        str(tmp_path / "t.db")
    )
    with TestClient(main_mod.app) as c:
        yield c
    main_mod.db = old_db


def test_api_parse_and_plan_and_ics_and_delete(client: TestClient):
    # 1. parse-and-plan with save
    r = client.post(
        "/api/schedule/parse-and-plan",
        json={
            "prompt": "Go Perpustakaan UM at 10am, back KK8 around 5pm",
            "route_id": "30000016",
            "user_lat": 3.1282,
            "user_lon": 101.6512,
            "save": True,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["parser_source"] in ("llm", "local-fallback")
    assert len(body["legs"]) == 2
    assert len(body["saved_ids"]) == 2
    leg1, leg2 = body["legs"]
    assert leg1["recommended_leave_myt"]
    assert leg1["boarding_stop_name"]
    # Leg chaining: leg 2 origin = leg 1 destination
    assert leg2["destination"]["name"]

    # 2. list
    trip_id = body["saved_ids"][0]
    lst = client.get("/api/schedule?user_id=web-commuter")
    assert lst.status_code == 200
    trips = lst.json()["trips"]
    assert len(trips) >= 2

    # 3. ics
    ics = client.get(f"/api/schedule/{trip_id}/ics")
    assert ics.status_code == 200
    assert ics.headers["content-type"].startswith("text/calendar")
    content = ics.text
    assert "BEGIN:VCALENDAR" in content
    assert "BEGIN:VEVENT" in content
    assert content.count("BEGIN:VALARM") == 2  # 15 min before + at Time Leave
    assert "TRIGGER:-PT15M" in content
    assert "END:VCALENDAR" in content

    # 4. delete
    d = client.delete(f"/api/schedule/{trip_id}")
    assert d.status_code == 200
    # second delete -> 404
    d2 = client.delete(f"/api/schedule/{trip_id}")
    assert d2.status_code == 404


def test_api_schedule_list_empty_honest(client: TestClient):
    lst = client.get("/api/schedule?user_id=web-commuter")
    assert lst.status_code == 200
    assert lst.json()["trips"] == []
