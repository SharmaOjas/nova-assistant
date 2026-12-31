"""APScheduler lifecycle + Turso startup hydration and missed-job recovery."""

from __future__ import annotations

import time
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from backend.calendar_sync import sync_calendar_events
from backend.config import Settings
from backend.db import Database


def create_scheduler(db: Database, settings: Settings) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=ZoneInfo(settings.timezone))

    async def focus_watchdog() -> None:
        now_ts = int(time.time())
        db.complete_expired_focus_sessions(now_ts)
        db.record_job_run("focus_watchdog", "ok", None, now_ts + 15, now_ts)

    async def calendar_job() -> None:
        await sync_calendar_events(db, settings)

    async def cleanup_job() -> None:
        now_ts = int(time.time())
        db.prune_expired(now_ts)
        db.record_job_run("cleanup_job", "ok", None, now_ts + 600, now_ts)

    scheduler.add_job(focus_watchdog, "interval", seconds=15, id="focus_watchdog", replace_existing=True)
    scheduler.add_job(calendar_job, "interval", minutes=5, id="calendar_sync", replace_existing=True)
    scheduler.add_job(cleanup_job, "interval", minutes=10, id="cleanup_job", replace_existing=True)
    return scheduler


async def hydrate_and_recover(db: Database, settings: Settings) -> None:
    """Hydrate schema, settle focus sessions that finished while spun down, and catch up missed jobs."""
    db.init_schema()
    now_ts = int(time.time())
    db.complete_expired_focus_sessions(now_ts)
    db.prune_expired(now_ts)

    last_cal = db.get_job_last_run("calendar_sync")
    if last_cal is None or (now_ts - last_cal) >= 300:
        await sync_calendar_events(db, settings)
