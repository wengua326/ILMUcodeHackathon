"""Centralized configuration for JomBas (Rapid KL Smart Commute Assistant)."""

from __future__ import annotations

import os
from datetime import timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

MYT = timezone(timedelta(hours=8), name="MYT")

GTFS_CATEGORY = os.getenv("GTFS_CATEGORY", "rapid-bus-mrtfeeder")
# Unified multi-feed: users pick T815 (MRT feeder) AND T789/783/750 (Rapid KL bus)
# from the same route selector. GTFS_CATEGORY stays for backward compatibility
# (default route 30000016 / T815).
_default_categories = ["rapid-bus-mrtfeeder", "rapid-bus-kl"]
if os.getenv("GTFS_CATEGORIES"):
    GTFS_CATEGORIES = [c.strip() for c in os.getenv("GTFS_CATEGORIES").split(",") if c.strip()]
else:
    GTFS_CATEGORIES = _default_categories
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


def gtfs_static_url(category: str) -> str:
    return f"https://api.data.gov.my/gtfs-static/prasarana?category={category}"


def gtfs_realtime_url(category: str) -> str:
    return f"https://api.data.gov.my/gtfs-realtime/vehicle-position/prasarana?category={category}"

_db_path_env = os.getenv("DATABASE_PATH", "backend/data/jombas.db")
DATABASE_PATH = (
    Path(_db_path_env)
    if Path(_db_path_env).is_absolute()
    else REPO_ROOT / _db_path_env
)
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "30"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
# Optional LLM for the natural-language scheduler (OpenAI-compatible endpoint).
# Empty = deterministic local EN/BM/Manglish fallback parser (always available).
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
ENABLE_TELEGRAM_BOT = os.getenv("ENABLE_TELEGRAM_BOT", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# ETA & Decision Engine tuning constants (aligned with AGENTS.md Section 4)
STALE_GPS_THRESHOLD_SEC = 180  # 3 minutes
PEAK_BASE_SPEED_KMH = 15.0  # 07:00-09:30 & 17:00-20:00 MYT
OFFPEAK_BASE_SPEED_KMH = 22.0
DWELL_TIME_PER_STOP_SEC = 25.0
SAFETY_BUFFER_SEC = 120  # 2 minutes
MIN_HISTORY_SAMPLES = 3
WEATHER_CACHE_TTL_SEC = 600  # 10 minutes
GTFS_STATIC_MAX_AGE_SEC = 86400  # 24 hours

# Curated real T815 (rapid-bus-mrtfeeder) commute presets (zero-barrier instant demo)
COMMUTE_PRESETS = [
    {
        "id": "um-kk10-phileo-t815",
        "label": "UM Campus (KK10 / FCSIT) → MRT Phileo Damansara (T815)",
        "route_id": "30000016",
        "route_short_name": "T815",
        "stop_id": "12000802",
        "stop_name": "FAKULTI SAINS KOMPUTER",
        "landmark_name": "UM KK10 / FCSIT area",
        "user_lat": 3.1282,
        "user_lon": 101.6512,
        "typical_headway_min": 20,
    },
    {
        "id": "phileo-fcsit-t815",
        "label": "MRT Phileo Damansara → Fakulti Sains Komputer UM (T815)",
        "route_id": "30000016",
        "route_short_name": "T815",
        "stop_id": "12000750",
        "stop_name": "MRT PHILEO DAMANSARA PINTU A",
        "landmark_name": "MRT Phileo Damansara Station",
        "user_lat": 3.1290,
        "user_lon": 101.6435,
        "typical_headway_min": 20,
    },
    {
        "id": "tiara-perpus-t815",
        "label": "Tiara Damansara → Perpustakaan UM (T815)",
        "route_id": "30000016",
        "route_short_name": "T815",
        "stop_id": "12000797",
        "stop_name": "PERPUSTAKAAN UM",
        "landmark_name": "Tiara Damansara",
        "user_lat": 3.1268,
        "user_lon": 101.6378,
        "typical_headway_min": 20,
    },
]
