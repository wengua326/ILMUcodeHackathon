"""Natural-language AI Commute Scheduler & Gap-Alert Assistant.

LLM (optional, OpenAI-compatible) is a STRUCTURED INTENT PARSER ONLY: it never
invents bus times or stops. All real planning comes from TripPlanner (GTFS
Static + Live GPS + OSRM + Open-Meteo). A deterministic EN/BM/Manglish local
fallback parser guarantees zero-crash operation when no LLM key is configured.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from .config import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, MYT
from .gtfs_realtime import GTFSRealtimeClient
from .gtfs_static import GTFSStaticStore
from .trip_planner import TripPlanner, _fmt_hm
from .walking import haversine_m
from .weather import WeatherService

logger = logging.getLogger(__name__)

# Commuter origins and destinations must fall within 350m of a station on the route
MAX_STATION_RADIUS_M = 350.0

# Common UM / route aliases → stop names (matched case-insensitively)
PLACE_ALIASES: dict[str, str] = {
    "perpus": "PERPUSTAKAAN UM",
    "perpustakaan": "PERPUSTAKAAN UM",
    "library": "PERPUSTAKAAN UM",
    "fcsit": "FAKULTI SAINS KOMPUTER",
    "fsktm": "FAKULTI SAINS KOMPUTER",
    "computer": "FAKULTI SAINS KOMPUTER",
    "kk1": "KOLEJ KEDIAMAN PERTAMA",
    "kk4": "KOLEJ KEDIAMAN KEEMPAT",
    "kk5": "KOLEJ KEDIAMAN KELIMA",
    "kk8": "KOLEJ KEDIAMAN KELIMA",  # best-effort; fuzzy stop match refines
    "kk10": "KOLEJ KEDIAMAN KESEPULUH",
    "kk12": "KOLEJ KEDIAMAN KELIMA",
    "kk13": "KOLEJ KEDIAMAN KESEPULUH",
    "phileo": "MRT PHILEO DAMANSARA PINTU A",
    "mrt phileo": "MRT PHILEO DAMANSARA PINTU A",
    "lrt universiti": "KL1440 LRT UNIVERSITI (TIMUR)",
    "pantai hillpark": "CENTRIO PANTAI HILLPARK",
    "kl gateway": "KL1397 FLAT PKNS KERINCHI/KL GATEWAY",
    "dtc": "DEWAN TUNKU CANSELOR",
    "dewan tunku canselor": "DEWAN TUNKU CANSELOR",
    "pasum": "PUSAT ASASI SAINS",
    "engineering": "FAKULTI KEJURUTERAAN",
    "fk": "FAKULTI KEJURUTERAAN",
}

# Coordinate-backed UM & Klang Valley landmarks (never rely on flaky external geocode)
KNOWN_LANDMARKS: dict[str, dict[str, Any]] = {
    "universiti malaya central": {"name": "UM Central", "lat": 3.1209, "lon": 101.6538},
    "um central": {"name": "UM Central", "lat": 3.1209, "lon": 101.6538},
    "um sentral": {"name": "UM Central", "lat": 3.1209, "lon": 101.6538},
    "dewan tunku canselor": {"name": "Dewan Tunku Canselor (DTC)", "lat": 3.1219, "lon": 101.6572},
    "dtc": {"name": "Dewan Tunku Canselor (DTC)", "lat": 3.1219, "lon": 101.6572},
    "chancellery": {"name": "Bangunan Canseleri UM", "lat": 3.1214, "lon": 101.6552},
    "canseleri": {"name": "Bangunan Canseleri UM", "lat": 3.1214, "lon": 101.6552},
    "perpustakaan um": {"name": "Perpustakaan UM", "lat": 3.1211, "lon": 101.6536},
    "um library": {"name": "Perpustakaan UM", "lat": 3.1211, "lon": 101.6536},
    "pusat sukan": {"name": "Pusat Sukan UM", "lat": 3.1247, "lon": 101.6519},
    "ppum": {"name": "PPUM / UMMC", "lat": 3.1128, "lon": 101.6534},
    "ummc": {"name": "PPUM / UMMC", "lat": 3.1128, "lon": 101.6534},
    "lrt universiti": {"name": "LRT Universiti", "lat": 3.1140, "lon": 101.6622},
    "kl gateway": {"name": "KL Gateway Mall", "lat": 3.1133, "lon": 101.6625},
    "pantai hillpark": {"name": "Centrio Pantai Hillpark", "lat": 3.1083, "lon": 101.6657},
    "mrt phileo": {"name": "MRT Phileo Damansara", "lat": 3.1284, "lon": 101.6427},
    "phileo damansara": {"name": "MRT Phileo Damansara", "lat": 3.1284, "lon": 101.6427},
    "eastin": {"name": "Eastin Hotel", "lat": 3.1283, "lon": 101.6429},
    "mahsa": {"name": "MAHSA University", "lat": 3.1170, "lon": 101.6498},
    "tiara damansara": {"name": "Tiara Damansara", "lat": 3.1275, "lon": 101.6390},
}

_GENERIC_STOP_TOKENS = {
    "um",
    "kl",
    "pj",
    "jalan",
    "jln",
    "universiti",
    "malaya",
    "bus",
    "stop",
    "stesen",
}

DEPART_CONNECTORS = re.compile(
    r"(?:\band\s+back\b|\bback\s+to\b|\bbalik\b|\breturn\s+to\b)", re.IGNORECASE
)

# English + BM/Manglish time patterns -> HH:MM (24h)
# Order matters: BM dayparts and am/pm first — otherwise '4.30 petang' matches
# the bare 24h pattern as 04:30. The 24h form requires a 2-digit hour >= 10.
TIME_PATTERNS: list[tuple[re.Pattern, str]] = [
    # 10am / 5pm / 8.30am / 4.30pm / 530pm / 1030am
    (re.compile(r"\b(\d{1,2})(?:[.:]?(\d{2}))?\s*(am|pm)\b", re.IGNORECASE), "ampm"),
    # kul 10 pagi / 5 petang / 8 malam / 12 tengah hari / 9 pagi
    (
        re.compile(
            r"(?:kul|cuca?k|lebih\s+kurang)?\s*(\d{1,2})(?:[.:](\d{2}))?\s*"
            r"(pagi|petang|malam|tengah\s+hari|tengahari)",
            re.IGNORECASE,
        ),
        "bm",
    ),
    # 24h: 14:20 / 16.45 (two-digit hour only, so '4.30 petang' isn't eaten)
    (re.compile(r"\b(\d{2})[:.](\d{2})\b"), "direct"),
]

DEPART_AROUND_WORDS = re.compile(
    r"\b(roughly|around|about|approximately|lebih\s+kurang|leave\s+at)\b", re.IGNORECASE
)


# ---------------------------------------------------------------------------
# Local deterministic fallback parser (EN / BM / Manglish)
# ---------------------------------------------------------------------------
def _parse_time_token(text: str) -> tuple[str, str] | None:
    """Extract the first (HH:MM, matcher-type) from text."""
    for pattern, kind in TIME_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        hour = int(m.group(1))
        minute = int(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) else 0
        if kind == "direct":
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{hour:02d}:{minute:02d}", kind
            continue
        if kind == "ampm":
            meridiem = m.group(3).lower()
            if meridiem == "pm" and hour < 12:
                hour += 12
            elif meridiem == "am" and hour == 12:
                hour = 0
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{hour:02d}:{minute:02d}", kind
        if kind == "bm":
            daypart = m.group(3).lower().replace(" ", "")
            if "petang" in daypart or "malam" in daypart:
                if hour < 12:
                    hour += 12
            elif "tengahhari" in daypart:
                hour = 12 if hour != 12 else 12
            # pagi stays as-is
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{hour:02d}:{minute:02d}", kind
    return None


def _strip_time(text: str) -> str:
    out = text
    for pattern, _kind in TIME_PATTERNS:
        out = pattern.sub(" ", out)
    out = re.sub(
        r"\b(kul|cuca?k|lebih\s+kurang|roughly|around|about|approximately|at|by|before|"
        r"pagi|petang|malam|tengah\s+hari|am|pm|nak|pergi|go|to|take|the|leave)\b",
        " ",
        out,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", out).strip(" ,.-")


def _extract_route_hint(text: str) -> str | None:
    m = re.search(r"\b([TU]\d{2,4})\b", text, re.IGNORECASE)
    return m.group(1).upper() if m else None


def local_parse_prompt(prompt: str) -> dict[str, Any]:
    """Deterministic EN/BM/Manglish parser → structured leg intents."""
    # Split into legs on connectors / semicolons / 'then'
    parts = re.split(r"[;,]|\bthen\b|\band\s+back\b|\bback\s+to\b|\bbalik\b|\breturn\s+to\b",
                     prompt, flags=re.IGNORECASE)
    # 'back to X' style: the connector eats the 'to'; rebuild intent manually
    raw_legs = [p.strip() for p in parts if p.strip()]

    # If splitting produced a leading fragment without a time (e.g. 'I want to go
    # Perpustakaan UM at 10am, back to KK8 around 5pm' splits cleanly), merge any
    # fragment that has no time into the next one.
    legs_src: list[str] = []
    for frag in raw_legs:
        has_time = _parse_time_token(frag) is not None
        if not has_time and legs_src:
            # fragment belongs to the PREVIOUS leg as extra context (rare)
            legs_src[-1] += f" {frag}"
        elif not has_time and not legs_src:
            # leading preamble like 'I want to' — drop if no destination words
            if len(frag.split()) <= 3:
                continue
            legs_src.append(frag)
        else:
            legs_src.append(frag)

    if not legs_src:
        legs_src = [prompt]

    # Special handling: connectors like 'balik'/'back to' mark RETURN legs
    return_legs = []
    lower_prompt = prompt.lower()
    is_return_after = re.search(r"(back\s+to|balik|return\s+to)", lower_prompt)

    legs: list[dict[str, Any]] = []
    for i, frag in enumerate(legs_src):
        time_tok = _parse_time_token(frag)
        target_time = time_tok[0] if time_tok else None
        place_text = _strip_time(frag)

        # destination: text after removing route hint
        route_hint = _extract_route_hint(frag)
        if route_hint:
            place_text = re.sub(rf"\b{route_hint}\b", " ", place_text, flags=re.IGNORECASE)
            place_text = re.sub(r"\s+", " ", place_text).strip()

        # Time type: 'by/before/at' → arrive_by; 'roughly/around/leave' → depart_around
        time_type = "arrive_by"
        if DEPART_AROUND_WORDS.search(frag):
            time_type = "depart_around"
        elif i > 0 and (is_return_after or DEPART_CONNECTORS.search(prompt)):
            time_type = "depart_around"

        destination_query = place_text if place_text else None
        label = "Outbound" if i == 0 else f"Leg {i + 1}"
        if i > 0 and is_return_after:
            label = "Return"

        legs.append(
            {
                "label": label,
                "origin_query": None,
                "destination_query": destination_query,
                "target_time": target_time,
                "time_type": time_type if target_time else "depart_around",
                "route_hint": route_hint,
            }
        )

    # Leg chaining: Leg 2's omitted origin = Leg 1's destination
    for i in range(1, len(legs)):
        if not legs[i]["origin_query"]:
            legs[i]["origin_query"] = legs[0]["destination_query"]
    return {"parser_source": "local-fallback", "legs": legs}


# ---------------------------------------------------------------------------
# Optional LLM intent parser (strict JSON; falls back to local on ANY error)
# ---------------------------------------------------------------------------
LLM_SYSTEM_PROMPT = (
    "You are a strict intent parser for a Malaysian bus commute app. "
    "Extract trip legs from the user's EN/BM/Manglish text. NEVER invent bus times, "
    "stop names, or headways — only restructure what the user said. "
    'Return JSON: {"legs":[{"label":str,"origin_query":str|null,'
    '"destination_query":str|null,"target_time":"HH:MM" 24-hour|null,'
    '"time_type":"arrive_by"|"depart_around","route_hint":str|null}]}. '
    "Time type: 'by/before/at <time>' -> arrive_by; "
    "'around/roughly/leave at <time>' -> depart_around. "
    "For a return leg with omitted origin, set origin_query to null. "
    "If the user gives no time, use null."
)


def llm_parse_prompt(prompt: str) -> dict[str, Any] | None:
    if not LLM_API_KEY or not LLM_BASE_URL:
        return None
    try:
        resp = httpx.post(
            f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}"},
            json={
                "model": LLM_MODEL or "gpt-4o-mini",
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": LLM_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
            },
            timeout=8.0,
        )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        legs = parsed.get("legs")
        if not isinstance(legs, list) or not legs:
            return None
        normalized = []
        for leg in legs:
            if not isinstance(leg, dict):
                return None
            tt = leg.get("target_time")
            if tt is not None and not re.match(r"^\d{2}:\d{2}$", str(tt)):
                return None
            normalized.append(
                {
                    "label": str(leg.get("label") or f"Leg {len(normalized) + 1}"),
                    "origin_query": leg.get("origin_query"),
                    "destination_query": leg.get("destination_query"),
                    "target_time": tt,
                    "time_type": leg.get("time_type") if leg.get("target_time") else "depart_around",
                    "route_hint": leg.get("route_hint"),
                }
            )
        return {"parser_source": "llm", "legs": normalized}
    except Exception as exc:
        logger.info("LLM parse unavailable, using local fallback: %s", exc)
        return None


def parse_prompt(prompt: str) -> dict[str, Any]:
    """LLM first (if configured), deterministic local fallback always."""
    result = llm_parse_prompt(prompt)
    if result:
        # still chain legs if the LLM left origins null
        for i in range(1, len(result["legs"])):
            if not result["legs"][i]["origin_query"]:
                result["legs"][i]["origin_query"] = result["legs"][0]["destination_query"]
        return result
    return local_parse_prompt(prompt)


# ---------------------------------------------------------------------------
# Place resolution (route stops fuzzy match → aliases → Nominatim)
# ---------------------------------------------------------------------------
def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def resolve_place(
    query: str,
    route_stops: list[dict[str, Any]],
    planner: TripPlanner,
) -> dict[str, Any] | None:
    """Resolve a place phrase to {lat, lon, name, stop_id?} using local data first."""
    if not query:
        return None
    q = query.strip().lower()
    q_tokens = _tokenize(q)

    # 1. Alias table (perpus, fcsit, kk8, phileo...): match the alias's TARGET
    # stop name as a substring against route stops (e.g. 'fcsit' ->
    # 'FAKULTI SAINS KOMPUTER').
    for alias, target in PLACE_ALIASES.items():
        if alias in q:
            target_lower = target.lower()
            for s in route_stops:
                name = (s.get("stop_name") or s.get("name") or "").lower()
                if target_lower in name or name in target_lower:
                    return _stop_to_place(s)
            # target not on this route: fall through to known landmarks/fuzzy/geocode
            break

    # 1b. Known UM / Klang Valley landmarks with verified coordinates (longest key first)
    for key in sorted(KNOWN_LANDMARKS, key=len, reverse=True):
        if key in q or q in key:
            lm = KNOWN_LANDMARKS[key]
            return {"lat": lm["lat"], "lon": lm["lon"], "name": lm["name"], "stop_id": None}

    # 2. Fuzzy token match against route stops (require distinctive token overlap)
    distinctive_q = q_tokens - _GENERIC_STOP_TOKENS
    best = None
    best_score = 0
    for s in route_stops:
        name = (s.get("stop_name") or s.get("name") or "").lower()
        tokens = _tokenize(name)
        dist_overlap = len(distinctive_q & tokens)
        total_overlap = len(q_tokens & tokens)
        score = dist_overlap * 10 + total_overlap
        if dist_overlap > 0 and score > best_score:
            best_score = score
            best = s
    if best and best_score >= 10:
        return _stop_to_place(best)

    # 3. Nominatim geocode (KL/PJ bounded)
    try:
        results = planner.geocode(query, limit=1)
        if results:
            r = results[0]
            return {"lat": r["lat"], "lon": r["lon"], "name": r["name"], "stop_id": None}
    except Exception as exc:
        logger.warning("geocode fallback failed for %r: %s", query, exc)
    return None


def nearest_stop_distance_m(
    lat: float,
    lon: float,
    route_stops: list[dict[str, Any]],
) -> tuple[float, dict[str, Any] | None]:
    """Return (distance_m, nearest_stop_dict) between (lat, lon) and route_stops."""
    if not route_stops:
        return float("inf"), None
    best_stop = min(
        route_stops,
        key=lambda s: haversine_m(lat, lon, float(s["lat"]), float(s["lon"])),
    )
    dist = haversine_m(lat, lon, float(best_stop["lat"]), float(best_stop["lon"]))
    return dist, best_stop


def _stop_to_place(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "lat": s.get("lat"),
        "lon": s.get("lon"),
        "name": s.get("stop_name") or s.get("name"),
        "stop_id": s.get("stop_id"),
    }


# ---------------------------------------------------------------------------
# Dynamic planning engine (arrive_by back-solve / depart_around window / gaps)
# ---------------------------------------------------------------------------
class AIScheduler:
    def __init__(
        self,
        gtfs: GTFSStaticStore,
        rt: GTFSRealtimeClient,
        planner: TripPlanner,
        weather: WeatherService,
    ) -> None:
        self.gtfs = gtfs
        self.rt = rt
        self.planner = planner
        self.weather = weather

    def plan_leg(
        self,
        route_id: str,
        leg: dict[str, Any],
        origin: dict[str, Any],
        now_ts: int,
        simulate_rain: bool = False,
        min_target_ts: int = 0,
    ) -> dict[str, Any]:
        """Compute the real plan for one leg: boarding stop, bus, leave time, gap."""
        # Resolve destination directly via stop_id when selected from picker, else via name/geocode
        route_stops = [
            {"stop_id": s.stop_id, "stop_name": s.stop_name, "lat": s.lat, "lon": s.lon}
            for shid in self.gtfs.route_shapes.get(route_id, [])
            for s in self.gtfs.shape_stops.get(shid, [])
        ]
        dest_stop_id = leg.get("destination_stop_id")
        dest = None
        if dest_stop_id:
            stop_obj = self.gtfs.stops.get(dest_stop_id)
            if stop_obj:
                dest = {
                    "lat": stop_obj["lat"],
                    "lon": stop_obj["lon"],
                    "name": stop_obj["stop_name"],
                    "stop_id": stop_obj["stop_id"],
                }
        if dest is None:
            dest = resolve_place(leg.get("destination_query") or "", route_stops, self.planner)
        if dest is None:
            return {"error": f"Could not resolve destination: {leg.get('destination_query')!r}"}

        route_short = self.gtfs.routes.get(route_id, {}).get("route_short_name", route_id)
        origin_dist_m, nearest_origin = nearest_stop_distance_m(
            float(origin["lat"]), float(origin["lon"]), route_stops
        )
        if origin_dist_m > MAX_STATION_RADIUS_M:
            nearest_name = nearest_origin["stop_name"] if nearest_origin else "stop"
            return {
                "error": (
                    f"Starting point is {round(origin_dist_m)}m from the nearest Route {route_short} "
                    f"stop ({nearest_name}). Only locations within 350m of a station on the route are supported."
                )
            }

        dest_dist_m, nearest_dest = nearest_stop_distance_m(
            float(dest["lat"]), float(dest["lon"]), route_stops
        )
        if dest_dist_m > MAX_STATION_RADIUS_M:
            nearest_name = nearest_dest["stop_name"] if nearest_dest else "stop"
            return {
                "error": (
                    f"{dest['name']} is {round(dest_dist_m)}m from the nearest Route {route_short} "
                    f"stop ({nearest_name}). Destinations must be within 350m of a station on the route."
                )
            }

        weather_info = self.weather.get_weather(
            origin["lat"], origin["lon"], simulate_rain=simulate_rain
        )

        # Base plan from the real TripPlanner (optimal boarding stop etc.)
        best = self.planner.find_best_plan(
            route_id,
            origin["lat"],
            origin["lon"],
            dest_lat=dest["lat"],
            dest_lon=dest["lon"],
        )
        if best is None:
            return {"error": "No plannable route geometry for this leg"}

        board = best["boarding_stop"]
        raw_walk_sec = float(best["walk_to_board"]["base_walk_sec"])
        walk_sec = max(
            raw_walk_sec * weather_info["rain_walk_factor"],
            raw_walk_sec + weather_info["min_extra_walk_sec"],
        )
        ride_sec = (best.get("bus_ride_sec") or 900) * weather_info["rain_bus_factor"]
        walk_alight = best.get("walk_from_alight")
        alight_walk_sec = 0.0
        if walk_alight:
            raw_a = float(walk_alight["base_walk_sec"])
            alight_walk_sec = max(
                raw_a * weather_info["rain_walk_factor"],
                raw_a + weather_info["min_extra_walk_sec"],
            )

        target_time = leg.get("target_time")
        time_type = leg.get("time_type") or "arrive_by"

        dt_now = datetime.fromtimestamp(now_ts, tz=MYT)
        depart_midnight = int(dt_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        if target_time:
            hh, mm = target_time.split(":")
            target_sec = int(hh) * 3600 + int(mm) * 60
            target_ts = depart_midnight + target_sec
            if target_ts < now_ts - 300:
                # clearly past: tomorrow — advance the bus-lookup midnight too,
                # so today's departures are never compared against tomorrow's target
                target_ts += 86400
                depart_midnight += 86400
            # Chained-leg day guard: a later leg keeps its own clock time but
            # never lands before the previous leg (an HH:MM string alone cannot
            # carry the day). 'roughly 5pm' after a tomorrow-10am outbound
            # becomes tomorrow 17:00 — same time, correct day.
            if min_target_ts and target_ts < min_target_ts:
                floor_midnight = int(
                    datetime.fromtimestamp(min_target_ts, tz=MYT)
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                    .timestamp()
                )
                bumped = floor_midnight + target_sec
                if bumped < min_target_ts:
                    bumped += 86400
                target_ts = bumped
                depart_midnight = floor_midnight + (86400 if bumped >= floor_midnight + 86400 else 0)
        else:
            target_ts = now_ts
            time_type = "depart_around"

        # Scheduled departures at this boarding stop (today's services)
        service_ids = self.gtfs.get_active_service_ids(target_ts)
        board_seq = int(board["stop_sequence"])
        deps_all = self._scheduled_deps(route_id, board_seq, board["stop_id"], service_ids)

        # Never pick a bus that arrives before the user can physically walk to the stop
        earliest_catchable_ts = now_ts + int(walk_sec)

        if time_type == "arrive_by":
            # Back-solve: find the LATEST catchable bus whose arrival at destination <= target
            chosen_dep_ts = None
            next_bus_ts = None
            for dep_sec in deps_all:
                dep_ts = depart_midnight + dep_sec
                if dep_ts < earliest_catchable_ts:
                    continue
                arrival_ts = dep_ts + ride_sec + alight_walk_sec
                if arrival_ts <= target_ts:
                    chosen_dep_ts = dep_ts  # keep extending (deps sorted ascending)
                elif chosen_dep_ts is not None:
                    next_bus_ts = dep_ts
                    break
            if chosen_dep_ts is None and deps_all:
                # no catchable bus arrives in time: earliest catchable departure
                floor_ts = max(target_ts, earliest_catchable_ts)
                for dep_sec in deps_all:
                    dep_ts = depart_midnight + dep_sec
                    if dep_ts >= floor_ts:
                        chosen_dep_ts = dep_ts
                        break
                if chosen_dep_ts is not None:
                    idx = [depart_midnight + d for d in deps_all].index(chosen_dep_ts)
                    if idx + 1 < len(deps_all):
                        next_bus_ts = depart_midnight + deps_all[idx + 1]
        else:
            # depart_around: window [max(target - 15 min, earliest_catchable), ...]
            window_start = max(target_ts - 15 * 60, earliest_catchable_ts)
            window_end = max(target_ts + 60 * 60, window_start + 60 * 60)
            chosen_dep_ts = None
            next_bus_ts = None
            for dep_sec in deps_all:
                dep_ts = depart_midnight + dep_sec
                if window_start <= dep_ts <= window_end:
                    if chosen_dep_ts is None:
                        chosen_dep_ts = dep_ts
                    else:
                        next_bus_ts = dep_ts
                        break
                elif chosen_dep_ts is not None and dep_ts > window_end:
                    next_bus_ts = dep_ts
                    break
            if chosen_dep_ts is None and deps_all:
                # fall back: first catchable departure after the window start
                for dep_sec in deps_all:
                    dep_ts = depart_midnight + dep_sec
                    if dep_ts >= window_start:
                        chosen_dep_ts = dep_ts
                        break
                if chosen_dep_ts is not None:
                    idx = [depart_midnight + d for d in deps_all].index(chosen_dep_ts)
                    if idx + 1 < len(deps_all):
                        next_bus_ts = depart_midnight + deps_all[idx + 1]

        # Live re-evaluation if within 45 min — skip buses arriving before walk_sec
        match_type = "Scheduled · Rapid KL Timetable"
        bus_plate = None
        live_ts = None
        if chosen_dep_ts is not None and abs(chosen_dep_ts - now_ts) <= 45 * 60:
            live = self._live_bus_for(
                route_id, best, now_ts, weather_info, min_eta_sec=max(15.0, walk_sec)
            )
            if live:
                match_type = "Live GPS"
                bus_plate = live["license_plate"]
                live_ts = live["eta_ts"]

        bus_ts = live_ts or chosen_dep_ts
        if bus_ts is None:
            return {"error": "No scheduled departures found at the boarding stop today"}

        # Ensure next_bus_ts is strictly after the selected bus_ts
        if next_bus_ts is not None and next_bus_ts <= bus_ts:
            next_bus_ts = None
            for dep_sec in deps_all:
                dep_ts = depart_midnight + dep_sec
                if dep_ts > bus_ts + 60:
                    next_bus_ts = dep_ts
                    break

        # Walk + 5 min safety buffer, clamped so Leave-By is NEVER in the past
        raw_leave_ts = int(bus_ts - walk_sec - 300)
        recommended_leave_ts = (
            min(bus_ts - 1, max(now_ts, raw_leave_ts)) if bus_ts > now_ts else now_ts
        )
        gap_to_next_min = None
        gap_warning = None
        if next_bus_ts is not None:
            gap_to_next_min = round((next_bus_ts - bus_ts) / 60.0)
            if gap_to_next_min >= 12:
                gap_warning = (
                    f"Leave by {_fmt_hm(recommended_leave_ts)} for the {_fmt_hm(bus_ts)} bus — "
                    f"if you miss it, the next bus isn't until {_fmt_hm(next_bus_ts)} "
                    f"(+{gap_to_next_min} min wait)."
                )

        # Status classification
        delta = recommended_leave_ts - now_ts
        if delta <= 0:
            status = "leave_now"
        elif delta <= 15 * 60:
            status = "get_ready"
        else:
            status = "upcoming"

        return {
            "leg_label": leg.get("label", "Leg"),
            "origin": {"lat": origin["lat"], "lon": origin["lon"], "name": origin.get("name")},
            "destination": dest,
            "boarding_stop_id": board["stop_id"],
            "boarding_stop_name": board["stop_name"],
            "boarding_lat": board["lat"],
            "boarding_lon": board["lon"],
            "alighting_stop_id": (
                best["alighting_stop"]["stop_id"] if best.get("alighting_stop") else None
            ),
            "alighting_stop_name": (
                best["alighting_stop"]["stop_name"] if best.get("alighting_stop") else dest["name"]
            ),
            "alight_walk_min": round(alight_walk_sec / 60.0) if best.get("walk_from_alight") else 0,
            "alight_walk_m": (
                round(best["walk_from_alight"]["distance_m"]) if best.get("walk_from_alight") else 0
            ),
            "target_time_myt": target_time,
            "time_type": time_type,
            "recommended_leave_ts": recommended_leave_ts,
            "recommended_leave_myt": _fmt_hm(recommended_leave_ts),
            "bus_departure_ts": bus_ts,
            "bus_departure_myt": _fmt_hm(bus_ts),
            "next_bus_myt": _fmt_hm(next_bus_ts) if next_bus_ts else None,
            "gap_to_next_min": gap_to_next_min,
            "gap_warning": gap_warning,
            "match_type": match_type,
            "bus_plate": bus_plate,
            "status": status,
            "ride_sec": round(ride_sec),
            "walk_sec": round(walk_sec),
        }

    def pick_best_route(
        self,
        candidate_route_ids: list[str],
        dest_query: str,
        origin: dict[str, Any],
        default_route_id: str,
    ) -> str:
        """Choose the route whose stops come closest to the destination & origin."""
        if not dest_query or not candidate_route_ids:
            return default_route_id

        combined_stops: list[dict[str, Any]] = []
        route_stops_map: dict[str, list[dict[str, Any]]] = {}
        for rid in candidate_route_ids:
            stops = [
                {"stop_id": s.stop_id, "stop_name": s.stop_name, "lat": s.lat, "lon": s.lon}
                for shid in self.gtfs.route_shapes.get(rid, [])
                for s in self.gtfs.shape_stops.get(shid, [])
            ]
            route_stops_map[rid] = stops
            combined_stops.extend(stops)

        dest = resolve_place(dest_query, combined_stops, self.planner)
        if dest is None or dest.get("lat") is None or dest.get("lon") is None:
            return default_route_id

        metrics: dict[str, tuple[float, float, float]] = {}
        for rid in candidate_route_ids:
            stops = route_stops_map.get(rid) or []
            if not stops:
                continue
            dest_d = min(haversine_m(dest["lat"], dest["lon"], s["lat"], s["lon"]) for s in stops)
            origin_d = min(haversine_m(origin["lat"], origin["lon"], s["lat"], s["lon"]) for s in stops)
            score = dest_d + 0.5 * origin_d
            metrics[rid] = (score, dest_d, origin_d)

        if default_route_id not in metrics:
            return min(metrics, key=lambda r: metrics[r][0]) if metrics else default_route_id

        default_dest_d = metrics[default_route_id][1]
        best_rid = min(metrics, key=lambda r: metrics[r][0])
        if best_rid != default_route_id:
            _, best_dest_d, best_origin_d = metrics[best_rid]
            if default_dest_d > MAX_STATION_RADIUS_M and best_dest_d <= MAX_STATION_RADIUS_M and best_origin_d <= MAX_STATION_RADIUS_M:
                return best_rid
            if (default_dest_d - best_dest_d) >= 200.0 and best_origin_d <= 1500.0:
                return best_rid
        return default_route_id

    def _scheduled_deps(
        self, route_id: str, stop_sequence: int, stop_id: str, service_ids: list[str]
    ) -> list[int]:
        """Sorted scheduled departure seconds-of-day at (seq, stop)."""
        from .gtfs_static import _hms_to_sec

        out: set[int] = set()
        for tid, trip in self.gtfs.trips.items():
            if trip["route_id"] != route_id:
                continue
            if trip["service_id"] not in service_ids:
                continue
            rows = self.gtfs.trip_stop_times.get(tid)
            if not rows:
                continue
            for seq, sid, _arr, dep in rows:
                if seq == stop_sequence and sid == stop_id:
                    sec = _hms_to_sec(dep or _arr)
                    if sec >= 0:
                        out.add(sec)
                    break
        return sorted(out)

    def _live_bus_for(
        self,
        route_id: str,
        best: dict[str, Any],
        now_ts: int,
        weather_info: dict[str, Any],
        min_eta_sec: float = 15.0,
    ) -> dict[str, Any] | None:
        """Find a live approaching bus for the leg's boarding stop (within 45 min)."""
        from .eta_engine import compute_effective_speed, is_kl_peak_hour
        from .config import (
            DWELL_TIME_PER_STOP_SEC,
            OFFPEAK_BASE_SPEED_KMH,
            PEAK_BASE_SPEED_KMH,
            STALE_GPS_THRESHOLD_SEC,
        )
        from .gtfs_realtime import is_ended_trip_ghost

        board = best["boarding_stop"]
        shape_id = best.get("shape_id")
        candidates = []
        for v in self.rt.latest_vehicles:
            if v.route_id != route_id or v.is_replay:
                continue
            if is_ended_trip_ghost(self.gtfs, v, self.rt.get_rolling_speed_kmh(v.vehicle_id), now_ts):
                continue
            shape_v = self.gtfs.resolve_shape_for_vehicle(v.trip_id, v.route_id, v.lat, v.lon)
            if shape_id and shape_v != shape_id:
                continue
            d_bus, cross = self.gtfs.project_point_onto_shape(shape_v, v.lat, v.lon)
            if cross > 400.0 or d_bus > board["dist_along_shape_m"] + 40.0:
                continue
            ping_age = max(0, now_ts - v.timestamp)
            if ping_age > STALE_GPS_THRESHOLD_SEC:
                continue
            d_remaining = max(0.0, board["dist_along_shape_m"] - d_bus)
            v_roll = self.rt.get_rolling_speed_kmh(v.vehicle_id)
            v_base = PEAK_BASE_SPEED_KMH if is_kl_peak_hour(now_ts) else OFFPEAK_BASE_SPEED_KMH
            v_eff, _ = compute_effective_speed(v_roll, v_base)
            n_stops = sum(
                1
                for s in self.gtfs.shape_stops.get(shape_v, [])
                if (d_bus + 30.0) < s.dist_along_shape_m < (board["dist_along_shape_m"] - 20.0)
            )
            eta_sec = max(
                15.0,
                (d_remaining / (v_eff / 3.6)) * weather_info["rain_bus_factor"]
                + n_stops * DWELL_TIME_PER_STOP_SEC
                - ping_age,
            )
            if eta_sec < min_eta_sec:
                continue
            candidates.append({"license_plate": v.license_plate, "eta_ts": int(now_ts + eta_sec)})
        candidates.sort(key=lambda c: c["eta_ts"])
        return candidates[0] if candidates else None
