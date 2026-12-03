"""Open-Meteo weather client with 10-minute caching and KL rain impact multipliers."""

from __future__ import annotations

import time
from typing import Any

import httpx

from .config import OPEN_METEO_URL, WEATHER_CACHE_TTL_SEC

# WMO weather interpretation codes
WMO_LABELS = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Foggy",
    48: "Hazy",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    61: "Light rain",
    63: "Moderate rain",
    65: "Heavy rain",
    80: "Rain showers",
    81: "Moderate showers",
    82: "Heavy showers",
    95: "Thunderstorm",
    96: "Thunderstorm & rain",
    99: "Severe thunderstorm",
}

HEAVY_RAIN_CODES = {63, 65, 81, 82, 95, 96, 99}
LIGHT_RAIN_CODES = {51, 53, 55, 61, 80}


class WeatherService:
    """Fetches current weather & precipitation probability from Open-Meteo with TTL cache."""

    def __init__(self) -> None:
        self._cache: dict[tuple[float, float], tuple[float, dict[str, Any]]] = {}

    def _classify(
        self,
        precipitation_mm: float,
        rain_mm: float,
        weather_code: int,
        precip_prob: int | None,
        temp_c: float | None = None,
        source: str = "open-meteo",
    ) -> dict[str, Any]:
        precip = max(precipitation_mm, rain_mm)
        is_heavy = precip >= 2.0 or weather_code in HEAVY_RAIN_CODES
        is_raining = precip > 0.2 or weather_code in HEAVY_RAIN_CODES or weather_code in LIGHT_RAIN_CODES

        if is_heavy:
            rain_bus_factor = 1.25
            rain_walk_factor = 1.25
            min_extra_walk_sec = 120
            umbrella_alert = True
            advisory = "Heavy rain — KL traffic slowdown (+25%) & bring an umbrella"
            severity = "heavy_rain"
        elif is_raining:
            rain_bus_factor = 1.15
            rain_walk_factor = 1.20
            min_extra_walk_sec = 120
            umbrella_alert = True
            advisory = "Raining — allow extra walking time (+2 min) & bring an umbrella"
            severity = "rain"
        elif precip_prob is not None and precip_prob >= 65:
            rain_bus_factor = 1.0
            rain_walk_factor = 1.0
            min_extra_walk_sec = 0
            umbrella_alert = True
            advisory = f"High rain chance ({precip_prob}%) — pack an umbrella just in case"
            severity = "rain_likely"
        else:
            rain_bus_factor = 1.0
            rain_walk_factor = 1.0
            min_extra_walk_sec = 0
            umbrella_alert = False
            advisory = "Dry conditions — normal walking & bus speeds"
            severity = "clear"

        return {
            "source": source,
            "condition": WMO_LABELS.get(weather_code, "Cloudy"),
            "weather_code": weather_code,
            "temperature_c": round(temp_c, 1) if temp_c is not None else None,
            "precipitation_mm": round(precip, 2),
            "precip_probability_pct": precip_prob,
            "is_raining": is_raining,
            "is_heavy_rain": is_heavy,
            "umbrella_alert": umbrella_alert,
            "rain_bus_factor": rain_bus_factor,
            "rain_walk_factor": rain_walk_factor,
            "min_extra_walk_sec": min_extra_walk_sec,
            "advisory": advisory,
            "severity": severity,
        }

    def get_weather(
        self,
        lat: float,
        lon: float,
        simulate_rain: bool = False,
    ) -> dict[str, Any]:
        if simulate_rain:
            return self._classify(
                precipitation_mm=3.4,
                rain_mm=3.4,
                weather_code=81,
                precip_prob=85,
                temp_c=26.5,
                source="simulated-rain-test",
            )

        key = (round(lat, 2), round(lon, 2))
        now = time.time()
        cached = self._cache.get(key)
        if cached and (now - cached[0]) < WEATHER_CACHE_TTL_SEC:
            return cached[1]

        try:
            params = {
                "latitude": key[0],
                "longitude": key[1],
                "current": "temperature_2m,precipitation,rain,weather_code",
                "hourly": "precipitation_probability",
                "forecast_days": 1,
                "timezone": "Asia/Kuala_Lumpur",
            }
            resp = httpx.get(OPEN_METEO_URL, params=params, timeout=6.0)
            resp.raise_for_status()
            data = resp.json()
            current = data.get("current", {})
            hourly_probs = data.get("hourly", {}).get("precipitation_probability", [])
            # Take near-term probability if available
            precip_prob = int(hourly_probs[0]) if hourly_probs else None

            result = self._classify(
                precipitation_mm=float(current.get("precipitation", 0.0) or 0.0),
                rain_mm=float(current.get("rain", 0.0) or 0.0),
                weather_code=int(current.get("weather_code", 0) or 0),
                precip_prob=precip_prob,
                temp_c=current.get("temperature_2m"),
                source="open-meteo",
            )
            self._cache[key] = (now, result)
            return result
        except Exception:
            fallback = self._classify(
                precipitation_mm=0.0,
                rain_mm=0.0,
                weather_code=2,
                precip_prob=None,
                temp_c=None,
                source="fallback-unavailable",
            )
            fallback["advisory"] = "Weather API temporarily unavailable — using dry baseline"
            return fallback
