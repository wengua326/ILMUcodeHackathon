# JomBas — Rapid KL Smart Commute Assistant

A proactive Malaysian bus commute assistant (Mobile-First Web Dashboard + Telegram Bot) powered by official **Rapid KL GTFS Static & GTFS Realtime** data (`api.data.gov.my`), **Open-Meteo** weather, and **OSRM** pedestrian routing.

---

## 1. The Real User & Problem

- **Real User:** `[Fill in real commuter outside the team — e.g., Roommate / colleague name & daily route]`
- **Daily Commute:** `[e.g., Pantai Hillpark → Rapid KL Bus T789 → Universiti Malaya / LRT Universiti]`
- **Problem Solved:**
  1. Rapid KL bus headways are unpredictable and waiting under KL heat or sudden rain is exhausting.
  2. Standard transit apps give raw ETAs without context (stale GPS, traffic jams, rain delays, or walking time).
  3. Commuters have **no proactive alert** telling them the exact minute to step out the door.

---

## 2. How It Works (Live URL & Architecture)

- **Live URL:** `[Add your deployed public URL here — zero login barrier]`
- **Core Pipeline:**
  1. **GTFS Static Loader (`backend/gtfs_static.py`)**: Caches Rapid KL's official `routes.txt`, `stops.txt`, `trips.txt`, `stop_times.txt`, and `shapes.txt` daily, projecting stops onto cumulative route polyline distances.
  2. **30-Second Background Poller (`backend/poller.py` + `backend/gtfs_realtime.py`)**: Polls Rapid KL's Protocol Buffers feed (`rapid-bus-kl`), tracks a rolling 3–5 ping GPS speed window per vehicle, logs stop pass-through events into SQLite (`backend/db.py`), and records replay frames.
  3. **Context-Aware ETA & Leave-Now Engine (`backend/eta_engine.py`)**:
     - Snaps buses onto the route polyline and excludes opposite-direction or already-passed buses.
     - Filters stale GPS pings (`> 180s`) so false "Leave Now" alerts are never triggered.
     - Blends rolling GPS speed with KL peak (`15 km/h`) / off-peak (`22 km/h`) baselines to handle `speed = 0` at red lights cleanly.
     - Applies live Open-Meteo rain multipliers (`+15%` to `+25%` bus slowdown, `+20%` or min `+2 min` walk buffer + umbrella alert).
     - Queries observed SQLite stop-pass history (following the honesty rule: `< 3` samples displays `Collecting history (N samples)`).
     - Outputs clear **Wait / Get Ready / Leave NOW / Too Late** states, bus bunching/long-gap warnings, and last-bus alerts.
  4. **Proactive Channels**:
     - **Web Dashboard (`frontend/`)**: Mobile-first Leaflet live map, instant presets, rain-impact tester, browser notifications, check-in tracker, and **Recorded Peak-Hour Replay Mode** for off-hours testing (11 PM – 6 AM MYT).
     - **Telegram Bot (`backend/bot.py`)**: `/start`, `/setup`, `/now`, `/watch` (deduplicated alerts), `/stopwatch`, `/stats`, plus inline `"I caught it"` / `"Missed it"` check-ins.

### Running Locally

```bash
pip install -r backend/requirements.txt
cp .env.example .env   # optional: add TELEGRAM_BOT_TOKEN
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Run verification tests:

```bash
pytest -v backend/tests/test_eta_engine.py
```

---

## 3. How We Built It with ILMUcode

- `[Document your Build Week development process, architecture iterations, and commit milestones here.]`

---

## 4. Real User Proof & Iterations (Feedback -> Improvements)

- `[Add real commuter test logs from /api/stats, Telegram /stats screenshots, and iterations made from user feedback.]`