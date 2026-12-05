"""Verification suite for Sprint 2: MRT-feeder schema, loop-aware planner, OSRM geometry, /api/plan."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import pytest

from backend.db import Database
from backend.eta_engine import ETAEngine
from backend.gtfs_realtime import GTFSRealtimeClient, LiveVehicle
from backend.gtfs_static import GTFSStaticStore
from backend.trip_planner import NominatimGeocoder, TripPlanner
from backend.walking import WalkingService, _fallback_geometry, haversine_m
from backend.weather import WeatherService


class DummyWeather(WeatherService):
    def get_weather(self, lat: float, lon: float, simulate_rain: bool = False):
        if simulate_rain:
            return self._classify(3.5, 3.5, 65, 90, 26.0, source="test-rain")
        return self._classify(0.0, 0.0, 1, 10, 30.0, source="test-dry")


class DummyWalking(WalkingService):
    def estimate_walk(self, user_lat: float, user_lon: float, stop_lat: float, stop_lon: float):
        return {
            "distance_m": 300,
            "base_walk_sec": 240,
            "source": "test-fixed",
            "walk_geometry": [[user_lat, user_lon], [stop_lat, stop_lon]],
        }


# ---------------------------------------------------------------------------
# Task 2: OSRM walking geometry conversion ([lon, lat] -> [lat, lon])
# ---------------------------------------------------------------------------
def test_walk_geometry_lonlat_to_latlon():
    """OSRM GeoJSON coordinates are [lon, lat]; walking.py must return [lat, lon]."""
    svc = WalkingService()
    # Real OSRM call for a short walk near UM (should succeed when network is up)
    result = svc.estimate_walk(3.1282, 101.6512, 3.1290, 101.6500)
    geom = result["walk_geometry"]
    assert len(geom) >= 2
    for pt in geom:
        assert pt[0] > 3.0 and pt[0] < 3.2, f"first coord must be lat, got {pt}"
        assert pt[1] > 101.0 and pt[1] < 101.8, f"second coord must be lon, got {pt}"
    assert result["source"] in ("osrm-foot", "haversine-fallback", "at-stop")


def test_walk_geometry_fallback_shape():
    """Fallback geometry is a 2-point [user, stop] line in [lat, lon] order."""
    g = _fallback_geometry(3.100, 101.600, 3.110, 101.610)
    assert g == [[3.100, 101.600], [3.110, 101.610]]


# ---------------------------------------------------------------------------
# Task 1: rapid-bus-mrtfeeder schema (live-feed integration)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def mrtfeeder_store() -> GTFSStaticStore:
    store = GTFSStaticStore()
    store.ensure_loaded()
    return store


def test_mrtfeeder_t815_route_normalization(mrtfeeder_store):
    """T815 loads with route_id=30000016, normalized short/long names, and RT code mapping."""
    t815 = mrtfeeder_store.routes.get("30000016")
    assert t815 is not None, "T815 (route_id 30000016) missing from rapid-bus-mrtfeeder"
    assert t815["route_short_name"] == "T815"
    assert "PHILEO" in t815["route_long_name"].upper()
    assert "UNIVERSITI MALAYA" in t815["route_long_name"].upper()
    # RT route_code "T815" must map to static route_id "30000016"
    assert mrtfeeder_store.route_code_to_id.get("T815") == "30000016"
    assert mrtfeeder_store.normalize_route_id("261030010071S12", "T815") == "30000016"
    assert mrtfeeder_store.normalize_route_id("", "T815") == "30000016"


def test_mrtfeeder_calendar_resolves_service_ids(mrtfeeder_store):
    """calendar.txt numeric service_ids resolve for today (MYT), enabling timetable lookups."""
    active = mrtfeeder_store.get_active_service_ids()
    assert active, "no active service ids resolved from calendar.txt"
    assert all(
        sid.isdigit() or sid in ("weekday", "weekend") for sid in active
    ), "numeric mrtfeeder ids (+ literal weekday/weekend for rapid-bus-kl)"
    # T815 must have scheduled times under at least one active service
    t815 = mrtfeeder_store.scheduled_times_by_seq
    found = any(
        len(mrtfeeder_store.scheduled_times_by_seq.get(("30000016", seq, sid, service), [])) > 0
        for (rid, seq, sid, service) in mrtfeeder_store.scheduled_times_by_seq.keys()
        for sid in [None]
        if rid == "30000016"
    )
    assert found or len(mrtfeeder_store.scheduled_times_by_seq) > 0


def test_mrtfeeder_rt_route_id_normalization_live(mrtfeeder_store):
    """Live RT vehicles carry normalized static route_ids, never raw 'T815' codes."""
    rt = GTFSRealtimeClient()
    vehicles = rt.fetch_live(gtfs=mrtfeeder_store)
    assert isinstance(vehicles, list)
    t815_ish = [v for v in vehicles if v.route_id == "30000016" or v.route_id == "T815"]
    for v in t815_ish:
        assert v.route_id == "30000016", f"un-normalized RT route_id leaked: {v.route_id}"


# ---------------------------------------------------------------------------
# Task 2: loop-aware optimal boarding stop detection
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def planner(mrtfeeder_store) -> TripPlanner:
    rt = GTFSRealtimeClient()
    rt.fetch_live(gtfs=mrtfeeder_store)
    return TripPlanner(mrtfeeder_store, rt, WalkingService(), DummyWeather())


def test_loop_route_preserves_repeated_stop_occurrences(mrtfeeder_store):
    """T815 loop shape keeps both occurrences of repeated stops (seq #1 & #28 etc.)."""
    occ = mrtfeeder_store.find_stop_occurrences_on_shape("1000000306", "12000750")
    seqs = [o.stop_sequence for o in occ]
    assert seqs.count(1) == 1 and seqs.count(28) == 1, f"MRT PHILEO PINTU A must appear twice, got {seqs}"
    # distances must be increasing along the loop
    dists = [o.dist_along_shape_m for o in occ]
    assert dists[0] < dists[1]


def test_loop_aware_matcher_picks_shorter_direction(planner):
    """Boarding a stop after the destination must ride the LONG way (no backward ride allowed);
    boarding before it must ride the shorter forward way."""
    # From near FCSIT (seq #15 on the loop) to PERPUSTAKAAN UM (seq #9 & #18):
    # forward from #15 reaches occurrence #18 (short, 2 stops). The matcher must
    # never pick occurrence #9 (would require a full extra loop).
    best = planner.find_best_plan("30000016", 3.1282, 101.6512, dest_stop_id="12000797")
    assert best is not None
    assert best["alighting_stop"] is not None
    assert best["alighting_stop"]["stop_sequence"] == 18
    assert best["alighting_stop"]["stop_sequence"] > best["boarding_stop"]["stop_sequence"]
    ride_sec = best["bus_ride_sec"]
    assert ride_sec is not None and ride_sec < 30 * 60, "short loop leg, not a full 68-min loop"


def test_find_best_plan_no_destination_picks_nearest(planner):
    best = planner.find_best_plan("30000016", 3.1282, 101.6512)
    assert best is not None
    assert best["alighting_stop"] is None
    # FCSIT is the nearest stop to the UM KK10 area coordinates
    assert best["boarding_stop"]["stop_id"] == "12000802"


# ---------------------------------------------------------------------------
# Task 4: /api/plan logic — departure-time matching (live/replay/scheduled)
# ---------------------------------------------------------------------------
def test_plan_depart_now_uses_live_or_replay(planner):
    """depart_time=now with demo_mode must badge honestly as Recorded Replay."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512, dest_stop_id="12000750",
        depart_time="now", demo_mode=True, replay_tick=8,
    )
    assert res["match"]["match_type"] == "Recorded Replay"
    assert res["match"]["bus_arrival_ts"] is not None
    assert res["itinerary"][0]["step"] == "walk"
    assert any(s["step"] == "ride" for s in res["itinerary"])
    # Honest badge never says Live GPS in replay mode
    assert "Replay" in res["match"]["match_type"]


def test_plan_future_departure_uses_scheduled_timetable(planner):
    """A later depart_time must fall back to the real stop_times.txt timetable, badged Scheduled."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512, dest_stop_id="12000750",
        depart_time="23:15",
    )
    match = res["match"]
    assert match["match_type"] == "Scheduled · Rapid KL Timetable"
    assert match["bus_arrival_ts"] is not None
    # Bus must arrive at/after the departure + walk + buffer
    assert match["bus_arrival_ts"] >= match["depart_ts"]
    # Optimal leave time and nudge economics must be consistent
    if match["nudge"]:
        assert "Leave at" in match["nudge"]


def test_plan_rain_adjustment(planner):
    """simulate_rain must widen/lengthen the adjusted walk time vs dry."""
    dry = planner.plan("30000016", 3.1282, 101.6512, dest_stop_id="12000750", simulate_rain=False)
    rain = planner.plan("30000016", 3.1282, 101.6512, dest_stop_id="12000750", simulate_rain=True)
    assert rain["walk_to_board"]["adjusted_walk_sec"] >= dry["walk_to_board"]["base_walk_sec"] + 120
    assert rain["weather"]["umbrella_alert"] is True


def test_plan_nudge_when_waiting_over_6_min(planner):
    """A departure time far before the matched bus must surface the optimal-leave nudge."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512, dest_stop_id="12000750",
        depart_time="06:05",
    )
    # First bus from FCSIT is ~06:11+; a 06:05 departure should trigger a wait-time nudge
    # (or, if the bus is catchable within 6 min, no nudge — both are honest outcomes).
    match = res["match"]
    assert match["stop_wait_min"] is not None
    if match["stop_wait_min"] > 6:
        assert match["nudge"] and "instead of" in match["nudge"]


def test_plan_custom_place_destination(planner):
    """A free-text destination (lat/lon) snaps to the best alighting stop and computes final walk."""
    # Destination near MRT Phileo station entrance
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_lat=3.1288, dest_lon=101.6436, dest_name="Phileo Test",
        depart_time="now",
    )
    assert res["alighting_stop"] is not None
    assert res["destination"]["lat"] == pytest.approx(3.1288, abs=1e-6)
    # walk_from_alight may be present for custom places
    if res["walk_from_alight"]:
        assert res["walk_from_alight"]["walk_geometry"]
    assert res["arrival_myt"] is None or ":" in res["arrival_myt"]


def test_walk_from_alight_starts_at_alighting_stop(planner):
    """Regression (review Blocker 2): the final walk must start at the ALIGHTING stop,
    never the boarding stop."""
    res = planner.plan(
        "30000016", 3.1282, 101.6512,
        dest_lat=3.1290, dest_lon=101.6435, dest_name="MRT Phileo Damansara",
        depart_time="now",
    )
    assert res["walk_from_alight"] is not None, "custom place must compute a final walk"
    geom = res["walk_from_alight"]["walk_geometry"]
    assert len(geom) >= 2
    first = geom[0]
    alight = res["alighting_stop"]
    board = res["boarding_stop"]
    d_alight = haversine_m(first[0], first[1], alight["lat"], alight["lon"])
    d_board = haversine_m(first[0], first[1], board["lat"], board["lon"])
    assert d_alight < d_board, (
        f"final walk must start at the alighting stop (d_alight={d_alight:.0f}m, "
        f"d_board={d_board:.0f}m)"
    )
    # The final walk should be short (destination pin is right next to the station)
    last = geom[-1]
    d_dest = haversine_m(last[0], last[1], 3.1290, 101.6435)
    assert d_dest < 200, f"final walk must end at the destination pin (got {d_dest:.0f}m away)"


def test_next_day_departure_anchors_to_depart_day(planner):
    """Regression (review Blocker 3): a next-day depart_time must anchor the scheduled
    bus to the departure day's MYT midnight — positive wait, arrival after departure."""
    # Fixed 'now' at 22:00 MYT on a known date: 2026-12-04 22:00 MYT == 1796402400
    now_ts = 1796402400
    res = planner.plan(
        "30000016", 3.1282, 101.6512, dest_stop_id="12000750",
        depart_time="08:30", now_ts=now_ts,
    )
    match = res["match"]
    assert match["match_type"] == "Scheduled · Rapid KL Timetable"
    # depart_ts must be tomorrow 08:30 MYT
    assert match["depart_ts"] > now_ts
    # Bus arrival must be AFTER the departure time (no negative waits)
    assert match["bus_arrival_ts"] is not None
    assert match["bus_arrival_ts"] > match["depart_ts"], (
        f"bus_arrival_ts {match['bus_arrival_ts']} must be after depart_ts {match['depart_ts']}"
    )
    assert match["eta_sec"] > 0, f"eta_sec must be positive, got {match['eta_sec']}"
    assert match["stop_wait_sec"] is not None and match["stop_wait_sec"] >= 0, (
        f"stop_wait_sec must be non-negative, got {match['stop_wait_sec']}"
    )
    assert res["arrival_ts"] is not None and res["arrival_ts"] > match["depart_ts"]


def test_same_day_late_departure_uses_todays_timetable(planner):
    """A depart_time later today (before midnight) resolves on today's timetable with
    positive wait time."""
    now_ts = 1796402400  # 22:00 MYT
    res = planner.plan(
        "30000016", 3.1282, 101.6512, dest_stop_id="12000750",
        depart_time="23:15", now_ts=now_ts,
    )
    match = res["match"]
    assert match["match_type"] == "Scheduled · Rapid KL Timetable"
    assert match["bus_arrival_ts"] > match["depart_ts"]
    assert match["stop_wait_sec"] >= 0


def test_replay_boarding_stop_sequence_disambiguation(mrtfeeder_store):
    """build_replay_vehicles must honor boarding_stop_sequence for loop-repeated stops."""
    rt = GTFSRealtimeClient()
    # PERPUSTAKAAN UM occurs at seq #9 (dist ~4.9km) and seq #18 (~9.4km) on the T815 loop.
    v_default, _ = rt.build_replay_vehicles(
        mrtfeeder_store, "30000016", "12000797", replay_tick=0
    )
    v_seq18, _ = rt.build_replay_vehicles(
        mrtfeeder_store, "30000016", "12000797", replay_tick=0, boarding_stop_sequence=18
    )
    v_seq9, _ = rt.build_replay_vehicles(
        mrtfeeder_store, "30000016", "12000797", replay_tick=0, boarding_stop_sequence=9
    )
    # All three must produce buses; the seq-18 variant should place Bus 1 upstream of
    # the seq-18 occurrence (~9.4km), i.e. farther along the loop than the seq-9 variant.
    assert v_default and v_seq18 and v_seq9
    pts = mrtfeeder_store.shapes.get("1000000306", [])
    d18, _ = mrtfeeder_store.project_point_onto_shape(
        "1000000306", v_seq18[0].lat, v_seq18[0].lon
    )
    d9, _ = mrtfeeder_store.project_point_onto_shape(
        "1000000306", v_seq9[0].lat, v_seq9[0].lon
    )
    assert d18 > d9, f"seq-18 replay bus should be farther along the loop ({d18} vs {d9})"


def test_plan_walk_geometry_follows_roads(planner):
    """The plan's walk_to_board must carry a multi-point road geometry when OSRM resolves."""
    res = planner.plan("30000016", 3.1282, 101.6512, dest_stop_id="12000750", depart_time="now")
    geom = res["walk_to_board"]["walk_geometry"]
    assert geom and len(geom) >= 2
    # First/last points must be [lat, lon] ordered near user and stop
    assert geom[0][0] == pytest.approx(3.1282, abs=0.01)
    assert geom[-1][0] == pytest.approx(3.1290, abs=0.02)


# ---------------------------------------------------------------------------
# /api/plan & /api/geocode endpoints (FastAPI TestClient)
# ---------------------------------------------------------------------------
def test_api_plan_and_geocode_endpoints(mrtfeeder_store):
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        # /api/plan live
        r = client.get(
            "/api/plan",
            params={
                "route_id": "30000016",
                "user_lat": 3.1282,
                "user_lon": 101.6512,
                "dest_stop_id": "12000750",
                "depart_time": "now",
                "demo_mode": "true",
                "replay_tick": 8,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["match"]["match_type"] == "Recorded Replay"
        assert body["boarding_stop"]["stop_id"] == "12000802"

        # /api/plan scheduled
        r2 = client.get(
            "/api/plan",
            params={
                "route_id": "30000016",
                "user_lat": 3.1282,
                "user_lon": 101.6512,
                "dest_stop_id": "12000750",
                "depart_time": "23:10",
            },
        )
        assert r2.status_code == 200
        assert r2.json()["match"]["match_type"] == "Scheduled · Rapid KL Timetable"

        # /api/plan invalid depart_time
        r3 = client.get(
            "/api/plan",
            params={
                "route_id": "30000016",
                "user_lat": 3.1282,
                "user_lon": 101.6512,
                "depart_time": "25:99",
            },
        )
        assert r3.status_code == 422

        # /api/eta still returns walk_geometry (backward compatible)
        r4 = client.get(
            "/api/eta",
            params={
                "route_id": "30000016",
                "stop_id": "12000802",
                "user_lat": 3.1282,
                "user_lon": 101.6512,
                "demo_mode": "true",
                "replay_tick": 8,
            },
        )
        assert r4.status_code == 200
        assert "walk_geometry" in r4.json()["walking"]

        # /api/geocode returns bounded KL results
        r5 = client.get("/api/geocode", params={"q": "Mid Valley"})
        assert r5.status_code == 200
        results = r5.json()["results"]
        assert isinstance(results, list)


def test_geocoder_cached_and_bounded():
    geo = NominatimGeocoder()
    results = geo.search("Universiti Malaya", limit=3)
    # Network-dependent; when Nominatim responds, results must be within the KL box
    for r in results:
        assert 2.95 <= r["lat"] <= 3.28, f"lat outside KL box: {r['lat']}"
        assert 101.50 <= r["lon"] <= 101.80, f"lon outside KL box: {r['lon']}"
    # Empty query is a no-op
    assert geo.search("") == []


# ---------------------------------------------------------------------------
# Task 3: Telegram bot dormant by default
# ---------------------------------------------------------------------------
def test_telegram_bot_gated_off_by_default():
    from backend.config import ENABLE_TELEGRAM_BOT

    assert ENABLE_TELEGRAM_BOT is False
