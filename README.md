<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="JomBas — Live Rapid KL Smart Commute Assistant for Universiti Malaya routes T815 and T789 showing a white-cased campus transit loop and a live 13:44 Leave by departure card">
</p>

<p align="center">
  <a href="https://jombas.onrender.com"><strong>Live App (Zero Login)</strong></a> ·
  <a href="#see-it-in-action">Live UI</a> ·
  <a href="#what-jombas-solves">Capabilities</a> ·
  <a href="#field-tested-campus-iterations">Field Iterations</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#api-reference">API</a>
</p>

**JomBas** — **Built with ILMUcode** for **ILMUcode: Jom Bina Hackathon** (YTL AI Labs) — is a zero-login, map-first bus commute assistant for Universiti Malaya and Rapid KL commuters riding **T815** (*MRT Phileo Damansara ⇄ Universiti Malaya*) and **T789** (*LRT Universiti ⇄ Universiti Malaya via Pantai Hillpark*). Try it live at **[https://jombas.onrender.com](https://jombas.onrender.com)**: instead of showing raw ETAs without context, it combines official **Rapid KL GTFS-RT GPS**, **Open-Meteo** rain impact, and **OSRM** walking times to tell you the exact minute to leave.

---

## See It in Action

<p align="center">
  <img src="./assets/readme/showcase-desktop.png" width="100%" alt="JomBas desktop split interface showing the daylight Universiti Malaya Esri map and white-cased T815 bus loop on the left, with Leave by 21:28, Notify me, Alternative Way, Safe Ride, and approaching bus VH4992 on the right">
</p>

- **Apple Maps daylight desktop & 40/60 mobile split:** Live buses, walking times, stop selection, and `Leave by` countdown stay visible together on one screen, paired with a full-screen mobile stop picker and two-stage indoors GPS fallback.
- **1-tap `T815 | T789` corridor toggle:** Live green indicators show active GPS buses on each route, alongside quick switching from any stop.
- **Built-in Demo Controls (`Demo` menu):** Toggle **Simulate** mode for off-hours testing or **Simulate Heavy Rain** to inspect live rain buffers on walking and bus ETAs.

<p align="center">
  <img src="./assets/readme/showcase-features.png" width="100%" alt="Three real JomBas workflows: Alternative Way missed-bus comparison (Next Bus, UM Shuttle BA, GrabCar), Route T789 with the + Return planner, and Telegram Safe Ride with live 5-second tracking map">
</p>

---

## What JomBas Solves

| Capability | How it helps real campus commuters |
| --- | --- |
| **Honest `Leave by` & 5-Min Walk Buffer** | Polls Rapid KL GTFS-RT every `30 s`, filters stale GPS pings (`> 180 s`) and ended-trip vehicles, blends rolling GPS speed with KL peak/off-peak baselines, and preserves a **5-minute walk buffer** plus Open-Meteo rain slowdowns. Explicitly shows `No live bus · Timetable` when no live GPS bus is approaching. |
| **2-Pass Loop Stops & Direct `HH:MM` Planner** | Preserves repeated loop visits on T815 (`Pass 1 of 2` / `Pass 2 of 2` in true route order) so riders never board the wrong direction, uses direct-typing 24-hour `HH:MM` inputs, and supports `+ Return` round trips plus `.ics` calendar export. |
| **Terminal-Departure Delay Alerts** | Maps missing or overdue buses (`> 7 min` past expected window) back to Rapid KL's scheduled terminal departures (e.g., `~11:40 not on GPS`) rather than confusing intermediate stop times. |
| **1-Tap Stop Alert (`Notify me`) & Bell Cue** | Watches your live trip with Wake Lock support and triggers a **Next stop is yours** chime/vibration alert within `400 m` of your alighting stop, plus night last-bus warnings. |
| **Missed-Bus Rescue (`Alternative Way`)** | Compares **Next Rapid KL Bus**, **Free UM Shuttle**, and **GrabCar estimate** side-by-side when a bus is skipped or off-GPS. |
| **1-Tap Telegram Safe Ride & Silent SOS** | Connects to `@jombas_bot` to send your live bus plate, route, and public 4-hour `/safe/{token}` tracking map (`Updates live every 5s`) to a trusted contact—plus contextual `999`, UM Campus Security, and Rapid KL Helpline actions. |
| **Commute Impact & EN/BM/Manglish API** | Tracks logged rides, wait minutes saved, RM saved vs. Grab (with My50 Pass support), and CO₂ avoided, backed by a deterministic EN/BM/Manglish schedule parser (and optional YTL ILMU LLM intent parsing). |

---

## Field-Tested Campus Iterations

Tested live on Rapid KL **T815** and **T789** buses with real Universiti Malaya commuters outside the team:

- **Emily (night-bus commuter after lion dance practice):** Tested `jombas.onrender.com` live on her `10:38 PM` bus ride back to her hostel, confirmed live ETA accuracy, and requested **multiple trusted contacts** in Safe Ride as a next iteration.
- **Ethan (daily T815 campus commuter):** Tested the `12:00 PM` T815 departure from `FAKULTI SAINS KOMPUTER` (`Leave by 12:05`), praised the mobile split UI, and noted that the `+ Return` round-trip drawer could be simplified further.
- **Shipped fixes from campus testing:** Raised the walk safety buffer (`2 min → 5 min`), preserved all 28 `(stop_sequence, stop_id)` stops along T815's campus loop (`Pass 1 of 2` / `Pass 2 of 2`), pinned the 40/60 one-handed mobile split, replaced native time-picker wheels with direct `HH:MM` text inputs, and added permission-gated auto-GPS for reliable iOS Safari location.

---

## How It Works

<p align="center">
  <img src="./assets/readme/architecture-flow.svg" width="100%" alt="Three-stage JomBas pipeline connecting Rapid KL GTFS-RT, GTFS Static, Open-Meteo weather, OSRM, and Photon feeds through the FastAPI decision engine into the web dashboard and Telegram Safe Ride bot">
</p>

### Core Reliability Guardrails

- **No LLM-invented times:** Any natural-language endpoint (`/api/schedule/parse-and-plan`) only extracts structured intent (`destination`, `target_time`, `time_type`, `route_hint`); every departure, walk duration, and ETA comes strictly from GTFS, live GPS, and OSRM.
- **Catchable departures only:** Buses arriving before `now + walk_time` are filtered out as uncatchable, and recommended leave times never point into the past.
- **Ghost & stale GPS rejection:** Ended trips and vehicles with stale timestamps (`> 180 s`) are excluded before computing approaching bus ETAs.
- **Zero-PII contact storage:** Trusted emergency contacts remain strictly in browser `localStorage`.

---

## Quick Start

### Prerequisites

- Python 3.11+ (tested on Python 3.13)

### 1. Install & Run Locally

```bash
pip install -r backend/requirements.txt
cp .env.example .env   # optional: configure LLM API key or Telegram bot token
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Open **[http://localhost:8000](http://localhost:8000)** in any desktop or mobile browser — no login required.

### 2. Run the Automated Test Suite

```bash
pytest -v
```

Runs `backend/tests/test_*.py` (`98` passing tests covering ETA estimation, ghost-bus filtering, 2-pass loop trip planning, 5-minute buffers, missed-bus alternatives, last-bus alerts, Safe Ride & impact tracking, UI structure, and the commute scheduler).

### Optional Environment Variables (`.env`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | *(empty)* | Optional OpenAI-compatible endpoint (e.g. YTL ILMU API) for natural-language intent parsing; falls back to the built-in deterministic EN/BM/Manglish parser when unset. |
| `POLL_INTERVAL_SECONDS` | `30` | Background Rapid KL GTFS-RT polling interval. |
| `DATABASE_PATH` | `backend/data/jombas.db` | SQLite storage for stop history, scheduled trips, impact logs, and 4-hour Safe Ride tokens. |
| `ENABLE_TELEGRAM_BOT`, `TELEGRAM_BOT_TOKEN` | `false` | Enables the Telegram Safe Ride & commuter bot (`/start`, `/setup`, `/now`, `/watch`, `/stopwatch`, `/stats`). |

---

## API Reference

<details>
<summary><strong>View FastAPI endpoints</strong></summary>

| Method & Path | Description |
| --- | --- |
| `GET /api/health` | Loaded GTFS counts, live vehicle count, and service status. |
| `GET /api/presets` | Commute preset stops around Universiti Malaya. |
| `GET /api/routes` | Supported routes (`T815`, `T789`) with active live bus counts. |
| `GET /api/routes/{route_id}/stops` | Ordered route stops including multi-pass loop occurrences. |
| `GET /api/routes/{route_id}/shape` | Route polyline coordinates for map rendering. |
| `GET /api/eta` | Context-aware approaching ETAs, weather speed adjustments, and terminal delay alerts. |
| `GET /api/geocode` | Proximity-biased KL/PJ geocoding (Photon + Nominatim fallback). |
| `GET /api/plan` | Loop-aware door-to-door plan (`walk_to_board`, matched bus, `walk_from_alight`, last-bus flags). |
| `GET /api/alternatives` | Missed-Bus Rescue options (Next Bus, UM Shuttle, GrabCar estimate). |
| `POST /api/schedule/plan-trip` | Plan structured outbound/return legs against GTFS schedules and live buses. |
| `POST /api/schedule/parse-and-plan` | Parse natural-language EN/BM/Manglish requests and save planned legs. |
| `GET /api/schedule` | List saved trips with live GPS & weather re-evaluation. |
| `DELETE /api/schedule/{trip_id}` | Remove a saved scheduled trip. |
| `GET /api/schedule/{trip_id}/ics` | Download `.ics` calendar event with `-15m` and `0m` reminders. |
| `POST /api/checkins` | Log a caught or missed bus ride. |
| `GET /api/stats` · `GET /api/impact` | Commute check-in counts, minutes saved, RM saved, and CO₂ avoided. |
| `POST /api/safe-rides` | Create a 4-hour public `/safe/{token}` live tracking link. |
| `GET /api/safe-rides/telegram-info` | Return Safe Ride Telegram bot username & deep-link info. |
| `POST /api/safe-rides/telegram` | Dispatch Live Location or Silent SOS alert via `@jombas_bot`. |
| `GET /api/safe-rides/{token}` · `PATCH /api/safe-rides/{token}` | Fetch live tracking state or mark `arrived_safe` / `ended`. |
| `GET /` · `GET /safe/{token}` | Main commuter web app and public 4-hour Safe Ride tracking page. |

</details>

---

## Data & Attribution

- **Transit Feeds:** Official Prasarana / Rapid KL GTFS Static & GTFS Realtime via [api.data.gov.my](https://developer.data.gov.my) (CC BY 4.0)
- **Weather:** [Open-Meteo](https://open-meteo.com)
- **Walking & Geocoding:** [OSRM](https://project-osrm.org), [Photon](https://photon.komoot.io), and [OpenStreetMap](https://www.openstreetmap.org) contributors
- **Basemap Tiles:** Esri World Street Map (with OpenStreetMap fallback)
- **T815 & T789 Frequency Reference:** [Malaysian Public Transport Wiki (Miraheze)](https://mypt.miraheze.org/wiki/T815_(MRT_Feeder_Bus_route)#Frequency)
