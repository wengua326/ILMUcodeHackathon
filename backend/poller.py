"""Background 30-second GTFS-RT poller, stop pass-through detector, replay recorder, and alert dispatcher."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from .config import POLL_INTERVAL_SECONDS
from .db import Database
from .eta_engine import ETAEngine
from .gtfs_realtime import GTFSRealtimeClient, LiveVehicle
from .gtfs_static import GTFSStaticStore

logger = logging.getLogger(__name__)

AlertCallback = Callable[[str, dict[str, Any], str], Awaitable[None]]


class BackgroundPoller:
    """Runs every 30s to log snapshots, detect stop arrivals, record replay frames, and trigger alerts."""

    def __init__(
        self,
        gtfs: GTFSStaticStore,
        rt: GTFSRealtimeClient,
        eta_engine: ETAEngine,
        db: Database,
        alert_callback: AlertCallback | None = None,
    ) -> None:
        self.gtfs = gtfs
        self.rt = rt
        self.eta_engine = eta_engine
        self.db = db
        self.alert_callback = alert_callback

        self._task: asyncio.Task[None] | None = None
        # Created lazily in start(): an Event bound to the loop active at __init__
        # breaks when later lifespans run on a different event loop.
        self._stop_event: asyncio.Event | None = None
        # Track previous projected distance along shape per vehicle_id to detect stop crossings
        self._prev_vehicle_progress: dict[str, tuple[str, float]] = {}
        self.poll_count: int = 0
        self.last_poll_duration_ms: int = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event = asyncio.Event()
            self._task = asyncio.create_task(self._run_loop(), name="gtfs-rt-poller")
            logger.info("Background GTFS-RT poller started (interval=%ds)", POLL_INTERVAL_SECONDS)

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def poll_once(self) -> int:
        t0 = time.monotonic()
        vehicles = await asyncio.to_thread(self.rt.fetch_live, self.gtfs)
        now = int(time.time())

        if vehicles:
            await asyncio.to_thread(
                self.db.insert_snapshots, now, [v.to_dict() for v in vehicles]
            )
            await asyncio.to_thread(self._detect_stop_arrivals, vehicles, now)

            # Save a real replay frame every 4 polls (~2 min) when vehicles are active
            if self.poll_count % 4 == 0 and len(vehicles) >= 5:
                await asyncio.to_thread(
                    self.db.save_replay_frame, now, [v.to_dict() for v in vehicles]
                )

        # Periodically prune old raw snapshots (> 48h)
        if self.poll_count % 120 == 1:
            await asyncio.to_thread(self.db.prune_old_snapshots, 48)

        # Evaluate active proactive watchers
        await self._evaluate_watchers(now)

        self.poll_count += 1
        self.last_poll_duration_ms = int((time.monotonic() - t0) * 1000)
        return len(vehicles)

    def _detect_stop_arrivals(self, vehicles: list[LiveVehicle], now_ts: int) -> None:
        """Detect when a bus passes a stop along its shape and record to `stop_arrivals`."""
        for v in vehicles:
            if not v.route_id:
                continue
            shape_id = self.gtfs.resolve_shape_for_vehicle(
                v.trip_id, v.route_id, v.lat, v.lon
            )
            if not shape_id:
                continue

            d_bus, err_m = self.gtfs.project_point_onto_shape(shape_id, v.lat, v.lon)
            if err_m > 180.0:
                continue

            prev = self._prev_vehicle_progress.get(v.vehicle_id)
            self._prev_vehicle_progress[v.vehicle_id] = (shape_id, d_bus)

            stops = self.gtfs.shape_stops.get(shape_id, [])
            if not stops:
                continue

            if prev is not None and prev[0] == shape_id:
                prev_d = prev[1]
                # Only count realistic forward motion (<= 1.5 km per poll)
                if prev_d < d_bus <= prev_d + 1500.0:
                    for s in stops:
                        if prev_d < s.dist_along_shape_m <= d_bus:
                            self.db.record_stop_arrival(
                                route_id=v.route_id,
                                stop_id=s.stop_id,
                                trip_id=v.trip_id or v.vehicle_id,
                                vehicle_id=v.vehicle_id,
                                observed_at=v.timestamp or now_ts,
                            )
            else:
                # First sighting directly at a stop (within 55m)
                for s in stops:
                    if abs(d_bus - s.dist_along_shape_m) <= 55.0:
                        self.db.record_stop_arrival(
                            route_id=v.route_id,
                            stop_id=s.stop_id,
                            trip_id=v.trip_id or v.vehicle_id,
                            vehicle_id=v.vehicle_id,
                            observed_at=v.timestamp or now_ts,
                        )

    async def _evaluate_watchers(self, now_ts: int) -> None:
        if self.alert_callback is None:
            return
        watchers = await asyncio.to_thread(self.db.get_active_watchers, now_ts)
        for watcher in watchers:
            user_id = watcher["user_id"]
            route_id = watcher["route_id"]
            stop_id = watcher["stop_id"]
            lat = watcher.get("user_lat")
            lon = watcher.get("user_lon")
            if lat is None or lon is None:
                stop_info = self.gtfs.stops.get(stop_id)
                if not stop_info:
                    continue
                lat, lon = stop_info["lat"], stop_info["lon"]

            try:
                result = await asyncio.to_thread(
                    self.eta_engine.evaluate,
                    route_id=route_id,
                    stop_id=stop_id,
                    user_lat=float(lat),
                    user_lon=float(lon),
                    demo_mode=False,
                    now_ts=now_ts,
                )
            except Exception as exc:
                logger.debug("Watcher eval skipped for %s: %s", user_id, exc)
                continue

            state = result["decision"]["state"]
            if state not in ("get_ready", "leave_now"):
                continue

            fresh_buses = [b for b in result["upcoming_buses"] if not b["is_stale"]]
            if not fresh_buses:
                continue
            trip_key = fresh_buses[0]["trip_id"] or fresh_buses[0]["vehicle_id"]

            already_sent = await asyncio.to_thread(
                self.db.has_sent_alert, user_id, trip_key, state
            )
            if already_sent:
                continue

            try:
                await self.alert_callback(user_id, result, state)
                await asyncio.to_thread(self.db.mark_alert_sent, user_id, trip_key, state)
            except Exception as exc:
                logger.warning("Failed to dispatch alert to %s: %s", user_id, exc)

    async def _run_loop(self) -> None:
        while self._stop_event is None or not self._stop_event.is_set():
            try:
                count = await self.poll_once()
                logger.debug("Polled %d live Rapid KL buses (%dms)", count, self.last_poll_duration_ms)
            except Exception as exc:
                logger.warning("Poller cycle error: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=POLL_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                pass
