"""APScheduler lifecycle + Turso startup hydration and missed-job recovery."""

from __future__ import annotations

import time
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from backend.alerts_engine import run_stock_alerts, run_traffic_alerts, run_weather_alerts
from backend.calendar_sync import sync_calendar_events
from backend.config import Settings
from backend.db import Database
from backend.gmail_service import scan_sent_followups, sync_gmail_triage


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
