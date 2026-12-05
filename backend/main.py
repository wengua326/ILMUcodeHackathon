"""FastAPI application entrypoint for JomBas (Rapid KL Smart Commute Assistant)."""

from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .bot import JomBasTelegramBot
from .alternatives import AlternativesEngine
from .config import (
    COMMUTE_PRESETS,
    ENABLE_TELEGRAM_BOT,
    GTFS_CATEGORY,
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


@app.get("/safe/{token}", include_in_schema=False)
def serve_safe_ride(token: str):
    """Zero-login live ride status page (auto-refreshes every 15s via JS)."""
    safe_path = FRONTEND_DIR / "safe.html"
    if not safe_path.exists():
        return {"message": "Safe ride page not built yet."}
    return FileResponse(str(safe_path))
