"""Walking time estimation via OSRM public foot routing with Haversine fallback."""

from __future__ import annotations

import math
import time
from typing import Any

import httpx

from .config import OSRM_FOOT_URL

EARTH_RADIUS_M = 6371000.0
FALLBACK_ROAD_FACTOR = 1.3
FALLBACK_WALK_SPEED_MPS = 1.25  # ~4.5 km/h
WALK_CACHE_TTL_SEC = 1800  # 30 minutes


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _fallback_geometry(
    user_lat: float, user_lon: float, stop_lat: float, stop_lon: float
) -> list[list[float]]:
    return [[round(user_lat, 6), round(user_lon, 6)], [round(stop_lat, 6), round(stop_lon, 6)]]


class WalkingService:
    """Computes walking distance, duration, and road geometry from user location to a bus stop."""

    def __init__(self) -> None:
        self._cache: dict[tuple[float, float, float, float], tuple[float, dict[str, Any]]] = {}

    def estimate_walk(
        self,
        user_lat: float,
        user_lon: float,
        stop_lat: float,
        stop_lon: float,
    ) -> dict[str, Any]:
        straight_m = haversine_m(user_lat, user_lon, stop_lat, stop_lon)
        if straight_m < 15.0:
            return {
                "distance_m": round(straight_m),
                "base_walk_sec": 15,
                "source": "at-stop",
                "walk_geometry": _fallback_geometry(user_lat, user_lon, stop_lat, stop_lon),
            }

        key = (
            round(user_lat, 4),
            round(user_lon, 4),
            round(stop_lat, 4),
            round(stop_lon, 4),
        )
        now = time.time()
        cached = self._cache.get(key)
        if cached and (now - cached[0]) < WALK_CACHE_TTL_SEC:
            return cached[1]

        try:
            url = f"{OSRM_FOOT_URL}/{user_lon},{user_lat};{stop_lon},{stop_lat}"
            resp = httpx.get(
                url,
                params={"overview": "simplified", "geometries": "geojson"},
                timeout=4.5,
            )
            resp.raise_for_status()
            data = resp.json()
            routes = data.get("routes") or []
            if data.get("code") == "Ok" and routes:
                dist_m = float(routes[0]["distance"])
                # OSRM foot profile duration can sometimes be optimistic or car-biased on public server;
                # use realistic 1.25 m/s walking speed anchored to OSRM pedestrian distance.
                dur_sec = max(float(routes[0]["duration"]), dist_m / FALLBACK_WALK_SPEED_MPS)
                # Guard against bizarre OSRM highway detours (> 3x straight line for short walks)
                if dist_m <= max(straight_m * 2.8, 350.0):
                    # GeoJSON coordinates are [lon, lat] -> convert to Leaflet [lat, lon]
                    coords = (
                        routes[0]
                        .get("geometry", {})
                        .get("coordinates", [])
                    )
                    geometry = [
                        [round(c[1], 6), round(c[0], 6)] for c in coords if len(c) >= 2
                    ]
                    if len(geometry) < 2:
                        geometry = _fallback_geometry(
                            user_lat, user_lon, stop_lat, stop_lon
                        )
                    result = {
                        "distance_m": round(dist_m),
                        "base_walk_sec": round(dur_sec),
                        "source": "osrm-foot",
                        "walk_geometry": geometry,
                    }
                    self._cache[key] = (now, result)
                    return result
        except Exception:
            pass

        est_dist_m = straight_m * FALLBACK_ROAD_FACTOR
        est_sec = est_dist_m / FALLBACK_WALK_SPEED_MPS
        result = {
            "distance_m": round(est_dist_m),
            "base_walk_sec": round(est_sec),
            "source": "haversine-fallback",
            "walk_geometry": _fallback_geometry(user_lat, user_lon, stop_lat, stop_lon),
        }
        self._cache[key] = (now, result)
        return result
