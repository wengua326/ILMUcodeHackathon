"""Proactive Telegram Bot for JomBas (Rapid KL Smart Commute Assistant)."""

from __future__ import annotations

import logging
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import COMMUTE_PRESETS, TELEGRAM_BOT_TOKEN
from .db import Database
from .eta_engine import ETAEngine
from .gtfs_static import GTFSStaticStore

logger = logging.getLogger(__name__)


def _format_eta_message(result: dict[str, Any], header_prefix: str = "") -> str:
    route = result["route"]
    stop = result["stop"]
    dec = result["decision"]
    weather = result["weather"]
    walk = result["walking"]
    history = result["history"]

    state_icon = {
        "wait": "🟢",
        "get_ready": "🟡",
        "leave_now": "🟠",
        "too_late": "🔴",
        "stale_only": "⚠️",
        "no_buses": "🌙",
    }.get(dec["state"], "🚌")

    lines = []
    if header_prefix:
        lines.append(header_prefix)
    lines.append(f"{state_icon} *{dec['headline']}*")
    lines.append(f"_{dec['subtext']}_")
    lines.append("")
    lines.append(f"🚌 *Route {route['route_short_name']}* · {stop['stop_name']}")
    lines.append(
        f"🚶 Walk: ~{walk['adjusted_walk_min']} min ({walk['distance_m']} m) + 2 min buffer"
    )

    if weather["umbrella_alert"]:
        lines.append(f"☔ {weather['condition']} — {weather['advisory']}")
    else:
        lines.append(f"🌤 {weather['condition']} ({weather['advisory']})")

    if result["upcoming_buses"]:
        lines.append("")
        lines.append("*Upcoming buses:*")
        for idx, b in enumerate(result["upcoming_buses"][:3], start=1):
            stale_tag = " [STALE GPS]" if b["is_stale"] else ""
            jam_tag = " [SLOW TRAFFIC]" if b["possible_traffic_delay"] else ""
            lines.append(
                f"{idx}. `{b['license_plate']}` — {b['context_line']}{stale_tag}{jam_tag}"
            )

    if result.get("bunching_alert"):
        lines.append("")
        lines.append(f"⚠️ {result['bunching_alert']['message']}")

    if result.get("last_bus") and result["last_bus"].get("warn_last_bus"):
        lines.append(
            f"🌙 *Last bus alert:* Final scheduled bus is around {result['last_bus']['last_bus_time']} MYT!"
        )

    lines.append("")
    lines.append(f"📊 History: {history['summary']}")
    return "\n".join(lines)


class JomBasTelegramBot:
    """Manages Telegram bot lifecycle, commands, inline check-in buttons, and proactive alerts."""

    def __init__(
        self,
        gtfs: GTFSStaticStore,
        eta_engine: ETAEngine,
        db: Database,
        token: str = TELEGRAM_BOT_TOKEN,
    ) -> None:
        self.gtfs = gtfs
        self.eta_engine = eta_engine
        self.db = db
        self.token = token
        self.app: Application | None = None

    async def start(self) -> None:
        if not self.token:
            logger.info("TELEGRAM_BOT_TOKEN not configured; Telegram bot disabled (web dashboard active).")
            return

        self.app = Application.builder().token(self.token).build()
        self.app.add_handler(CommandHandler("start", self.cmd_start))
        self.app.add_handler(CommandHandler("id", self.cmd_id))
        self.app.add_handler(CommandHandler("setup", self.cmd_setup))
        self.app.add_handler(CommandHandler("now", self.cmd_now))
        self.app.add_handler(CommandHandler("watch", self.cmd_watch))
        self.app.add_handler(CommandHandler("stopwatch", self.cmd_stopwatch))
        self.app.add_handler(CommandHandler("stats", self.cmd_stats))
        self.app.add_handler(CallbackQueryHandler(self.handle_callback))
        self.app.add_handler(MessageHandler(filters.LOCATION, self.handle_location))

        await self.app.initialize()
        await self.app.start()
        if self.app.updater:
            await self.app.updater.start_polling(drop_pending_updates=True)
        logger.info("JomBas Telegram Bot started polling.")

    async def stop(self) -> None:
        if self.app is None:
            return
        if self.app.updater:
            await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()
        self.app = None

    async def send_proactive_alert(
        self, user_id: str, result: dict[str, Any], stage: str
    ) -> None:
        if self.app is None:
            return
        prefix = (
            "🚨 *TIME TO LEAVE NOW!*"
            if stage == "leave_now"
            else "⏰ *GET READY SOON*"
        )
        msg = _format_eta_message(result, header_prefix=prefix)
        route_id = result["route"]["route_id"]
        stop_id = result["stop"]["stop_id"]
        trip_id = (
            result["upcoming_buses"][0]["trip_id"]
            if result["upcoming_buses"]
            else "unknown"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ I caught it",
                        callback_data=f"checkin:caught:{route_id}:{stop_id}:{trip_id}",
                    ),
                    InlineKeyboardButton(
                        "❌ Missed it",
                        callback_data=f"checkin:missed:{route_id}:{stop_id}:{trip_id}",
                    ),
                ],
                [InlineKeyboardButton("🔕 Stop Watch", callback_data="watch:stop")],
            ]
        )
        await self.app.bot.send_message(
            chat_id=int(user_id),
            text=msg,
            parse_mode="Markdown",
            reply_markup=keyboard,
        )

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat:
            return
        buttons = [
            [
                InlineKeyboardButton(
                    f"🚌 {p['label']}", callback_data=f"preset:{p['id']}"
                )
            ]
            for p in COMMUTE_PRESETS
        ]
        chat_id = update.effective_chat.id
        text = (
            f"🛡️ *Safe Ride Chat ID:* `{chat_id}`\n"
            "_(Tap the number above to copy for 1-tap Silent SOS & Live Location)_\n\n"
            "👋 *Selamat datang ke JomBas!*\n"
            "Your proactive Rapid KL commute assistant — tells you *exactly when to leave* "
            "based on live bus GPS, walking time, and KL rain.\n\n"
            "Pick a quick KL route preset below, or run:\n"
            "• `/id` — show your Safe Ride Chat ID anytime\n"
            "• `/setup <route>` — e.g. `/setup T789` or `/setup 783`\n"
            "• `/now` — instant bus & leave-time check\n"
            "• `/watch` — proactive *Leave Now* alerts for 60 min\n"
            "• `/stopwatch` — pause alerts\n"
            "• `/stats` — your wait-time & trips log"
        )
        await update.effective_chat.send_message(
            text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons)
        )

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        await update.effective_chat.send_message(
            f"🛡️ Your JomBas Safe Ride Chat ID:\n`{chat_id}`\n\n"
            "Tap to copy and paste it into Safe Ride in JomBas.",
            parse_mode="Markdown",
        )

    async def cmd_setup(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.effective_user:
            return
        args = context.args or []
        if not args:
            await self.cmd_start(update, context)
            return

        query = args[0].strip().upper()
        matched_route = None
        for rid, rinfo in self.gtfs.routes.items():
            if rid.upper() == query or rinfo["route_short_name"].upper() == query:
                matched_route = rinfo
                break

        if not matched_route:
            await update.effective_chat.send_message(
                f"Could not find Rapid KL route `{query}`. Try `/setup T789`, `/setup 783`, or `/setup 750`.",
                parse_mode="Markdown",
            )
            return

        stops = self.gtfs.get_route_stops(matched_route["route_id"])[:12]
        buttons = [
            [
                InlineKeyboardButton(
                    f"{s['stop_sequence']}. {s['stop_name'][:38]}",
                    callback_data=f"setstop:{matched_route['route_id']}:{s['stop_id']}",
                )
            ]
            for s in stops
        ]
        await update.effective_chat.send_message(
            f"Choose your boarding stop for *Route {matched_route['route_short_name']}* "
            f"({matched_route['route_long_name']}):",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )

    async def handle_location(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not update.effective_user or not update.message or not update.message.location:
            return
        loc = update.message.location
        self.db.upsert_user_profile(
            user_id=str(update.effective_user.id),
            channel="telegram",
            user_lat=loc.latitude,
            user_lon=loc.longitude,
        )
        await update.message.reply_text(
            "📍 Saved your walking starting point! Run /now to check your bus or /watch for Leave Now alerts."
        )

    async def cmd_now(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.effective_user:
            return
        uid = str(update.effective_user.id)
        profile = self.db.get_user_profile(uid)
        if not profile or not profile.get("route_id") or not profile.get("stop_id"):
            # Use default T789 preset for instant value
            p = COMMUTE_PRESETS[0]
            profile = self.db.upsert_user_profile(
                user_id=uid,
                channel="telegram",
                route_id=p["route_id"],
                stop_id=p["stop_id"],
                user_lat=p["user_lat"],
                user_lon=p["user_lon"],
            )

        stop = self.gtfs.stops.get(profile["stop_id"], {})
        lat = profile.get("user_lat") or stop.get("lat", 3.11)
        lon = profile.get("user_lon") or stop.get("lon", 101.66)

        result = self.eta_engine.evaluate(
            route_id=profile["route_id"],
            stop_id=profile["stop_id"],
            user_lat=float(lat),
            user_lon=float(lon),
            demo_mode=False,
        )
        trip_id = (
            result["upcoming_buses"][0]["trip_id"]
            if result["upcoming_buses"]
            else "none"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔔 Watch 60 min", callback_data="watch:start"),
                    InlineKeyboardButton(
                        "✅ I caught it",
                        callback_data=f"checkin:caught:{profile['route_id']}:{profile['stop_id']}:{trip_id}",
                    ),
                    InlineKeyboardButton(
                        "❌ Missed it",
                        callback_data=f"checkin:missed:{profile['route_id']}:{profile['stop_id']}:{trip_id}",
                    ),
                ]
            ]
        )
        await update.effective_chat.send_message(
            _format_eta_message(result),
            parse_mode="Markdown",
            reply_markup=keyboard,
        )

    async def cmd_watch(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.effective_user:
            return
        uid = str(update.effective_user.id)
        profile = self.db.get_user_profile(uid)
        if not profile or not profile.get("route_id"):
            await update.effective_chat.send_message(
                "Please pick a route first with /start or `/setup T789`.",
                parse_mode="Markdown",
            )
            return
        until = int(time.time()) + 3600
        self.db.upsert_user_profile(user_id=uid, watch_until=until)
        route = self.gtfs.routes.get(profile["route_id"], {})
        stop = self.gtfs.stops.get(profile["stop_id"], {})
        await update.effective_chat.send_message(
            f"🔔 *Proactive watch ON for 60 minutes!*\n"
            f"Route *{route.get('route_short_name', profile['route_id'])}* at *{stop.get('stop_name', profile['stop_id'])}*.\n"
            f"I'll message you when it's time to get ready and *Leave NOW* (no spam). Use /stopwatch to pause.",
            parse_mode="Markdown",
        )

    async def cmd_stopwatch(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not update.effective_chat or not update.effective_user:
            return
        self.db.upsert_user_profile(
            user_id=str(update.effective_user.id), watch_until=0
        )
        await update.effective_chat.send_message("🔕 Proactive alerts paused.")

    async def cmd_stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.effective_user:
            return
        stats = self.db.get_usage_stats(user_id=str(update.effective_user.id))
        avg_wait = f"{stats['avg_wait_min']} min" if stats["avg_wait_min"] is not None else "—"
        msg = (
            "📊 *Your JomBas Commute Impact*\n"
            f"• Trips logged: *{stats['total_checkins']}* "
            f"(✅ {stats['caught_count']} caught / ❌ {stats['missed_count']} missed)\n"
            f"• Average stop wait: *{avg_wait}*\n"
            f"• Est. waiting time saved: *~{stats['total_saved_min']:.0f} min*\n"
            f"• Live KL snapshots collected: `{stats['snapshots_logged']}`"
        )
        await update.effective_chat.send_message(msg, parse_mode="Markdown")

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        await query.answer()
        uid = str(update.effective_user.id)
        data = query.data or ""

        if data.startswith("preset:"):
            pid = data.split(":", 1)[1]
            preset = next((p for p in COMMUTE_PRESETS if p["id"] == pid), None)
            if preset:
                self.db.upsert_user_profile(
                    user_id=uid,
                    channel="telegram",
                    route_id=preset["route_id"],
                    stop_id=preset["stop_id"],
                    user_lat=preset["user_lat"],
                    user_lon=preset["user_lon"],
                )
                await query.edit_message_text(
                    f"✅ Saved *{preset['label']}*!\n"
                    f"Send your Telegram location anytime to personalize your walking time, "
                    f"or tap /now and /watch right away.",
                    parse_mode="Markdown",
                )
        elif data.startswith("setstop:"):
            _, rid, sid = data.split(":", 2)
            stop = self.gtfs.stops.get(sid, {})
            self.db.upsert_user_profile(
                user_id=uid,
                channel="telegram",
                route_id=rid,
                stop_id=sid,
                user_lat=stop.get("lat"),
                user_lon=stop.get("lon"),
            )
            await query.edit_message_text(
                f"✅ Saved stop *{stop.get('stop_name', sid)}*!\n"
                f"Share your 📍 location (paperclip → Location) so I can calculate your exact walking time, then run /now or /watch.",
                parse_mode="Markdown",
            )
        elif data == "watch:start":
            self.db.upsert_user_profile(
                user_id=uid, watch_until=int(time.time()) + 3600
            )
            await query.message.reply_text(
                "🔔 Proactive Leave Now alerts activated for the next 60 minutes!"
            )
        elif data == "watch:stop":
            self.db.upsert_user_profile(user_id=uid, watch_until=0)
            await query.message.reply_text("🔕 Proactive alerts paused.")
        elif data.startswith("checkin:"):
            parts = data.split(":")
            if len(parts) >= 5:
                _, outcome, rid, sid, tid = parts[:5]
                wait_min = 3.0 if outcome == "caught" else None
                saved_min = 8.0 if outcome == "caught" else 0.0
                self.db.log_trip_checkin(
                    user_id=uid,
                    channel="telegram",
                    route_id=rid,
                    stop_id=sid,
                    trip_id=tid,
                    outcome=outcome,
                    wait_min=wait_min,
                    estimated_saved_min=saved_min,
                )
                label = "✅ Logged: Caught the bus!" if outcome == "caught" else "❌ Logged: Missed the bus."
                await query.message.reply_text(
                    f"{label} Thank you — this improves your personal commute stats (/stats)."
                )
