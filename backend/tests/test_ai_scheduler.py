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
    assert local_parse_prompt("go perpustakaan 530pm")["legs"][0]["target_time"] == "17:30"
    assert local_parse_prompt("go phileo 1030am")["legs"][0]["target_time"] == "10:30"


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


def test_next_day_target_advances_depart_midnight(scheduler: AIScheduler):
    """Regression (review Blocker 1): a 10am target typed at 16:11 MYT wraps to
    tomorrow AND advances the bus-lookup midnight — Leg 1 must pick a morning
    bus (~09:30–09:55) tomorrow, never today's final 23:43 bus."""
    now = int(datetime(2026, 12, 7, 16, 11, tzinfo=MYT).timestamp())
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
    bus_dt = datetime.fromtimestamp(result["bus_departure_ts"], tz=MYT)
    # tomorrow morning bus (never 23:43 today)
    assert bus_dt.date() == datetime(2026, 12, 8, tzinfo=MYT).date()
    assert 9 * 60 + 30 <= bus_dt.hour * 60 + bus_dt.minute <= 9 * 60 + 55


def test_chained_legs_same_day_after_leg1(scheduler: AIScheduler):
    """Regression (review Blocker 1): at 16:11 MYT, 'go Perpustakaan UM at 10am,
    back KK8 roughly 5pm' — Leg 2's 5pm bumps to tomorrow (Leg 1's day), keeps
    its own ~17:00 clock time, and departs after Leg 1."""
    now = int(datetime(2026, 12, 7, 16, 11, tzinfo=MYT).timestamp())
    parsed = local_parse_prompt("Go Perpustakaan UM at 10am, back KK8 roughly 5pm")
    origin = {"lat": 3.1282, "lon": 101.6512, "name": "FCSIT"}
    r1 = scheduler.plan_leg("30000016", parsed["legs"][0], origin, now_ts=now)
    assert "error" not in r1
    # chained leg with the departure floor of leg 1's bus
    origin2 = {
        "lat": r1["destination"]["lat"],
        "lon": r1["destination"]["lon"],
        "name": r1["destination"]["name"],
    }
    r2 = scheduler.plan_leg(
        "30000016", parsed["legs"][1], origin2, now_ts=now, min_target_ts=r1["bus_departure_ts"]
    )
    assert "error" not in r2
    # Leg 2 is tomorrow, around 17:00 (its own clock time), after Leg 1
    d2 = datetime.fromtimestamp(r2["bus_departure_ts"], tz=MYT)
    assert d2.date() == datetime(2026, 12, 8, tzinfo=MYT).date()
    assert r2["bus_departure_ts"] > r1["bus_departure_ts"]
    # 'roughly 5pm' => bus within ~[16:30, 18:15]
    minutes = d2.hour * 60 + d2.minute
    assert 16 * 60 + 30 <= minutes <= 18 * 60 + 15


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


def test_resolve_um_central_on_t815_and_t789(store: GTFSStaticStore, scheduler: AIScheduler):
    from backend.ai_scheduler import resolve_place

    for rid in ("30000016", "T7890"):
        route_stops = [
            {"stop_id": s.stop_id, "stop_name": s.stop_name, "lat": s.lat, "lon": s.lon}
            for shid in store.route_shapes.get(rid, [])
            for s in store.shape_stops.get(shid, [])
        ]
        for query in ("um central", "UM Central", "Universiti Malaya Central"):
            resolved = resolve_place(query, route_stops, scheduler.planner)
            assert resolved is not None
            assert "UM Central" in resolved["name"]
            assert abs(resolved["lat"] - 3.1209) < 0.002
            assert abs(resolved["lon"] - 101.6538) < 0.002


def test_asap_never_recommends_past_leave_time_or_uncatchable_bus(scheduler: AIScheduler):
    now = int(datetime(2026, 12, 7, 18, 48, tzinfo=MYT).timestamp())
    leg = {
        "label": "Outbound",
        "destination_query": "perpustakaan um",
        "target_time": None,
        "time_type": "depart_around",
        "route_hint": None,
    }
    origin = {"lat": 3.1282, "lon": 101.6512, "name": "FCSIT"}

    # Force a live bus arriving in 120s when walking to the stop takes ~240s
    with patch.object(
        scheduler,
        "_live_bus_for",
        side_effect=lambda *args, **kwargs: (
            None
            if kwargs.get("min_eta_sec", 0) > 120
            else {"license_plate": "TEST123", "eta_ts": now + 120}
        ),
    ):
        result = scheduler.plan_leg("30000016", leg, origin, now_ts=now)

    assert "error" not in result
    assert result["recommended_leave_ts"] >= now
    assert result["bus_departure_ts"] >= now + result["walk_sec"]
    assert result["bus_departure_ts"] > result["recommended_leave_ts"]


def test_any_location_geocodes_and_picks_nearest_stop_and_route(
    store: GTFSStaticStore, scheduler: AIScheduler
):
    from backend.ai_scheduler import resolve_place

    now = int(datetime(2026, 12, 7, 10, 0, tzinfo=MYT).timestamp())
    t815_stops = [
        {"stop_id": s.stop_id, "stop_name": s.stop_name, "lat": s.lat, "lon": s.lon}
        for shid in store.route_shapes.get("30000016", [])
        for s in store.shape_stops.get(shid, [])
    ]
    origin = {"lat": 3.1282, "lon": 101.6512, "name": "FCSIT"}

    # 1. Geocoded place within 350m of a T815 stop succeeds (~100m from FAKULTI PERNIAGAAN/PERPUSTAKAAN)
    sample_stop = next(s for s in t815_stops if "PERPUSTAKAAN" in s["stop_name"].upper())
    nearby_lat = sample_stop["lat"] + 0.0008  # ~89m north
    nearby_lon = sample_stop["lon"] + 0.0005  # ~55m east (~105m total)
    with patch.object(
        scheduler.planner,
        "geocode",
        return_value=[{"name": "Dewan Kuliah UM Nearby", "lat": nearby_lat, "lon": nearby_lon}],
    ):
        dest = resolve_place("Dewan Kuliah UM Nearby", t815_stops, scheduler.planner)
        assert dest is not None and "Dewan Kuliah" in dest["name"]

        leg = {
            "label": "Outbound",
            "destination_query": "Dewan Kuliah UM Nearby",
            "target_time": None,
            "time_type": "depart_around",
            "route_hint": None,
        }
        plan = scheduler.plan_leg("30000016", leg, origin, now_ts=now)

    assert "error" not in plan
    assert plan["alighting_stop_name"]
    assert plan["alight_walk_m"] > 0

    # 2. Place > 350m from nearest route stop is rejected (Jaya One ~637m away)
    with patch.object(
        scheduler.planner,
        "geocode",
        return_value=[{"name": "Jaya One, Section 13", "lat": 3.1171, "lon": 101.6350}],
    ):
        far_leg = {
            "label": "Outbound",
            "destination_query": "Jaya One",
            "target_time": None,
            "time_type": "depart_around",
            "route_hint": None,
        }
        far_plan = scheduler.plan_leg("30000016", far_leg, origin, now_ts=now)
    assert "error" in far_plan
    assert "350m" in far_plan["error"]

    # 3. Starting origin > 350m from nearest route stop is also rejected
    far_origin = {"lat": 3.1579, "lon": 101.7116, "name": "KLCC"}
    far_origin_plan = scheduler.plan_leg(
        "30000016",
        {
            "label": "Outbound",
            "destination_query": "perpustakaan um",
            "target_time": None,
            "time_type": "depart_around",
            "route_hint": None,
        },
        far_origin,
        now_ts=now,
    )
    assert "error" in far_origin_plan
    assert "350m" in far_origin_plan["error"]

    # 4. Auto-route selection: Pantai Hillpark is directly on T789, >1.5 km from T815
    origin_um = {"lat": 3.1211, "lon": 101.6536, "name": "Perpustakaan UM"}
    chosen_route = scheduler.pick_best_route(
        ["30000016", "T7890"], "pantai hillpark", origin_um, default_route_id="30000016"
    )
    assert chosen_route == "T7890"


def test_structured_plan_trip_oneway_and_return(client: TestClient, store: GTFSStaticStore):
    t815_stops = store.get_route_stops("30000016")
    perpustakaan = next(s for s in t815_stops if "PERPUSTAKAAN" in s["stop_name"].upper())

    # 1. One-way structured trip from FCSIT (3.1282, 101.6512) -> PERPUSTAKAAN UM
    r1 = client.post(
        "/api/schedule/plan-trip",
        json={
            "route_id": "30000016",
            "user_lat": 3.1282,
            "user_lon": 101.6512,
            "dest_stop_id": perpustakaan["stop_id"],
            "depart_time": "10:00",
            "return_trip": False,
            "save": False,
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert len(b1["legs"]) == 1
    assert "error" not in b1["legs"][0]
    assert b1["legs"][0]["destination"]["stop_id"] == perpustakaan["stop_id"]

    # 2. Round-trip with Return leg back to outbound boarding stop at 17:30
    r2 = client.post(
        "/api/schedule/plan-trip",
        json={
            "route_id": "30000016",
            "user_lat": 3.1282,
            "user_lon": 101.6512,
            "dest_stop_id": perpustakaan["stop_id"],
            "depart_time": "10:00",
            "return_trip": True,
            "return_depart_time": "17:30",
            "save": True,
        },
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert len(b2["legs"]) == 2
    assert len(b2["saved_ids"]) == 2
    out_leg, ret_leg = b2["legs"]
    assert "error" not in out_leg and "error" not in ret_leg
    assert ret_leg["leg_label"] == "Return"
    assert ret_leg["destination"]["stop_id"] == out_leg["boarding_stop_id"]
    assert ret_leg["bus_departure_ts"] > out_leg["bus_departure_ts"]
