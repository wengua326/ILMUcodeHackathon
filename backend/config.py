"""Centralized configuration for JomBas (Rapid KL Smart Commute Assistant)."""

from __future__ import annotations

import os
from datetime import timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

MYT = timezone(timedelta(hours=8), name="MYT")

GTFS_CATEGORY = os.getenv("GTFS_CATEGORY", "rapid-bus-kl")
GTFS_STATIC_URL = (
    f"https://api.data.gov.my/gtfs-static/prasarana?category={GTFS_CATEGORY}"
)
GTFS_REALTIME_URL = (
    f"https://api.data.gov.my/gtfs-realtime/vehicle-position/prasarana?category={GTFS_CATEGORY}"
)

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OSRM_FOOT_URL = "https://router.project-osrm.org/route/v1/foot"

DATA_DIR = REPO_ROOT / "backend" / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
GTFS_CACHE_DIR = DATA_DIR / "gtfs_static_cache"
GTFS_CACHE_DIR.mkdir(parents=True, exist_ok=True)

_db_path_env = os.getenv("DATABASE_PATH", "backend/data/jombas.db")
DATABASE_PATH = (
    Path(_db_path_env)
    if Path(_db_path_env).is_absolute()
    else REPO_ROOT / _db_path_env
)
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "30"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

# ETA & Decision Engine tuning constants (aligned with AGENTS.md Section 4)
STALE_GPS_THRESHOLD_SEC = 180  # 3 minutes
PEAK_BASE_SPEED_KMH = 15.0  # 07:00-09:30 & 17:00-20:00 MYT
OFFPEAK_BASE_SPEED_KMH = 22.0
DWELL_TIME_PER_STOP_SEC = 25.0
SAFETY_BUFFER_SEC = 120  # 2 minutes
MIN_HISTORY_SAMPLES = 3
WEATHER_CACHE_TTL_SEC = 600  # 10 minutes
GTFS_STATIC_MAX_AGE_SEC = 86400  # 24 hours

# Curated real KL commute presets (zero-barrier instant demo & quick setup)
COMMUTE_PRESETS = [
    {
        "id": "pantai-um-t789",
        "label": "Pantai Hillpark → UM / LRT Universiti (T789)",
        "route_id": "T7890",
        "route_short_name": "T789",
        "stop_id": "1008483",
        "stop_name": "CENTRIO PANTAI HILLPARK",
        "landmark_name": "Pantai Hillpark Phase 2 Entrance",
        "user_lat": 3.1066,
        "user_lon": 101.6641,
        "typical_headway_min": 22,
    },
    {
        "id": "sunway-kj-783",
        "label": "Sunway Pyramid → LRT Kelana Jaya (783)",
        "route_id": "U7830",
        "route_short_name": "783",
        "stop_id": "1003709",
        "stop_name": "PJ615 SUNWAY PYRAMID",
        "landmark_name": "Sunway Geo / Main Boulevard",
        "user_lat": 3.0718,
        "user_lon": 101.6071,
        "typical_headway_min": 25,
    },
    {
        "id": "bangsar-pasar-seni-750",
        "label": "LRT Abdullah Hukum → Pasar Seni (750)",
        "route_id": "U7508",
        "route_short_name": "750",
        "stop_id": "1004110",
        "stop_name": "KL1098 LRT ABDULLAH HUKUM",
        "landmark_name": "KL Eco City Walkway",
        "user_lat": 3.1165,
        "user_lon": 101.6742,
        "typical_headway_min": 20,
    },
]
