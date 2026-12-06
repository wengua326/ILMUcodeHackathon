"""SQLite persistence layer for JomBas: snapshots, arrivals, user profiles, alerts, trip logs."""

from __future__ import annotations

import json
import sqlite3
import statistics
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .config import DATABASE_PATH, MIN_HISTORY_SAMPLES, MYT


class Database:
    """Thread-safe lightweight SQLite wrapper using WAL mode."""

    def __init__(self, db_path: Path | str = DATABASE_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vehicle_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    polled_at INTEGER NOT NULL,
                    vehicle_id TEXT NOT NULL,
                    license_plate TEXT,
                    trip_id TEXT,
                    route_id TEXT,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    bearing REAL,
                    speed_raw REAL,
                    vehicle_ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_snapshots_route_time
                    ON vehicle_snapshots (route_id, polled_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_vehicle_time
                    ON vehicle_snapshots (vehicle_id, vehicle_ts DESC);

                CREATE TABLE IF NOT EXISTS stop_arrivals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    route_id TEXT NOT NULL,
                    stop_id TEXT NOT NULL,
                    trip_id TEXT NOT NULL,
                    vehicle_id TEXT NOT NULL,
                    observed_at INTEGER NOT NULL,
                    hour_myt INTEGER NOT NULL,
                    is_weekend INTEGER NOT NULL,
                    headway_sec REAL
                );
                CREATE INDEX IF NOT EXISTS idx_arrivals_bucket
                    ON stop_arrivals (route_id, stop_id, is_weekend, hour_myt);

                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL DEFAULT 'telegram',
                    route_id TEXT,
                    stop_id TEXT,
                    user_lat REAL,
                    user_lon REAL,
                    watch_until INTEGER DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alert_dedup (
                    user_id TEXT NOT NULL,
                    trip_id TEXT NOT NULL,
                    alert_stage TEXT NOT NULL,
                    sent_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, trip_id, alert_stage)
                );

                CREATE TABLE IF NOT EXISTS trip_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'web',
                    route_id TEXT NOT NULL,
                    stop_id TEXT NOT NULL,
                    trip_id TEXT,
                    outcome TEXT NOT NULL,
                    wait_min REAL,
                    estimated_saved_min REAL,
                    notes TEXT,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS safe_rides (
                    token TEXT PRIMARY KEY,
                    route_short_name TEXT,
                    license_plate TEXT,
                    boarding_stop TEXT,
                    alighting_stop TEXT,
                    eta_arrival_myt TEXT,
                    eta_arrival_ts INTEGER,
                    status TEXT NOT NULL DEFAULT 'active',
                    last_lat REAL,
                    last_lon REAL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scheduled_trips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'web-commuter',
                    prompt TEXT,
                    route_id TEXT NOT NULL,
                    route_short_name TEXT,
                    leg_label TEXT,
                    origin_lat REAL,
                    origin_lon REAL,
                    origin_name TEXT,
                    dest_lat REAL,
                    dest_lon REAL,
                    dest_name TEXT,
                    boarding_stop_id TEXT,
                    boarding_stop_name TEXT,
                    alighting_stop_name TEXT,
                    target_time_myt TEXT,
                    time_type TEXT,
                    recommended_leave_ts INTEGER,
                    recommended_leave_myt TEXT,
                    bus_departure_ts INTEGER,
                    bus_departure_myt TEXT,
                    next_bus_myt TEXT,
                    gap_to_next_min INTEGER,
                    gap_warning TEXT,
                    match_type TEXT,
                    status TEXT DEFAULT 'active',
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS replay_frames (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at INTEGER NOT NULL,
                    hour_myt INTEGER NOT NULL,
                    vehicle_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            self._upgrade_schema(conn)

    def _upgrade_schema(self, conn: Any) -> None:
        """Safe additive migrations: ALTER TABLE only adds columns that are missing."""
        # trip_logs impact columns
        desired = {
            "route_short_name": "TEXT",
            "boarding_stop_name": "TEXT",
            "alighting_stop_name": "TEXT",
            "distance_km": "REAL",
            "grab_est_rm": "REAL",
            "bus_fare_rm": "REAL DEFAULT 1.0",
            "money_saved_rm": "REAL",
            "co2_saved_kg": "REAL",
        }
        existing = {
            row["name"] for row in conn.execute("PRAGMA table_info(trip_logs)").fetchall()
        }
        for col, col_type in desired.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE trip_logs ADD COLUMN {col} {col_type}")

    # ------------------------------------------------------------------
    # Vehicle snapshots & stop pass-through history
    # ------------------------------------------------------------------
    def insert_snapshots(self, polled_at: int, vehicles: list[dict[str, Any]]) -> None:
        if not vehicles:
            return
        rows = [
            (
                polled_at,
                v["vehicle_id"],
                v.get("license_plate", ""),
                v.get("trip_id", ""),
                v.get("route_id", ""),
                v["lat"],
                v["lon"],
                v.get("bearing"),
                v.get("speed_raw"),
                v["timestamp"],
            )
            for v in vehicles
        ]
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO vehicle_snapshots
                    (polled_at, vehicle_id, license_plate, trip_id, route_id,
                     lat, lon, bearing, speed_raw, vehicle_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def prune_old_snapshots(self, keep_hours: int = 48) -> None:
        cutoff = int(time.time()) - keep_hours * 3600
        with self.connect() as conn:
            conn.execute("DELETE FROM vehicle_snapshots WHERE polled_at < ?", (cutoff,))

    def record_stop_arrival(
        self,
        route_id: str,
        stop_id: str,
        trip_id: str,
        vehicle_id: str,
        observed_at: int,
    ) -> None:
        dt = datetime.fromtimestamp(observed_at, tz=MYT)
        hour_myt = dt.hour
        is_weekend = 1 if dt.weekday() >= 5 else 0

        with self.connect() as conn:
            # Avoid duplicate arrival records for same trip + stop within 15 min
            dup = conn.execute(
                """
                SELECT 1 FROM stop_arrivals
                WHERE route_id = ? AND stop_id = ? AND trip_id = ?
                  AND ABS(observed_at - ?) < 900
                LIMIT 1
                """,
                (route_id, stop_id, trip_id, observed_at),
            ).fetchone()
            if dup:
                return

            prev = conn.execute(
                """
                SELECT observed_at FROM stop_arrivals
                WHERE route_id = ? AND stop_id = ? AND observed_at < ?
                ORDER BY observed_at DESC
                LIMIT 1
                """,
                (route_id, stop_id, observed_at),
            ).fetchone()

            headway_sec = None
            if prev is not None:
                delta = observed_at - int(prev["observed_at"])
                # Only count realistic same-day headways (2 min .. 120 min)
                if 120 <= delta <= 7200:
                    headway_sec = float(delta)

            conn.execute(
                """
                INSERT INTO stop_arrivals
                    (route_id, stop_id, trip_id, vehicle_id, observed_at,
                     hour_myt, is_weekend, headway_sec)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    route_id,
                    stop_id,
                    trip_id,
                    vehicle_id,
                    observed_at,
                    hour_myt,
                    is_weekend,
                    headway_sec,
                ),
            )

    def has_recent_stop_arrival(
        self,
        route_id: str,
        stop_id: str,
        since_ts: int,
        until_ts: int,
    ) -> bool:
        """Return True if a bus arrival at (route_id, stop_id) was observed in [since_ts, until_ts]."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM stop_arrivals
                WHERE route_id = ? AND stop_id = ?
                  AND observed_at >= ? AND observed_at <= ?
                LIMIT 1
                """,
                (route_id, stop_id, since_ts, until_ts),
            ).fetchone()
        return row is not None

    def get_historical_reliability(
        self,
        route_id: str,
        stop_id: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Query recorded stop pass-throughs for the same route and hour +/- 1 bucket.

        Follows AGENTS.md Honesty Rule: if fewer than 3 historical observations exist,
        return 'Collecting history (N samples)' instead of fabricating delay stats.
        """
        ts = now_ts or int(time.time())
        dt = datetime.fromtimestamp(ts, tz=MYT)
        hour = dt.hour
        is_weekend = 1 if dt.weekday() >= 5 else 0
        hours = [(hour - 1) % 24, hour, (hour + 1) % 24]

        with self.connect() as conn:
            if stop_id:
                rows = conn.execute(
                    """
                    SELECT observed_at, headway_sec
                    FROM stop_arrivals
                    WHERE route_id = ? AND stop_id = ?
                      AND is_weekend = ?
                      AND hour_myt IN (?, ?, ?)
                    ORDER BY observed_at DESC
                    LIMIT 100
                    """,
                    (route_id, stop_id, is_weekend, hours[0], hours[1], hours[2]),
                ).fetchall()
            else:
                rows = []

            if len(rows) < MIN_HISTORY_SAMPLES:
                # Fall back to route-wide bucket across stops if stop-specific is sparse
                rows = conn.execute(
                    """
                    SELECT observed_at, headway_sec
                    FROM stop_arrivals
                    WHERE route_id = ?
                      AND is_weekend = ?
                      AND hour_myt IN (?, ?, ?)
                    ORDER BY observed_at DESC
                    LIMIT 100
                    """,
                    (route_id, is_weekend, hours[0], hours[1], hours[2]),
                ).fetchall()

        sample_count = len(rows)
        if sample_count < MIN_HISTORY_SAMPLES:
            return {
                "has_sufficient_history": False,
                "sample_count": sample_count,
                "median_headway_min": None,
                "headway_variance_min": None,
                "reliability_multiplier": 1.0,
                "summary": f"Collecting history ({sample_count} sample{'s' if sample_count != 1 else ''})",
            }

        headways = [
            float(r["headway_sec"]) / 60.0
            for r in rows
            if r["headway_sec"] is not None
        ]
        if len(headways) < MIN_HISTORY_SAMPLES:
            return {
                "has_sufficient_history": False,
                "sample_count": sample_count,
                "median_headway_min": None,
                "headway_variance_min": None,
                "reliability_multiplier": 1.0,
                "summary": f"Collecting history ({sample_count} observations)",
            }

        median_hw = statistics.median(headways)
        stdev_hw = statistics.pstdev(headways) if len(headways) >= 2 else 0.0
        # Slight upward buffer if route shows high headway variance (> 6 min stdev)
        multiplier = 1.08 if stdev_hw > 6.0 else 1.0
        day_label = "weekends" if is_weekend else "weekdays"

        return {
            "has_sufficient_history": True,
            "sample_count": sample_count,
            "median_headway_min": round(median_hw, 1),
            "headway_variance_min": round(stdev_hw, 1),
            "reliability_multiplier": multiplier,
            "summary": (
                f"Observed ~{median_hw:.0f} min typical gap (±{stdev_hw:.0f} min) "
                f"across {sample_count} {day_label} passes"
            ),
        }

    # ------------------------------------------------------------------
    # Replay recorder (saves real Rapid KL snapshots for off-hours replay)
    # ------------------------------------------------------------------
    def save_replay_frame(
        self, recorded_at: int, vehicles: list[dict[str, Any]], max_frames: int = 120
    ) -> None:
        if not vehicles:
            return
        hour_myt = datetime.fromtimestamp(recorded_at, tz=MYT).hour
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO replay_frames (recorded_at, hour_myt, vehicle_count, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (recorded_at, hour_myt, len(vehicles), json.dumps(vehicles)),
            )
            conn.execute(
                """
                DELETE FROM replay_frames
                WHERE id NOT IN (
                    SELECT id FROM replay_frames ORDER BY recorded_at DESC LIMIT ?
                )
                """,
                (max_frames,),
            )

    def get_recorded_replay_frames(self, limit: int = 40) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT recorded_at, hour_myt, vehicle_count, payload_json
                FROM replay_frames
                ORDER BY recorded_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        frames = []
        for r in reversed(rows):
            frames.append(
                {
                    "recorded_at": int(r["recorded_at"]),
                    "hour_myt": int(r["hour_myt"]),
                    "vehicle_count": int(r["vehicle_count"]),
                    "vehicles": json.loads(r["payload_json"]),
                }
            )
        return frames

    # ------------------------------------------------------------------
    # User profiles, watch sessions, alert deduplication, trip check-ins
    # ------------------------------------------------------------------
    def upsert_user_profile(
        self,
        user_id: str,
        channel: str = "telegram",
        route_id: str | None = None,
        stop_id: str | None = None,
        user_lat: float | None = None,
        user_lon: float | None = None,
        watch_until: int | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM user_profiles WHERE user_id = ?", (user_id,)
            ).fetchone()
            if existing:
                new_route = route_id if route_id is not None else existing["route_id"]
                new_stop = stop_id if stop_id is not None else existing["stop_id"]
                new_lat = user_lat if user_lat is not None else existing["user_lat"]
                new_lon = user_lon if user_lon is not None else existing["user_lon"]
                new_watch = (
                    watch_until if watch_until is not None else existing["watch_until"]
                )
                conn.execute(
                    """
                    UPDATE user_profiles
                    SET route_id = ?, stop_id = ?, user_lat = ?, user_lon = ?,
                        watch_until = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (new_route, new_stop, new_lat, new_lon, new_watch, now, user_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO user_profiles
                        (user_id, channel, route_id, stop_id, user_lat, user_lon,
                         watch_until, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        channel,
                        route_id,
                        stop_id,
                        user_lat,
                        user_lon,
                        watch_until or 0,
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM user_profiles WHERE user_id = ?", (user_id,)
            ).fetchone()
        return dict(row)

    def get_user_profile(self, user_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_profiles WHERE user_id = ?", (user_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_active_watchers(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = now_ts or int(time.time())
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM user_profiles
                WHERE watch_until > ? AND route_id IS NOT NULL AND stop_id IS NOT NULL
                """,
                (ts,),
            ).fetchall()
        return [dict(r) for r in rows]

    def has_sent_alert(self, user_id: str, trip_id: str, alert_stage: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT sent_at FROM alert_dedup
                WHERE user_id = ? AND trip_id = ? AND alert_stage = ?
                """,
                (user_id, trip_id, alert_stage),
            ).fetchone()
        if not row:
            return False
        # Deduplicate for 4 hours for the same (user_id, trip_id, alert_stage)
        return (int(time.time()) - int(row["sent_at"])) < 14400

    def mark_alert_sent(self, user_id: str, trip_id: str, alert_stage: str) -> None:
        now = int(time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO alert_dedup (user_id, trip_id, alert_stage, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, trip_id, alert_stage, now),
            )

    def log_trip_checkin(
        self,
        user_id: str,
        route_id: str,
        stop_id: str,
        outcome: str,
        channel: str = "web",
        trip_id: str | None = None,
        wait_min: float | None = None,
        estimated_saved_min: float | None = None,
        notes: str | None = None,
        route_short_name: str | None = None,
        boarding_stop_name: str | None = None,
        alighting_stop_name: str | None = None,
        distance_km: float | None = None,
        grab_est_rm: float | None = None,
        bus_fare_rm: float | None = 1.0,
    ) -> dict[str, Any]:
        """Log a trip with transparent impact formulas:
        money_saved_rm = max(0, grab_est_rm - bus_fare_rm)
        co2_saved_kg  = round(distance_km * 0.082, 3)  (0.171 car - 0.089 bus per km)
        """
        money_saved_rm = None
        if grab_est_rm is not None and bus_fare_rm is not None:
            money_saved_rm = round(max(0.0, grab_est_rm - bus_fare_rm), 2)
        co2_saved_kg = None
        if distance_km is not None:
            co2_saved_kg = round(distance_km * 0.082, 3)

        now = int(time.time())
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO trip_logs
                    (user_id, channel, route_id, stop_id, trip_id, outcome,
                     wait_min, estimated_saved_min, notes, created_at,
                     route_short_name, boarding_stop_name, alighting_stop_name,
                     distance_km, grab_est_rm, bus_fare_rm, money_saved_rm, co2_saved_kg)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    channel,
                    route_id,
                    stop_id,
                    trip_id,
                    outcome,
                    wait_min,
                    estimated_saved_min,
                    notes,
                    now,
                    route_short_name,
                    boarding_stop_name,
                    alighting_stop_name,
                    distance_km,
                    grab_est_rm,
                    bus_fare_rm,
                    money_saved_rm,
                    co2_saved_kg,
                ),
            )
            row = conn.execute(
                "SELECT * FROM trip_logs WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return dict(row)

    def get_impact_stats(self, range_key: str, user_id: str = "web-commuter") -> dict[str, Any]:
        """Impact stats for a MYT-anchored range: day | week | month | all."""
        now = int(time.time())
        dt = datetime.fromtimestamp(now, tz=MYT)
        midnight = int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        if range_key == "day":
            since = midnight
        elif range_key == "week":
            since = midnight - 6 * 86400
        elif range_key == "month":
            since = midnight - 29 * 86400
        else:
            since = 0

        with self.connect() as conn:
            if since:
                logs = conn.execute(
                    "SELECT * FROM trip_logs WHERE user_id = ? AND created_at >= ? ORDER BY created_at DESC",
                    (user_id, since),
                ).fetchall()
            else:
                logs = conn.execute(
                    "SELECT * FROM trip_logs WHERE user_id = ? ORDER BY created_at DESC",
                    (user_id,),
                ).fetchall()
        log_dicts = [dict(r) for r in logs]
        caught = [l for l in log_dicts if l["outcome"] == "caught"]
        waits = [float(l["wait_min"]) for l in caught if l["wait_min"] is not None]
        wait_saved = [
            float(l["estimated_saved_min"])
            for l in caught
            if l["estimated_saved_min"] is not None
        ]
        money = [
            float(l["money_saved_rm"])
            for l in caught
            if l.get("money_saved_rm") is not None
        ]
        co2 = [
            float(l["co2_saved_kg"])
            for l in caught
            if l.get("co2_saved_kg") is not None
        ]
        dist = [
            float(l["distance_km"])
            for l in caught
            if l.get("distance_km") is not None
        ]
        total_co2 = round(sum(co2), 3) if co2 else 0.0
        return {
            "range": range_key,
            "trips_count": len(log_dicts),
            "caught_count": len(caught),
            "total_wait_saved_min": round(sum(wait_saved), 1) if wait_saved else 0.0,
            "avg_wait_min": round(sum(waits) / len(waits), 1) if waits else None,
            "total_money_saved_rm": round(sum(money), 2) if money else 0.0,
            "total_co2_saved_kg": total_co2,
            "phone_charges_equiv": round(total_co2 / 0.0082) if total_co2 else 0,
            "total_distance_km": round(sum(dist), 1) if dist else 0.0,
            "recent_trips": log_dicts[:10],
        }

    # ------------------------------------------------------------------
    # Safe rides (shareable live status, 4-hour TTL, zero PII)
    # ------------------------------------------------------------------
    def create_safe_ride(
        self,
        token: str,
        route_short_name: str,
        license_plate: str,
        boarding_stop: str,
        alighting_stop: str,
        eta_arrival_myt: str,
        eta_arrival_ts: int,
        ttl_sec: int = 4 * 3600,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO safe_rides
                    (token, route_short_name, license_plate, boarding_stop,
                     alighting_stop, eta_arrival_myt, eta_arrival_ts, status,
                     created_at, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    token,
                    route_short_name,
                    license_plate,
                    boarding_stop,
                    alighting_stop,
                    eta_arrival_myt,
                    eta_arrival_ts,
                    now,
                    now,
                    now + ttl_sec,
                ),
            )
            row = conn.execute(
                "SELECT * FROM safe_rides WHERE token = ?", (token,)
            ).fetchone()
        return dict(row)

    def get_safe_ride(self, token: str) -> dict[str, Any] | None:
        """Return the ride if it exists and has not expired, else None."""
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM safe_rides WHERE token = ?", (token,)
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] is not None and row["expires_at"] < now:
                # expired: mark ended and stop exposing it
                conn.execute(
                    "UPDATE safe_rides SET status = 'ended', updated_at = ? WHERE token = ?",
                    (now, token),
                )
                return None
        ride = dict(row)
        ride["is_overdue"] = bool(
            ride.get("status") == "active"
            and ride.get("eta_arrival_ts") is not None
            and now > ride["eta_arrival_ts"] + 900
        )
        return ride

    def update_safe_ride(
        self,
        token: str,
        status: str | None = None,
        last_lat: float | None = None,
        last_lon: float | None = None,
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM safe_rides WHERE token = ?", (token,)
            ).fetchone()
            if row is None or (row["expires_at"] is not None and row["expires_at"] < now):
                return None
            if status is not None:
                conn.execute(
                    "UPDATE safe_rides SET status = ?, updated_at = ? WHERE token = ?",
                    (status, now, token),
                )
            if last_lat is not None and last_lon is not None:
                conn.execute(
                    "UPDATE safe_rides SET last_lat = ?, last_lon = ?, updated_at = ? WHERE token = ?",
                    (last_lat, last_lon, now, token),
                )
            row = conn.execute(
                "SELECT * FROM safe_rides WHERE token = ?", (token,)
            ).fetchone()
        ride = dict(row)
        ride["is_overdue"] = bool(
            ride.get("status") == "active"
            and ride.get("eta_arrival_ts") is not None
            and now > ride["eta_arrival_ts"] + 900
        )
        return ride

    def prune_expired_safe_rides(self) -> int:
        now = int(time.time())
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM safe_rides WHERE expires_at < ?", (now - 86400,)
            )
        return cur.rowcount

    # ------------------------------------------------------------------
    # Scheduled trips (AI commute scheduler)
    # ------------------------------------------------------------------
    def save_scheduled_trip(self, trip: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO scheduled_trips
                    (user_id, prompt, route_id, route_short_name, leg_label,
                     origin_lat, origin_lon, origin_name, dest_lat, dest_lon, dest_name,
                     boarding_stop_id, boarding_stop_name, alighting_stop_name,
                     target_time_myt, time_type, recommended_leave_ts, recommended_leave_myt,
                     bus_departure_ts, bus_departure_myt, next_bus_myt, gap_to_next_min,
                     gap_warning, match_type, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    trip.get("user_id", "web-commuter"),
                    trip.get("prompt"),
                    trip.get("route_id"),
                    trip.get("route_short_name"),
                    trip.get("leg_label"),
                    trip.get("origin_lat"),
                    trip.get("origin_lon"),
                    trip.get("origin_name"),
                    trip.get("dest_lat"),
                    trip.get("dest_lon"),
                    trip.get("dest_name"),
                    trip.get("boarding_stop_id"),
                    trip.get("boarding_stop_name"),
                    trip.get("alighting_stop_name"),
                    trip.get("target_time_myt"),
                    trip.get("time_type"),
                    trip.get("recommended_leave_ts"),
                    trip.get("recommended_leave_myt"),
                    trip.get("bus_departure_ts"),
                    trip.get("bus_departure_myt"),
                    trip.get("next_bus_myt"),
                    trip.get("gap_to_next_min"),
                    trip.get("gap_warning"),
                    trip.get("match_type"),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM scheduled_trips WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return dict(row)

    def list_scheduled_trips(self, user_id: str = "web-commuter") -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_trips WHERE user_id = ? ORDER BY id ASC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_scheduled_trip(self, trip_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_trips WHERE id = ?", (trip_id,)
            ).fetchone()
        return dict(row) if row else None

    def delete_scheduled_trip(self, trip_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM scheduled_trips WHERE id = ?", (trip_id,))
        return cur.rowcount > 0

    def update_scheduled_trip_fields(
        self, trip_id: int, fields: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Update dynamic fields (recommended leave, match type, status...) in place."""
        if not fields:
            return self.get_scheduled_trip(trip_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE scheduled_trips SET {cols} WHERE id = ?",
                (*fields.values(), trip_id),
            )
        return self.get_scheduled_trip(trip_id)

    def get_usage_stats(self, user_id: str | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            if user_id:
                logs = conn.execute(
                    "SELECT * FROM trip_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 50",
                    (user_id,),
                ).fetchall()
            else:
                logs = conn.execute(
                    "SELECT * FROM trip_logs ORDER BY created_at DESC LIMIT 50"
                ).fetchall()

            snap_count = conn.execute(
                "SELECT COUNT(*) AS c FROM vehicle_snapshots"
            ).fetchone()["c"]
            arrival_count = conn.execute(
                "SELECT COUNT(*) AS c FROM stop_arrivals"
            ).fetchone()["c"]

        log_dicts = [dict(r) for r in logs]
        caught = [l for l in log_dicts if l["outcome"] == "caught"]
        missed = [l for l in log_dicts if l["outcome"] == "missed"]
        waits = [float(l["wait_min"]) for l in caught if l["wait_min"] is not None]
        saved = [
            float(l["estimated_saved_min"])
            for l in caught
            if l["estimated_saved_min"] is not None
        ]

        return {
            "total_checkins": len(log_dicts),
            "caught_count": len(caught),
            "missed_count": len(missed),
            "avg_wait_min": round(sum(waits) / len(waits), 1) if waits else None,
            "total_saved_min": round(sum(saved), 1) if saved else 0.0,
            "snapshots_logged": int(snap_count),
            "stop_arrivals_logged": int(arrival_count),
            "recent_logs": log_dicts[:10],
        }
