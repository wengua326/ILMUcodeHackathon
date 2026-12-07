"""FastAPI application entrypoint for JomBas (Rapid KL Smart Commute Assistant)."""

from __future__ import annotations

import logging
import os
import re
import secrets
import time as _time
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .bot import JomBasTelegramBot
from .alternatives import AlternativesEngine
from .ai_scheduler import AIScheduler, parse_prompt
from .config import (
    COMMUTE_PRESETS,
    ENABLE_TELEGRAM_BOT,
    GTFS_CATEGORY,
    MYT as _MYT,
    REPO_ROOT,
    TELEGRAM_BOT_TOKEN,
)
from .db import Database
from .eta_engine import ETAEngine
from .gtfs_realtime import GTFSRealtimeClient
from .gtfs_static import GTFSStaticStore
from .poller import BackgroundPoller
from .trip_planner import TripPlanner
from .walking import WalkingService
from .weather import WeatherService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

FRONTEND_DIR = REPO_ROOT / "frontend"

# Core singleton services
db = Database()
gtfs_store = GTFSStaticStore()
rt_client = GTFSRealtimeClient()
weather_service = WeatherService()
walking_service = WalkingService()
eta_engine = ETAEngine(
    gtfs=gtfs_store,
    rt=rt_client,
    weather=weather_service,
    walking=walking_service,
    db=db,
)
trip_planner = TripPlanner(
    gtfs=gtfs_store,
    rt=rt_client,
    walking=walking_service,
    weather=weather_service,
)
alternatives_engine = AlternativesEngine(
    gtfs=gtfs_store,
    rt=rt_client,
    planner=trip_planner,
    walking=walking_service,
    weather=weather_service,
)
ai_scheduler = AIScheduler(
    gtfs=gtfs_store,
    rt=rt_client,
    planner=trip_planner,
    weather=weather_service,
)
# Telegram bot is dormant by default (ENABLE_TELEGRAM_BOT=false); code kept for
# later re-enabling for hackathon real-user proof.
telegram_bot = JomBasTelegramBot(
    gtfs=gtfs_store,
    eta_engine=eta_engine,
    db=db,
    token=TELEGRAM_BOT_TOKEN if ENABLE_TELEGRAM_BOT else "",
)
poller = BackgroundPoller(
    gtfs=gtfs_store,
    rt=rt_client,
    eta_engine=eta_engine,
    db=db,
    alert_callback=telegram_bot.send_proactive_alert,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    gtfs_store.ensure_loaded()
    # Immediate initial poll so /api/eta has live vehicles on first request
    try:
        await poller.poll_once()
    except Exception as exc:
        logger.warning("Initial live poll warning: %s", exc)
    poller.start()
    if ENABLE_TELEGRAM_BOT and TELEGRAM_BOT_TOKEN:
        try:
            await telegram_bot.start()
        except Exception as exc:
            logger.warning("Telegram bot startup warning: %s", exc)
    else:
        logger.info("Telegram bot dormant (ENABLE_TELEGRAM_BOT not set).")
    yield
    await poller.stop()
    await telegram_bot.stop()


app = FastAPI(
    title="JomBas — Rapid KL Smart Commute Assistant",
    description="Proactive Rapid KL bus ETA & Leave-Now commute assistant built for ILMUcode Hackathon.",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def no_cache_html_static(request: Request, call_next):
    """Ensure browsers and judges always get the latest frontend after deployments.

    index.html and /static/* assets must not be served from a stale cache,
    so a hard reload is never needed to pick up new CSS/JS.
    """
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


class CheckinRequest(BaseModel):
    user_id: str = Field(default="web-commuter", max_length=64)
    route_id: str
    stop_id: str
    trip_id: str | None = None
    outcome: str = Field(pattern="^(caught|missed)$")
    wait_min: float | None = Field(default=None, ge=0, le=120)
    typical_headway_min: float | None = Field(default=20.0, ge=5, le=90)
    notes: str | None = Field(default=None, max_length=240)
    # Sprint 6 impact fields (backward-compatible)
    route_short_name: str | None = Field(default=None, max_length=32)
    boarding_stop_name: str | None = Field(default=None, max_length=120)
    alighting_stop_name: str | None = Field(default=None, max_length=120)
    distance_km: float | None = Field(default=None, ge=0, le=200)
    grab_est_rm: float | None = Field(default=None, ge=0, le=500)
    bus_fare_rm: float | None = Field(default=1.0, ge=0, le=50)


class SafeRideCreateRequest(BaseModel):
    route_short_name: str = Field(max_length=32)
    license_plate: str | None = Field(default=None, max_length=32)
    boarding_stop: str = Field(max_length=120)
    alighting_stop: str = Field(max_length=120)
    eta_arrival_myt: str = Field(max_length=8)
    eta_arrival_ts: int = Field(ge=0)
    last_lat: float | None = Field(default=None, ge=-90, le=90)
    last_lon: float | None = Field(default=None, ge=-180, le=180)


class SafeRidePatchRequest(BaseModel):
    status: str | None = Field(default=None, pattern="^(arrived_safe|ended)$")
    last_lat: float | None = Field(default=None, ge=-90, le=90)
    last_lon: float | None = Field(default=None, ge=-180, le=180)


class SafeRideTelegramRequest(BaseModel):
    chat_id: str = Field(min_length=3, max_length=32)
    mode: str = Field(pattern="^(share|sos)$")
    route_short_name: str = Field(default="T815", max_length=32)
    license_plate: str | None = Field(default=None, max_length=32)
    stop_name: str | None = Field(default=None, max_length=120)
    share_url: str = Field(min_length=8, max_length=256)


class ScheduleParseRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=400)
    route_id: str = Field(default="30000016", max_length=32)
    user_lat: float = Field(ge=-90, le=90)
    user_lon: float = Field(ge=-180, le=180)
    save: bool = True
    simulate_rain: bool = False


class StructuredTripRequest(BaseModel):
    route_id: str = Field(default="30000016", max_length=32)
    user_lat: float = Field(ge=-90, le=90)
    user_lon: float = Field(ge=-180, le=180)
    dest_stop_id: str = Field(min_length=1, max_length=64)
    depart_time: str | None = Field(default=None, max_length=8)
    return_trip: bool = False
    return_dest_stop_id: str | None = Field(default=None, max_length=64)
    return_depart_time: str | None = Field(default=None, max_length=8)
    return_route_id: str | None = Field(default=None, max_length=32)
    simulate_rain: bool = False
    save: bool = True


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    active_counts = rt_client.get_active_route_counts()
    return {
        "status": "ok",
        "category": GTFS_CATEGORY,
        "routes_loaded": len(gtfs_store.routes),
        "stops_loaded": len(gtfs_store.stops),
        "shapes_loaded": len(gtfs_store.shapes),
        "live_vehicles_count": len(rt_client.latest_vehicles),
        "active_routes_count": len(active_counts),
        "last_polled_at": rt_client.last_fetched_at,
        "poll_count": poller.poll_count,
        "telegram_bot_enabled": bool(ENABLE_TELEGRAM_BOT and TELEGRAM_BOT_TOKEN),
        "last_rt_error": rt_client.last_error,
    }


@app.get("/api/presets")
def api_presets() -> dict[str, Any]:
    active_counts = rt_client.get_active_route_counts()
    enriched = []
    for p in COMMUTE_PRESETS:
        item = dict(p)
        item["live_bus_count"] = active_counts.get(p["route_id"], 0)
        enriched.append(item)
    return {"presets": enriched}


@app.get("/api/routes")
def api_routes(
    q: str = Query(default="", max_length=64),
    live_only: bool = Query(default=False),
) -> dict[str, Any]:
    active_counts = rt_client.get_active_route_counts()
    term = q.strip().lower()
    items = []
    for rid, r in gtfs_store.routes.items():
        live_count = active_counts.get(rid, 0)
        if live_only and live_count == 0:
            continue
        if term:
            haystack = f"{rid} {r['route_short_name']} {r['route_long_name']}".lower()
            if term not in haystack:
                continue
        items.append(
            {
                **r,
                "live_bus_count": live_count,
            }
        )
    # Sort routes with live buses first, then by short name
    items.sort(key=lambda x: (-x["live_bus_count"], x["route_short_name"]))
    return {"routes": items, "total": len(items)}


@app.get("/api/routes/{route_id}/stops")
def api_route_stops(route_id: str) -> dict[str, Any]:
    if route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail=f"Route {route_id} not found")
    return {
        "route": gtfs_store.routes[route_id],
        "stops": gtfs_store.get_route_stops(route_id),
    }


@app.get("/api/routes/{route_id}/shape")
def api_route_shape(route_id: str) -> dict[str, Any]:
    if route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail=f"Route {route_id} not found")
    return {
        "route": gtfs_store.routes[route_id],
        "shapes": gtfs_store.get_route_shapes_geojson(route_id),
    }


@app.get("/api/eta")
def api_eta(
    route_id: str = Query(..., description="GTFS Static route_id, e.g. T7890"),
    stop_id: str = Query(..., description="GTFS Static stop_id, e.g. 1008483"),
    user_lat: float = Query(..., ge=-90, le=90),
    user_lon: float = Query(..., ge=-180, le=180),
    demo_mode: bool = Query(default=False),
    replay_tick: int = Query(default=0, ge=0, le=10000),
    simulate_rain: bool = Query(default=False),
) -> dict[str, Any]:
    if route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail=f"Unknown route_id: {route_id}")
    if stop_id not in gtfs_store.stops:
        raise HTTPException(status_code=404, detail=f"Unknown stop_id: {stop_id}")

    return eta_engine.evaluate(
        route_id=route_id,
        stop_id=stop_id,
        user_lat=user_lat,
        user_lon=user_lon,
        demo_mode=demo_mode,
        replay_tick=replay_tick,
        simulate_rain=simulate_rain,
    )


@app.post("/api/checkins")
def api_create_checkin(payload: CheckinRequest) -> dict[str, Any]:
    if payload.route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail="Unknown route_id")
    # Estimated wait saved vs arriving randomly (half of typical route headway)
    est_saved = 0.0
    if payload.outcome == "caught":
        baseline_wait = (payload.typical_headway_min or 20.0) / 2.0
        actual_wait = payload.wait_min if payload.wait_min is not None else 2.5
        est_saved = round(max(0.0, baseline_wait - actual_wait), 1)

    record = db.log_trip_checkin(
        user_id=payload.user_id,
        channel="web",
        route_id=payload.route_id,
        stop_id=payload.stop_id,
        trip_id=payload.trip_id,
        outcome=payload.outcome,
        wait_min=payload.wait_min,
        estimated_saved_min=est_saved,
        notes=payload.notes,
        route_short_name=payload.route_short_name,
        boarding_stop_name=payload.boarding_stop_name,
        alighting_stop_name=payload.alighting_stop_name,
        distance_km=payload.distance_km,
        grab_est_rm=payload.grab_est_rm,
        bus_fare_rm=payload.bus_fare_rm,
    )
    return {"checkin": record, "stats": db.get_usage_stats()}


@app.get("/api/stats")
def api_stats(user_id: str | None = Query(default=None)) -> dict[str, Any]:
    return db.get_usage_stats(user_id=user_id)


@app.get("/api/impact")
def api_impact(
    range: str = Query(default="week", pattern="^(day|week|month|all)$"),
    user_id: str = Query(default="web-commuter", max_length=64),
) -> dict[str, Any]:
    """Transparent commute impact stats (honest zeros on empty DB)."""
    return db.get_impact_stats(range, user_id=user_id)


# ---------------------------------------------------------------------------
# Safe rides: shareable live status (zero PII, 4-hour TTL)
# ---------------------------------------------------------------------------
@app.post("/api/safe-rides")
def api_create_safe_ride(payload: SafeRideCreateRequest) -> dict[str, Any]:
    token = secrets.token_urlsafe(8)
    ride = db.create_safe_ride(
        token=token,
        route_short_name=payload.route_short_name,
        license_plate=payload.license_plate or "",
        boarding_stop=payload.boarding_stop,
        alighting_stop=payload.alighting_stop,
        eta_arrival_myt=payload.eta_arrival_myt,
        eta_arrival_ts=payload.eta_arrival_ts,
    )
    if payload.last_lat is not None and payload.last_lon is not None:
        db.update_safe_ride(token, last_lat=payload.last_lat, last_lon=payload.last_lon)
    return {"token": token, "share_url": f"/safe/{token}", "ride": ride}


_cached_tg_username: str | None = None


def _telegram_token() -> str:
    return TELEGRAM_BOT_TOKEN or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _get_telegram_bot_username() -> str | None:
    global _cached_tg_username
    token = _telegram_token()
    if not token:
        return None
    if _cached_tg_username:
        return _cached_tg_username
    try:
        resp = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=4.0)
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            _cached_tg_username = (data.get("result") or {}).get("username")
            return _cached_tg_username
    except Exception as exc:
        logger.warning("Telegram getMe warning: %s", exc)
    return None


@app.get("/api/safe-rides/telegram-info")
def api_safe_ride_telegram_info() -> dict[str, Any]:
    return {
        "configured": bool(_telegram_token()),
        "bot_username": _get_telegram_bot_username(),
    }


@app.post("/api/safe-rides/telegram")
def api_safe_ride_telegram_send(payload: SafeRideTelegramRequest) -> dict[str, Any]:
    """Send 1-tap silent SOS or Live Location alert directly via Telegram Bot API."""
    token = _telegram_token()
    if not token:
        raise HTTPException(status_code=503, detail="Telegram bot token not configured on server.")

    chat_id = payload.chat_id.strip()
    if not re.match(r"^-?\d+$", chat_id):
        raise HTTPException(
            status_code=400,
            detail="Telegram Chat ID must be a number (open the bot and tap Start to get your ID).",
        )

    plate = f" (Plate {payload.license_plate})" if payload.license_plate else ""
    stop = payload.stop_name or "your stop"
    if payload.mode == "sos":
        text = (
            f"🚨 *SOS — JomBas Safe Ride*\n"
            f"I feel unsafe on Rapid KL *{payload.route_short_name}*{plate}.\n"
            f"Live location: {payload.share_url}\n"
            f"Please call me now or meet me near *{stop}*."
        )
    else:
        text = (
            f"📍 *Live Location — JomBas Safe Ride*\n"
            f"I'm on Rapid KL *{payload.route_short_name}*{plate}.\n"
            f"Track my live location: {payload.share_url}"
        )

    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
            timeout=8.0,
        )
        data = resp.json()
    except Exception as exc:
        logger.warning("Telegram sendMessage failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not reach Telegram right now.")

    if resp.status_code != 200 or not data.get("ok"):
        desc = data.get("description") or f"HTTP {resp.status_code}"
        raise HTTPException(
            status_code=400,
            detail=(
                f"Telegram could not deliver: {desc}. "
                "Make sure the recipient opened the bot and tapped Start."
            ),
        )

    return {"sent": True, "mode": payload.mode}


@app.get("/api/safe-rides/{token}")
def api_get_safe_ride(token: str) -> dict[str, Any]:
    ride = db.get_safe_ride(token)
    if ride is None:
        raise HTTPException(status_code=404, detail="Safe ride not found or expired")
    return ride


@app.patch("/api/safe-rides/{token}")
def api_patch_safe_ride(token: str, payload: SafeRidePatchRequest) -> dict[str, Any]:
    ride = db.update_safe_ride(
        token,
        status=payload.status,
        last_lat=payload.last_lat,
        last_lon=payload.last_lon,
    )
    if ride is None:
        raise HTTPException(status_code=404, detail="Safe ride not found or expired")
    return ride


@app.get("/api/geocode")
def api_geocode(
    q: str = Query(..., min_length=2, max_length=96),
    limit: int = Query(default=5, ge=1, le=5),
) -> dict[str, Any]:
    """Free-text place search via OpenStreetMap Nominatim, bounded to KL/PJ."""
    results = trip_planner.geocode(q, limit=limit)
    return {"query": q, "results": results}


@app.get("/api/plan")
def api_plan(
    route_id: str = Query(default="30000016"),
    user_lat: float = Query(..., ge=-90, le=90),
    user_lon: float = Query(..., ge=-180, le=180),
    dest_stop_id: str | None = Query(default=None),
    dest_lat: float | None = Query(default=None, ge=-90, le=90),
    dest_lon: float | None = Query(default=None, ge=-180, le=180),
    dest_name: str | None = Query(default=None, max_length=160),
    depart_time: str = Query(default="now", max_length=8),
    demo_mode: bool = Query(default=False),
    replay_tick: int = Query(default=0, ge=0, le=10000),
    simulate_rain: bool = Query(default=False),
    boarding_stop_id: str | None = Query(default=None),
) -> dict[str, Any]:
    if route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail=f"Unknown route_id: {route_id}")
    if dest_stop_id and dest_stop_id not in gtfs_store.stops:
        raise HTTPException(status_code=404, detail=f"Unknown dest_stop_id: {dest_stop_id}")
    try:
        return trip_planner.plan(
            route_id=route_id,
            user_lat=user_lat,
            user_lon=user_lon,
            dest_stop_id=dest_stop_id,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            dest_name=dest_name,
            depart_time=depart_time,
            demo_mode=demo_mode,
            replay_tick=replay_tick,
            simulate_rain=simulate_rain,
            boarding_stop_id=boarding_stop_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/alternatives")
def api_alternatives(
    route_id: str = Query(default="30000016"),
    user_lat: float = Query(..., ge=-90, le=90),
    user_lon: float = Query(..., ge=-180, le=180),
    dest_stop_id: str | None = Query(default=None),
    dest_lat: float | None = Query(default=None, ge=-90, le=90),
    dest_lon: float | None = Query(default=None, ge=-180, le=180),
    dest_name: str | None = Query(default=None, max_length=160),
    depart_time: str = Query(default="now", max_length=8),
    missed_trip_id: str | None = Query(default=None, max_length=64),
    demo_mode: bool = Query(default=False),
    replay_tick: int = Query(default=0, ge=0, le=10000),
    simulate_rain: bool = Query(default=False),
    boarding_stop_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Missed-Bus Rescue: Next T815 vs UM Shuttle vs Estimated GrabCar comparison."""
    if route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail=f"Unknown route_id: {route_id}")
    if dest_stop_id and dest_stop_id not in gtfs_store.stops:
        raise HTTPException(status_code=404, detail=f"Unknown dest_stop_id: {dest_stop_id}")
    try:
        return alternatives_engine.evaluate(
            route_id=route_id,
            user_lat=user_lat,
            user_lon=user_lon,
            dest_stop_id=dest_stop_id,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            dest_name=dest_name,
            depart_time=depart_time,
            missed_trip_id=missed_trip_id,
            demo_mode=demo_mode,
            replay_tick=replay_tick,
            simulate_rain=simulate_rain,
            boarding_stop_id=boarding_stop_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# Serve static frontend assets cleanly from the same origin (zero CORS/login barriers)
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_index():
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        return {"message": "JomBas API is running. Frontend not built yet."}
    return FileResponse(str(index_path))


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def serve_apple_touch_icon():
    icon_path = FRONTEND_DIR / "icons" / "apple-touch-icon.png"
    if not icon_path.exists():
        raise HTTPException(status_code=404, detail="Icon not found")
    return FileResponse(str(icon_path), media_type="image/png")


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon():
    icon_path = FRONTEND_DIR / "icons" / "favicon-32.png"
    if not icon_path.exists():
        raise HTTPException(status_code=404, detail="Favicon not found")
    return FileResponse(str(icon_path), media_type="image/png")


@app.get("/manifest.json", include_in_schema=False)
def serve_manifest():
    manifest_path = FRONTEND_DIR / "manifest.json"
    if not manifest_path.exists():
        raise HTTPException(status_code=404, detail="Manifest not found")
    return FileResponse(str(manifest_path), media_type="application/manifest+json")


@app.get("/safe/{token}", include_in_schema=False)
def serve_safe_ride(token: str):
    """Zero-login live ride status page (auto-refreshes every 15s via JS)."""
    safe_path = FRONTEND_DIR / "safe.html"
    if not safe_path.exists():
        return {"message": "Safe ride page not built yet."}
    return FileResponse(str(safe_path))


# ---------------------------------------------------------------------------
# AI scheduler: natural-language parse-and-plan, persistence, .ics alarms
# ---------------------------------------------------------------------------
def _resolve_route_id(route_id: str, route_hint: str | None) -> str:
    """Prefer the explicitly selected route; honor a prompt's route hint if valid."""
    if route_hint:
        hint_matches = [
            rid
            for rid, r in gtfs_store.routes.items()
            if r.get("route_short_name", "").upper() == route_hint.upper()
        ]
        if hint_matches:
            return hint_matches[0]
    return route_id


def _save_planned_leg(
    prompt_label: str,
    leg_route: str,
    origin: dict[str, Any],
    result: dict[str, Any],
) -> int:
    """Persist a planned commute leg in SQLite and return its record ID."""
    record = db.save_scheduled_trip(
        {
            "prompt": prompt_label,
            "route_id": leg_route,
            "route_short_name": result["route_short_name"],
            "leg_label": result["leg_label"],
            "origin_lat": origin["lat"],
            "origin_lon": origin["lon"],
            "origin_name": origin.get("name"),
            "dest_lat": result["destination"]["lat"],
            "dest_lon": result["destination"]["lon"],
            "dest_name": result["destination"]["name"],
            "boarding_stop_id": result["boarding_stop_id"],
            "boarding_stop_name": result["boarding_stop_name"],
            "alighting_stop_name": result["alighting_stop_name"],
            "target_time_myt": result["target_time_myt"],
            "time_type": result["time_type"],
            "recommended_leave_ts": result["recommended_leave_ts"],
            "recommended_leave_myt": result["recommended_leave_myt"],
            "bus_departure_ts": result["bus_departure_ts"],
            "bus_departure_myt": result["bus_departure_myt"],
            "next_bus_myt": result["next_bus_myt"],
            "gap_to_next_min": result["gap_to_next_min"],
            "gap_warning": result["gap_warning"],
            "match_type": result["match_type"],
        }
    )
    return int(record["id"])


@app.post("/api/schedule/plan-trip")
def api_schedule_plan_trip(payload: StructuredTripRequest) -> dict[str, Any]:
    """Plan a structured stop-to-stop Leave-at trip with optional Return leg."""
    if payload.route_id not in gtfs_store.routes:
        raise HTTPException(status_code=404, detail=f"Unknown route_id: {payload.route_id}")
    dest_stop = gtfs_store.stops.get(payload.dest_stop_id)
    if not dest_stop:
        raise HTTPException(status_code=404, detail=f"Unknown dest_stop_id: {payload.dest_stop_id}")

    now_ts = int(_time.time())
    outbound_time = (
        None
        if not payload.depart_time or payload.depart_time.strip().lower() == "now"
        else payload.depart_time.strip()
    )
    origin = {"lat": payload.user_lat, "lon": payload.user_lon, "name": "Your location"}
    outbound_leg = {
        "label": "Outbound",
        "destination_stop_id": payload.dest_stop_id,
        "destination_query": dest_stop["stop_name"],
        "target_time": outbound_time,
        "time_type": "depart_around",
        "route_hint": None,
    }
    out_res = ai_scheduler.plan_leg(
        payload.route_id,
        outbound_leg,
        origin,
        now_ts=now_ts,
        simulate_rain=payload.simulate_rain,
    )
    if "error" in out_res:
        return {"legs": [{"leg_label": "Outbound", "error": out_res["error"]}], "saved_ids": []}

    route_info = gtfs_store.routes.get(payload.route_id, {})
    out_res["route_id"] = payload.route_id
    out_res["route_short_name"] = route_info.get("route_short_name", payload.route_id)
    out_res["alighting_stop_name"] = out_res.get("alighting_stop_name") or dest_stop["stop_name"]

    planned: list[dict[str, Any]] = [out_res]
    saved_ids: list[int] = []
    prompt_label = f"{out_res['boarding_stop_name']} -> {dest_stop['stop_name']}"
    if payload.save:
        saved_ids.append(_save_planned_leg(prompt_label, payload.route_id, origin, out_res))

    if payload.return_trip:
        ret_route = payload.return_route_id or payload.route_id
        if ret_route not in gtfs_store.routes:
            raise HTTPException(status_code=404, detail=f"Unknown return_route_id: {ret_route}")
        ret_dest_id = payload.return_dest_stop_id or out_res["boarding_stop_id"]
        ret_dest_stop = gtfs_store.stops.get(ret_dest_id)
        if not ret_dest_stop:
            raise HTTPException(status_code=404, detail=f"Unknown return_dest_stop_id: {ret_dest_id}")

        ret_time = (
            None
            if not payload.return_depart_time or payload.return_depart_time.strip().lower() == "now"
            else payload.return_depart_time.strip()
        )
        ret_origin = {
            "lat": dest_stop["lat"],
            "lon": dest_stop["lon"],
            "name": dest_stop["stop_name"],
        }
        ret_leg = {
            "label": "Return",
            "destination_stop_id": ret_dest_id,
            "destination_query": ret_dest_stop["stop_name"],
            "target_time": ret_time,
            "time_type": "depart_around",
            "route_hint": None,
        }
        min_floor = out_res.get("bus_departure_ts") or now_ts
        ret_res = ai_scheduler.plan_leg(
            ret_route,
            ret_leg,
            ret_origin,
            now_ts=now_ts,
            simulate_rain=payload.simulate_rain,
            min_target_ts=min_floor,
        )
        if "error" in ret_res:
            planned.append({"leg_label": "Return", "error": ret_res["error"]})
        else:
            ret_route_info = gtfs_store.routes.get(ret_route, {})
            ret_res["route_id"] = ret_route
            ret_res["route_short_name"] = ret_route_info.get("route_short_name", ret_route)
            ret_res["alighting_stop_name"] = (
                ret_res.get("alighting_stop_name") or ret_dest_stop["stop_name"]
            )
            planned.append(ret_res)
            if payload.save:
                saved_ids.append(
                    _save_planned_leg(prompt_label, ret_route, ret_origin, ret_res)
                )

    return {"legs": planned, "saved_ids": saved_ids}


@app.post("/api/schedule/parse-and-plan")
def api_schedule_parse_and_plan(payload: ScheduleParseRequest) -> dict[str, Any]:
    """Parse EN/BM/Manglish prompt → legs, plan each dynamically, optionally save."""
    now_ts = int(_time.time())
    parsed = parse_prompt(payload.prompt)
    route_id = _resolve_route_id(payload.route_id, None)

    planned: list[dict[str, Any]] = []
    saved_ids: list[int] = []
    # Leg 1 origin: user's current position; later legs chain from previous dest
    origin = {"lat": payload.user_lat, "lon": payload.user_lon, "name": "Your location"}
    # Chained-leg day guard: a later leg never departs before the previous leg
    # (if Leg 1 wrapped to tomorrow, Leg 2's "5pm" means tomorrow, not today).
    prev_leg_floor_ts = 0
    for leg in parsed.get("legs", []):
        # honor an explicit route hint per leg; otherwise auto-pick closer of T815/T789
        if not leg.get("route_hint") and route_id in ("30000016", "T7890"):
            leg_route = ai_scheduler.pick_best_route(
                ["30000016", "T7890"],
                leg.get("destination_query") or "",
                origin,
                default_route_id=route_id,
            )
        else:
            leg_route = _resolve_route_id(route_id, leg.get("route_hint"))
        result = ai_scheduler.plan_leg(
            leg_route,
            leg,
            origin,
            now_ts=now_ts,
            simulate_rain=payload.simulate_rain,
            min_target_ts=prev_leg_floor_ts,
        )
        if "error" in result:
            planned.append({"leg_label": leg.get("label"), "error": result["error"]})
            continue
        if result.get("bus_departure_ts"):
            prev_leg_floor_ts = max(prev_leg_floor_ts, result["bus_departure_ts"])
        route_info = gtfs_store.routes.get(leg_route, {})
        result["route_id"] = leg_route
        result["route_short_name"] = route_info.get("route_short_name", leg_route)
        result["alighting_stop_name"] = result.get("alighting_stop_name") or result["destination"]["name"]
        planned.append(result)

        if payload.save:
            saved_ids.append(_save_planned_leg(payload.prompt, leg_route, origin, result))

        # chain: next leg's origin = this leg's resolved destination
        origin = {
            "lat": result["destination"]["lat"],
            "lon": result["destination"]["lon"],
            "name": result["destination"]["name"],
        }

    return {"parser_source": parsed.get("parser_source"), "legs": planned, "saved_ids": saved_ids}


@app.get("/api/schedule")
def api_schedule_list(user_id: str = Query(default="web-commuter", max_length=64)) -> dict[str, Any]:
    """List scheduled legs; auto re-evaluate any within 45 min of departure."""
    now_ts = int(_time.time())
    trips = db.list_scheduled_trips(user_id=user_id)
    refreshed: list[dict[str, Any]] = []
    for t in trips:
        if t.get("status") in ("completed", "cancelled"):
            refreshed.append(t)
            continue
        leave_ts = t.get("recommended_leave_ts") or 0
        bus_ts = t.get("bus_departure_ts") or 0
        if bus_ts and abs(bus_ts - now_ts) <= 45 * 60:
            # live re-evaluation against Live GPS + current weather
            leg = {
                "label": t.get("leg_label"),
                "destination_query": t.get("dest_name"),
                "target_time": t.get("target_time_myt"),
                "time_type": t.get("time_type"),
                "route_hint": None,
            }
            origin = {"lat": t.get("origin_lat"), "lon": t.get("origin_lon"), "name": t.get("origin_name")}
            result = ai_scheduler.plan_leg(t.get("route_id"), leg, origin, now_ts=now_ts)
            if "error" not in result:
                updates = {
                    "recommended_leave_ts": result["recommended_leave_ts"],
                    "recommended_leave_myt": result["recommended_leave_myt"],
                    "bus_departure_ts": result["bus_departure_ts"],
                    "bus_departure_myt": result["bus_departure_myt"],
                    "match_type": result["match_type"],
                    "status": result["status"],
                }
                t = db.update_scheduled_trip_fields(t["id"], updates)
        # status classification even without refresh
        if t.get("status") == "active" and leave_ts:
            bus_passed = now_ts >= bus_ts if bus_ts else now_ts >= leave_ts + 40 * 60
            if bus_passed:
                t = db.update_scheduled_trip_fields(t["id"], {"status": "completed"})
        refreshed.append(t)
    return {"trips": refreshed}


@app.delete("/api/schedule/{trip_id}")
def api_schedule_delete(trip_id: int) -> dict[str, Any]:
    ok = db.delete_scheduled_trip(trip_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Scheduled trip not found")
    return {"deleted": trip_id}


@app.get("/api/schedule/{trip_id}/ics")
def api_schedule_ics(trip_id: int):
    """Calendar file with two VALARMs (15 min before + at Time Leave)."""
    from datetime import datetime

    from fastapi.responses import Response

    t = db.get_scheduled_trip(trip_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Scheduled trip not found")

    def _ics_dt(ts: int) -> str:
        return datetime.fromtimestamp(ts, tz=_MYT).strftime("%Y%m%dT%H%M%S")

    route = t.get("route_short_name") or t.get("route_id")
    dest = t.get("dest_name") or ""
    board = t.get("boarding_stop_name") or ""
    bus_ts = t.get("bus_departure_ts") or int(_time.time())
    leave_ts = t.get("recommended_leave_ts") or bus_ts - 600
    end_ts = bus_ts + 1800

    summary = f"JomBas: {route} to {dest}"
    desc = (
        f"Leave by {t.get('recommended_leave_myt')} for the {t.get('bus_departure_myt')} bus. "
        f"Board at {board}."
        + (f" {t.get('gap_warning')}" if t.get("gap_warning") else "")
    )

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//JomBas//Commute Scheduler//EN",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:jombas-schedule-{trip_id}@jombas",
        f"DTSTAMP:{_ics_dt(int(_time.time()))}",
        f"DTSTART:{_ics_dt(leave_ts)}",
        f"DTEND:{_ics_dt(end_ts)}",
        f"SUMMARY:{summary}",
        f"DESCRIPTION:{desc}",
        "BEGIN:VALARM",
        "TRIGGER:-PT15M",
        "ACTION:DISPLAY",
        f"DESCRIPTION:JomBas reminder — leave at {t.get('recommended_leave_myt')} for {route}",
        "END:VALARM",
        "BEGIN:VALARM",
        "TRIGGER:PT0S",
        "ACTION:DISPLAY",
        f"DESCRIPTION:JomBas — Leave NOW for the {t.get('bus_departure_myt')} {route} bus at {board}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return Response(
        content="\r\n".join(lines),
        media_type="text/calendar",
        headers={"Content-Disposition": f'attachment; filename="jombas-trip-{trip_id}.ics"'},
    )
