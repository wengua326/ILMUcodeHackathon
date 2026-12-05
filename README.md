<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="JomBas — Rapid KL Smart Commute Assistant for Universiti Malaya routes T815 and T789 showing a live 18:50 departure card and schematic bus loop">
</p>

<p align="center">
  <a href="#see-it-in-action">Live UI</a> ·
  <a href="#what-jombas-does">Features</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#api-reference">API</a> ·
  <a href="#ilmucode-hackathon-notes">Hackathon Notes</a>
</p>

**JomBas** is a zero-login, map-first bus commute assistant built for Universiti Malaya and Rapid KL commuters riding **T815** (*MRT Phileo Damansara ⇄ Universiti Malaya*) and **T789** (*LRT Universiti ⇄ Universiti Malaya via Pantai Hillpark*). Instead of showing raw bus ETAs without context, it combines official **Rapid KL GTFS-RT GPS**, **Open-Meteo** rain impact, **OSRM** walking routes, and natural-language AI scheduling to tell you the exact minute to step out the door.

---

## See It in Action

<p align="center">
  <img src="./assets/readme/showcase-desktop.png" width="100%" alt="JomBas desktop split interface showing live T815 bus tracking over Universiti Malaya on the left, and the unified AI command bar, Leave by 18:50 readout, wait-cutting nudge, and expandable T815 frequency schedule on the right">
</p>

- **Map-first split desktop & draggable mobile sheet:** See live bus positions, walking paths, boarding stop, and leave time together without scrolling—and swipe up/down on mobile like a native transit app.
- **1-tap `T815 | T789` route toggle:** Live green indicators show when buses are actively transmitting GPS on each corridor.
- **Built-in Demo Tools (`Demo` popover):** Switch to **Peak Replay** (recorded peak-hour bus movement along real Rapid KL geometry) or toggle **Simulate Heavy Rain** to test off-hours and rainy-day alerts anytime.

---

## The Problem & Real User

- **Real User:** `[Fill in real commuter outside the team — e.g., name & daily campus route]`
- **Live URL:** `[Add deployed public URL — zero login barrier]`
- **Demo Video:** `[Add ≤2 min demo video link]`

Daily Rapid KL bus commuters around UM run into three recurring frustrations:
1. **Unpredictable wait times in KL heat or sudden rain:** Raw bus ETAs ignore how long it takes to walk to the stop, rain slowdowns, and stale/ghost GPS signals.
2. **Long headway traps:** Missing a T815 or T789 bus can mean waiting 20–30+ minutes for the next one—or missing the last bus of the night.
3. **Fragmented tools:** Checking where the bus is, looking up frequency tables, comparing Grab/UM Shuttle alternatives, and sharing a safe-ride link at night shouldn't require four separate apps.

---

## What JomBas Does

| Capability | What it actually solves |
| --- | --- |
| **Live GPS & Honest Leave Time** | Polls Rapid KL GTFS-RT every 30 s, filters ended-trip ghost buses and stale GPS (`> 180 s`), blends rolling GPS speed with KL peak/off-peak baselines, and applies Open-Meteo rain buffers (`+15%–25%` bus slowdown, extra walk time). When no live bus is detected near-term, it explicitly shows **`No live bus · Timetable`** instead of pretending a bus is tracked. |
| **Unified AI Commute Scheduler** | Type naturally in English, Bahasa Melayu, or Manglish (e.g. `"Go Perpustakaan UM at 10am, back KK8 ~5pm"`, `"go to jaya one"`, `"pergi fsktm 530pm"`). Uses an OpenAI-compatible LLM (configured for the **YTL ILMU API**) strictly as an intent parser with a deterministic local fallback—never inventing bus times—and solves against real GTFS timetables with headway-gap warnings, multi-leg chaining, browser reminders, and `.ics` calendar export. |
| **Any-Location Search & Auto Route Pick** | Proximity-biased **Photon** + **Nominatim** geocoding plus verified UM landmarks resolve arbitrary KL/PJ destinations (e.g. `UM Central`, `Jaya One`, `Faculty of Law`, `KL Gateway Mall`), snap to the nearest alighting stop (including loop wrap-around), and automatically switch between **T815** and **T789** when the other route stops closer. |
| **T815 & T789 Frequency Schedule** | Expandable schedule card highlighting the active MYT period (`Peak 1`, `Off Peak 1`, `Peak 2`, `Off Peak 2`, `Off Peak 3`), weekday vs. weekend/PH intervals, and exact departure slots with the next upcoming departure highlighted. |
| **Missed-Bus Rescue** | One-click modal comparing **Next Rapid KL Bus**, **Free UM Shuttle**, and **GrabCar estimate** side-by-side with `Fastest` and `Cheapest` tags. |
| **Ring the Bus Bell & Last-Bus Alerts** | Live GPS + Wake Lock ride watch that chimes, vibrates, and notifies within `400 m` of your alighting stop, plus night-only outbound and return last-bus alerts. |
| **Night Safety Suite & Impact Report** | Opt-in 4-hour live share link (`/safe/{token}`), Silent SOS WhatsApp with GPS pin, 5-second discreet fake call, contextual emergency card (`999`, UM Security, Rapid KL Helpline), and personal wait-time / RM saved vs. Grab / CO₂ avoided tracker (with My50 Pass toggle and Markdown report export). |

---

## How It Works

<p align="center">
  <img src="./assets/readme/architecture.svg" width="100%" alt="Three-stage JomBas architecture diagram connecting Rapid KL GTFS, Open-Meteo, OSRM, and Photon feeds through the FastAPI decision engine and AI scheduler into the web dashboard and optional Telegram bot">
</p>

### Core Reliability Guardrails
- **Zero LLM-invented times:** The LLM only parses intent (`destination`, `target_time`, `time_type`, `route_hint`). Every leave time, walk duration, and bus departure comes from official GTFS, live GPS, and OSRM.
- **Never recommends a past leave time:** Buses arriving before `now + walk_time` are skipped as uncatchable, and recommended leave times are clamped to `>= now`.
- **Ghost & stale GPS protection:** Stationary ended-trip vehicles (`> 30 min` past scheduled trip end) and pings older than `180 s` are excluded from live ETAs.
- **Zero-PII safety design:** Trusted emergency contacts stay strictly in `localStorage` on the user's browser and are never sent to the backend.

---

## Quick Start

### Prerequisites
- Python 3.11+ (tested on Python 3.13)

### 1. Install & Run Locally

```bash
pip install -r backend/requirements.txt
cp .env.example .env   # optional: configure ILMU API key or Telegram bot
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Open **[http://localhost:8000](http://localhost:8000)** — no login required.

### 2. Run the Automated Test Suite

```bash
pytest -v
```

Covers ETA & ghost-bus filtering, loop-aware trip planning, missed-bus alternatives, last-bus alerts, night safety & impact calculations, and the AI commute scheduler (`backend/tests/test_*.py`).

### Optional Environment Variables (`.env`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | *(empty)* | Optional OpenAI-compatible endpoint (e.g. YTL ILMU API) for natural-language intent parsing. Leave blank to use the built-in deterministic EN/BM/Manglish parser. |
| `POLL_INTERVAL_SECONDS` | `30` | Background Rapid KL GTFS-RT polling cadence. |
| `DATABASE_PATH` | `backend/data/jombas.db` | SQLite storage for stop history, scheduled trips, impact logs, and 4-hour safe-ride tokens. |
| `ENABLE_TELEGRAM_BOT`, `TELEGRAM_BOT_TOKEN` | `false` | Optional Telegram bot (`/start`, `/setup`, `/now`, `/watch`, `/stopwatch`, `/stats`). |

---

## API Reference

<details>
<summary><strong>View FastAPI endpoints (20 routes)</strong></summary>

| Method & Path | Description |
| --- | --- |
| `GET /api/health` | Loaded GTFS counts, active live vehicle count, and service status. |
| `GET /api/routes` | Rapid KL + MRT Feeder routes with live bus counts. |
| `GET /api/routes/{route_id}/stops` | Ordered stops for a route. |
| `GET /api/routes/{route_id}/shape` | Route polyline coordinates for Leaflet rendering. |
| `GET /api/eta` | Context-aware approaching bus ETAs, effective speeds, and leave state. |
| `GET /api/plan` | Loop-aware door-to-door plan (`walk_to_board`, bus match, `walk_from_alight`, last-bus alerts). |
| `GET /api/geocode` | Proximity-biased KL/PJ place search (Photon + Nominatim fallback). |
| `GET /api/alternatives` | Missed-Bus Rescue comparison (Next Bus, UM Shuttle, GrabCar estimate). |
| `POST /api/schedule/parse-and-plan` | Parse EN/BM/Manglish prompt, auto-pick T815/T789, plan legs, and save. |
| `GET /api/schedule` | List saved scheduled trips with 45-minute live GPS & weather re-evaluation. |
| `DELETE /api/schedule/{trip_id}` | Remove a saved scheduled trip. |
| `GET /api/schedule/{trip_id}/ics` | Download `.ics` calendar event with dual `VALARM` reminders (`-15m` and `0m`). |
| `POST /api/safe-rides` | Create a 4-hour shareable safe-ride status token. |
| `GET /api/safe-rides/{token}` | Fetch live safe-ride status JSON for `/safe/{token}`. |
| `PATCH /api/safe-rides/{token}` | Mark ride `arrived_safe` or `ended`. |
| `POST /api/checkins` | Log a caught/missed trip for personal impact metrics. |
| `GET /api/impact` | Aggregated wait saved, RM saved vs. Grab, and CO₂ avoided (`day`, `week`, `month`, `all`). |
| `GET /api/stats` | Commute check-in statistics. |
| `GET /api/presets` | Commute preset stops. |
| `GET /` · `GET /safe/{token}` | Web dashboard and public 4-hour Safe Ride status page. |

</details>

---

## ILMUcode Hackathon Notes

Built during Build Week for **ILMUcode: Jom Bina Hackathon** (YTL AI Labs):
- **Architecture:** Vanilla HTML/CSS/JS + Leaflet frontend served directly by FastAPI (zero build step, `no-cache` static middleware) backed by SQLite and official Malaysian open transit data.
- **Development Milestones:** Iterative sprints covering GTFS static/realtime ingestion, ghost-bus filtering, Missed-Bus Rescue, map-first UI redesign, Ring the Bus Bell & last-bus alerts, Night Safety Suite & Impact Report, and the AI Commute Scheduler with natural-language parsing and any-location geocoding.
- **Real User Proof & Feedback Iterations:** `[Add consented commuter screenshots, /api/impact report export, and iterations made from real-user feedback before submission.]`

---

## Data & Attribution

- **Transit Data:** Official Prasarana / Rapid KL GTFS Static & GTFS Realtime via [api.data.gov.my](https://developer.data.gov.my) (CC BY 4.0)
- **Weather:** [Open-Meteo](https://open-meteo.com)
- **Walking & Geocoding:** [OSRM](https://project-osrm.org), [Photon](https://photon.komoot.io), and [OpenStreetMap](https://www.openstreetmap.org) contributors
- **T815 & T789 Frequency Reference:** [Malaysian Public Transport Wiki (Miraheze)](https://mypt.miraheze.org/wiki/T815_(MRT_Feeder_Bus_route)#Frequency)
