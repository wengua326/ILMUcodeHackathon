"""Verification suite for Sprint 6: Safe Ride suite + Commute Impact Report."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from backend.db import Database
from backend.main import app


@pytest.fixture()
def client(tmp_path):
    # Point the app's Database at a temp file for hermetic tests
    import backend.main as main_mod

    old_db = main_mod.db
    main_mod.db = Database(str(tmp_path / "t.db"))
    with TestClient(app) as c:
        yield c
    main_mod.db = old_db


# ---------------------------------------------------------------------------
# Safe rides: create -> get -> patch, overdue, expiry, share page
# ---------------------------------------------------------------------------
def test_safe_ride_lifecycle(client: TestClient):
    r = client.post(
        "/api/safe-rides",
        json={
            "route_short_name": "T815",
            "license_plate": "VH4270",
            "boarding_stop": "FAKULTI SAINS KOMPUTER",
            "alighting_stop": "MRT PHILEO DAMANSARA PINTU A",
            "eta_arrival_myt": "23:05",
            "eta_arrival_ts": int(time.time()) + 600,
        },
    )
    assert r.status_code == 200
    body = r.json()
    token = body["token"]
    assert body["share_url"] == f"/safe/{token}"
    assert len(token) >= 8

    g = client.get(f"/api/safe-rides/{token}")
    assert g.status_code == 200
    ride = g.json()
    assert ride["status"] == "active"
    assert ride["route_short_name"] == "T815"
    assert ride["license_plate"] == "VH4270"
    assert ride["is_overdue"] is False

    p = client.patch(f"/api/safe-rides/{token}", json={"status": "arrived_safe"})
    assert p.status_code == 200
    assert p.json()["status"] == "arrived_safe"


def test_safe_ride_overdue_flag(client: TestClient):
    # ETA in the past: > 15 min overdue triggers is_overdue
    r = client.post(
        "/api/safe-rides",
        json={
            "route_short_name": "T815",
            "license_plate": "VH4270",
            "boarding_stop": "A",
            "alighting_stop": "B",
            "eta_arrival_myt": "23:05",
            "eta_arrival_ts": int(time.time()) - 1200,
        },
    )
    token = r.json()["token"]
    g = client.get(f"/api/safe-rides/{token}").json()
    assert g["is_overdue"] is True


def test_safe_ride_expired_404(tmp_path):
    db = Database(str(tmp_path / "exp.db"))
    # create with a TTL already elapsed
    db.create_safe_ride(
        token="expiredtok",
        route_short_name="T815",
        license_plate="X",
        boarding_stop="A",
        alighting_stop="B",
        eta_arrival_myt="23:05",
        eta_arrival_ts=int(time.time()) + 600,
        ttl_sec=-10,
    )
    assert db.get_safe_ride("expiredtok") is None

    # unknown token -> 404 via API
    import backend.main as main_mod

    old_db = main_mod.db
    main_mod.db = db
    try:
        with TestClient(app) as c:
            assert c.get("/api/safe-rides/expiredtok").status_code == 404
            assert c.get("/api/safe-rides/doesnotexist").status_code == 404
    finally:
        main_mod.db = old_db


def test_safe_ride_share_page_zero_login(client: TestClient):
    r = client.get("/safe/sometoken")
    assert r.status_code == 200
    assert "Safe Ride" in r.text
    # no login wall markers
    assert "password" not in r.text.lower()
    assert "login" not in r.text.lower()


def test_safe_rides_store_zero_pii(tmp_path):
    db = Database(str(tmp_path / "pii.db"))
    db.create_safe_ride(
        token="piitest",
        route_short_name="T815",
        license_plate="VH4270",
        boarding_stop="A",
        alighting_stop="B",
        eta_arrival_myt="23:05",
        eta_arrival_ts=int(time.time()) + 600,
    )
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM safe_rides WHERE token='piitest'").fetchone()
        cols = list(row.keys())
        pii_cols = [
            c
            for c in cols
            if "phone" in c or "address" in c or c in ("contact_name", "user_name", "home_address")
        ]
    assert not pii_cols, f"safe_rides must not store phone/address/PII columns, found {pii_cols}"


# ---------------------------------------------------------------------------
# Impact: formulas + ranges + honest zeros
# ---------------------------------------------------------------------------
def test_checkin_computes_impact_savings(client: TestClient):
    r = client.post(
        "/api/checkins",
        json={
            "route_id": "30000016",
            "stop_id": "12000802",
            "outcome": "caught",
            "wait_min": 2.0,
            "typical_headway_min": 20.0,
            "route_short_name": "T815",
            "boarding_stop_name": "FAKULTI SAINS KOMPUTER",
            "alighting_stop_name": "MRT PHILEO DAMANSARA PINTU A",
            "distance_km": 4.2,
            "grab_est_rm": 6.5,
            "bus_fare_rm": 1.0,
        },
    )
    assert r.status_code == 200
    rec = r.json()["checkin"]
    # wait saved = max(0, 20/2 - 2) = 8
    assert rec["estimated_saved_min"] == 8.0
    # money saved = max(0, 6.5 - 1.0) = 5.5
    assert rec["money_saved_rm"] == 5.5
    # co2 = 4.2 * 0.082 = 0.344
    assert rec["co2_saved_kg"] == 0.344


def test_checkin_my50_zero_fare(client: TestClient):
    r = client.post(
        "/api/checkins",
        json={
            "route_id": "30000016",
            "stop_id": "12000802",
            "outcome": "caught",
            "distance_km": 4.2,
            "grab_est_rm": 6.5,
            "bus_fare_rm": 0.0,  # My50 pass
        },
    )
    rec = r.json()["checkin"]
    assert rec["money_saved_rm"] == 6.5
    assert rec["bus_fare_rm"] == 0.0


def test_checkin_backward_compatible(client: TestClient):
    """Old-style checkin (no impact fields) still works."""
    r = client.post(
        "/api/checkins",
        json={
            "route_id": "30000016",
            "stop_id": "12000802",
            "outcome": "caught",
            "wait_min": 3.0,
        },
    )
    assert r.status_code == 200
    assert r.json()["checkin"]["id"] > 0


def test_impact_ranges_and_honest_zeros(client: TestClient):
    # empty DB -> honest zeros everywhere
    for rng in ("day", "week", "month", "all"):
        r = client.get(f"/api/impact?range={rng}")
        assert r.status_code == 200
        d = r.json()
        assert d["trips_count"] == 0
        assert d["total_wait_saved_min"] == 0.0
        assert d["total_money_saved_rm"] == 0.0
        assert d["total_co2_saved_kg"] == 0.0
        assert d["phone_charges_equiv"] == 0
        assert d["recent_trips"] == []

    # log a trip and verify day range picks it up
    client.post(
        "/api/checkins",
        json={
            "route_id": "30000016",
            "stop_id": "12000802",
            "outcome": "caught",
            "wait_min": 2.0,
            "distance_km": 4.2,
            "grab_est_rm": 6.5,
            "bus_fare_rm": 1.0,
        },
    )
    d = client.get("/api/impact?range=day").json()
    assert d["trips_count"] == 1
    assert d["caught_count"] == 1
    assert d["total_money_saved_rm"] == 5.5
    assert d["total_co2_saved_kg"] == 0.344
    assert d["phone_charges_equiv"] == round(0.344 / 0.0082)
    assert d["total_distance_km"] == 4.2
    assert len(d["recent_trips"]) == 1
    assert d["recent_trips"][0]["money_saved_rm"] == 5.5


def test_impact_myt_day_anchoring(tmp_path):
    """day range anchors to MYT midnight: a trip logged 'yesterday MYT' is excluded."""
    import datetime as dt
    from backend.config import MYT

    db = Database(str(tmp_path / "anchor.db"))
    # yesterday 23:00 MYT
    yesterday = int(
        (dt.datetime.now(tz=MYT) - dt.timedelta(days=1)).replace(
            hour=23, minute=0, second=0, microsecond=0
        ).timestamp()
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO trip_logs (user_id, channel, route_id, stop_id, outcome, created_at) VALUES (?, 'web', 'r', 's', 'caught', ?)",
            ("web-commuter", yesterday),
        )
    d = db.get_impact_stats("day")
    assert d["trips_count"] == 0  # yesterday excluded from Today
    d_all = db.get_impact_stats("all")
    assert d_all["trips_count"] == 1


def test_safe_ride_telegram_silent_send_and_validation(client: TestClient):
    from unittest.mock import MagicMock, patch

    # 1. Invalid non-numeric Chat ID -> HTTP 400
    with patch("backend.main._telegram_token", return_value="12345:TESTTOKEN"):
        bad = client.post(
            "/api/safe-rides/telegram",
            json={
                "chat_id": "not_a_number",
                "mode": "sos",
                "route_short_name": "T815",
                "share_url": "https://jombas.onrender.com/safe/abc123",
            },
        )
        assert bad.status_code == 400
        assert "number" in bad.json()["detail"].lower()

        # 2. Valid Share + Silent SOS -> calls Telegram sendMessage cleanly without maps.google.com
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"ok": True, "result": {"message_id": 42}}

        with patch("backend.main.httpx.post", return_value=mock_resp) as mock_post:
            res_share = client.post(
                "/api/safe-rides/telegram",
                json={
                    "chat_id": "987654321",
                    "mode": "share",
                    "route_short_name": "T815",
                    "license_plate": "VH4270",
                    "share_url": "https://jombas.onrender.com/safe/live1",
                },
            )
            assert res_share.status_code == 200
            assert res_share.json()["sent"] is True
            sent_payload = mock_post.call_args.kwargs["json"]
            assert "https://jombas.onrender.com/safe/live1" in sent_payload["text"]
            assert "maps.google.com" not in sent_payload["text"]

            res_sos = client.post(
                "/api/safe-rides/telegram",
                json={
                    "chat_id": "987654321",
                    "mode": "sos",
                    "route_short_name": "T815",
                    "stop_name": "PERPUSTAKAAN UM",
                    "share_url": "https://jombas.onrender.com/safe/sos1",
                },
            )
            assert res_sos.status_code == 200
            sos_payload = mock_post.call_args.kwargs["json"]
            assert "SOS — JomBas Safe Ride" in sos_payload["text"]
            assert "Please call me now or meet me near" in sos_payload["text"]
            assert "https://jombas.onrender.com/safe/sos1" in sos_payload["text"]
            assert "maps.google.com" not in sos_payload["text"]

        # 3. Telegram API error (e.g. user didn't tap Start) -> HTTP 400 with guidance
        err_resp = MagicMock()
        err_resp.status_code = 400
        err_resp.json.return_value = {"ok": False, "description": "Bad Request: chat not found"}
        with patch("backend.main.httpx.post", return_value=err_resp):
            fail_res = client.post(
                "/api/safe-rides/telegram",
                json={
                    "chat_id": "987654321",
                    "mode": "sos",
                    "route_short_name": "T815",
                    "share_url": "https://jombas.onrender.com/safe/sos1",
                },
            )
            assert fail_res.status_code == 400
            assert "Start" in fail_res.json()["detail"]
