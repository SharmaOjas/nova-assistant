"""APScheduler lifecycle + Turso startup hydration and missed-job recovery."""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from backend.alerts_engine import run_stock_alerts, run_traffic_alerts, run_weather_alerts
from backend.calendar_sync import sync_calendar_events
from backend.config import Settings
from backend.db import Database
from backend.gmail_service import scan_sent_followups, sync_gmail_triage
from backend.llm import generate_bedside_brief


async def run_daily_briefing(
    db: Database, settings: Settings, slot: str = "auto", now_ts: int | None = None
) -> dict:
    ts = now_ts or int(time.time())
    tz = ZoneInfo(settings.timezone)
    dt = datetime.fromtimestamp(ts, tz=tz)
    date_str = dt.strftime("%Y-%m-%d")
    if slot == "auto":
        slot = "morning" if 7 <= dt.hour < 12 else ("evening" if 20 <= dt.hour <= 23 else "check")

    dedupe = f"brief:{slot}:{date_str}"
    is_new = db.mark_event_processed(dedupe, "brief", dedupe, {"slot": slot}, ttl_seconds=18 * 3600, now_ts=ts)
    if not is_new:
        return {"status": "deduped", "slot": slot}

    brief = await generate_bedside_brief(
        weather=db.get_setting("latest_weather"),
        next_event=db.get_next_calendar_event(ts),
        mail_items=db.list_mail_items(limit=8),
        tasks=db.list_captured_items(limit=10),
        ai_stocks=(db.get_setting("stock_quotes") or {}).get("ai_digest"),
        settings=settings,
        mail_ai=db.get_setting("mail_ai_digest"),
        internships=db.list_internships(limit=15),
    )
    brief["updated_at"] = ts
    brief["slot"] = slot
    db.set_setting("bedside_brief", brief, ts)
    if slot in ("morning", "evening"):
        db.enqueue_alert(
            dedupe_key=dedupe,
            kind="brief",
            priority=82,
            mode="msg",
            mood="happy",
            icon="msg",
            title=brief["oled_title"],
            subtitle=brief["oled_subtitle"],
            ttl_seconds=25,
            now_ts=ts,
        )
    db.record_job_run("daily_briefing", "ok", slot, ts + 3600, ts)
    return {"status": "ok", "slot": slot, "brief": brief}


def create_scheduler(db: Database, settings: Settings) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=ZoneInfo(settings.timezone))

    async def focus_watchdog() -> None:
        now_ts = int(time.time())
        db.complete_expired_focus_sessions(now_ts)
        db.record_job_run("focus_watchdog", "ok", None, now_ts + 15, now_ts)

    async def calendar_job() -> None:
        await sync_calendar_events(db, settings)

    async def gmail_job() -> None:
        await sync_gmail_triage(db, settings)

    async def followup_job() -> None:
        await scan_sent_followups(db, settings)

    async def stock_job() -> None:
        await run_stock_alerts(db, settings)

    async def traffic_job() -> None:
        await run_traffic_alerts(db, settings)

    async def weather_job() -> None:
        await run_weather_alerts(db, settings)

    async def morning_brief_job() -> None:
        await run_daily_briefing(db, settings, slot="morning")

    async def evening_brief_job() -> None:
        await run_daily_briefing(db, settings, slot="evening")

    async def cleanup_job() -> None:
        now_ts = int(time.time())
        db.prune_expired(now_ts)
        db.record_job_run("cleanup_job", "ok", None, now_ts + 600, now_ts)

    scheduler.add_job(focus_watchdog, "interval", seconds=15, id="focus_watchdog", replace_existing=True)
    scheduler.add_job(calendar_job, "interval", minutes=5, id="calendar_sync", replace_existing=True)
    scheduler.add_job(
        gmail_job,
        "interval",
        minutes=max(1, settings.gmail_sync_interval_minutes),
        id="gmail_sync",
        replace_existing=True,
    )
    scheduler.add_job(followup_job, "cron", hour=9, minute=0, id="followup_scan", replace_existing=True)
    scheduler.add_job(morning_brief_job, "cron", hour=8, minute=0, id="morning_brief", replace_existing=True)
    scheduler.add_job(evening_brief_job, "cron", hour=21, minute=30, id="evening_brief", replace_existing=True)
    scheduler.add_job(stock_job, "interval", minutes=5, id="stock_signals", replace_existing=True)
    scheduler.add_job(traffic_job, "interval", minutes=2, id="traffic_alerts", replace_existing=True)
    scheduler.add_job(weather_job, "interval", minutes=15, id="weather_alerts", replace_existing=True)
    scheduler.add_job(cleanup_job, "interval", minutes=10, id="cleanup_job", replace_existing=True)
    return scheduler


async def hydrate_and_recover(db: Database, settings: Settings) -> None:
    """Hydrate schema, settle expired focus sessions, and catch up missed jobs after spin-down."""
    db.init_schema()
    now_ts = int(time.time())
    db.complete_expired_focus_sessions(now_ts)
    db.prune_expired(now_ts)

    last_cal = db.get_job_last_run("calendar_sync")
    if last_cal is None or (now_ts - last_cal) >= 300:
        await sync_calendar_events(db, settings)

    gmail_interval = max(1, settings.gmail_sync_interval_minutes) * 60
    last_gmail = db.get_job_last_run("gmail_sync")
    if last_gmail is None or (now_ts - last_gmail) >= gmail_interval:
        await sync_gmail_triage(db, settings)

    last_followup = db.get_job_last_run("followup_scan")
    if last_followup is None or (now_ts - last_followup) >= 86400:
        await scan_sent_followups(db, settings)

    last_traffic = db.get_job_last_run("traffic_alerts")
    if last_traffic is None or (now_ts - last_traffic) >= 120:
        await run_traffic_alerts(db, settings, now_ts=now_ts)

    last_weather = db.get_job_last_run("weather_alerts")
    if last_weather is None or (now_ts - last_weather) >= 900:
        await run_weather_alerts(db, settings, now_ts=now_ts)

    last_stock = db.get_job_last_run("stock_signals")
    if last_stock is None or (now_ts - last_stock) >= 300:
        await run_stock_alerts(db, settings, now_ts=now_ts)

    # Catch up Morning (08:00-11:59) or Bedside Evening (21:00-23:30) briefing if missed during spin-down
    local_hour = datetime.fromtimestamp(now_ts, tz=ZoneInfo(settings.timezone)).hour
    if 8 <= local_hour <= 11 or 21 <= local_hour <= 23:
        await run_daily_briefing(db, settings, slot="auto", now_ts=now_ts)
