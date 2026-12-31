"""Google Calendar sync for Phase 1 (supports OAuth2 REST API or Apps Script bridge)."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from backend.config import Settings
from backend.db import Database


def _parse_iso_ts(value: str) -> int:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


async def _fetch_from_oauth(settings: Settings) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        tok_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "refresh_token": settings.google_refresh_token,
                "grant_type": "refresh_token",
            },
        )
        tok_res.raise_for_status()
        access_token = tok_res.json()["access_token"]

        now = datetime.now(timezone.utc)
        later = now + timedelta(hours=24)
        cal_id = settings.google_calendar_id or "primary"
        ev_res = await client.get(
            f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
            headers={"Authorization": f"Bearer {access_token}"},
            params={
                "timeMin": now.isoformat(),
                "timeMax": later.isoformat(),
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": 10,
            },
        )
        ev_res.raise_for_status()
        items = ev_res.json().get("items", [])

    events: list[dict[str, Any]] = []
    for item in items:
        if item.get("status") == "cancelled":
            continue
        start_dt = item.get("start", {}).get("dateTime")
        end_dt = item.get("end", {}).get("dateTime")
        if not start_dt or not end_dt:
            continue  # skip all-day events
        attendees = item.get("attendees", [])
        if any(a.get("self") and a.get("responseStatus") == "declined" for a in attendees):
            continue
        events.append(
            {
                "event_id": item.get("id") or hashlib.sha1(f"{start_dt}:{item.get('summary','')}".encode()).hexdigest()[:16],
                "title": item.get("summary") or "Event",
                "start_ts": _parse_iso_ts(start_dt),
                "end_ts": _parse_iso_ts(end_dt),
                "location": item.get("location") or "",
            }
        )
    return events


async def _fetch_from_apps_script(url: str) -> list[dict[str, Any]]:
    target = url if "cal=" in url else (f"{url}&cal=1" if "?" in url else f"{url}?cal=1")
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        res = await client.get(target)
        res.raise_for_status()
        data = res.json()
    ev = data.get("ev")
    if not ev or not ev.get("start") or not ev.get("end"):
        return []
    start_ts = int(ev["start"])
    end_ts = int(ev["end"])
    title = str(ev.get("title") or "Event")
    eid = hashlib.sha1(f"{start_ts}:{title}".encode()).hexdigest()[:16]
    return [{"event_id": eid, "title": title, "start_ts": start_ts, "end_ts": end_ts, "location": ""}]


async def sync_calendar_events(db: Database, settings: Settings) -> dict[str, Any]:
    now_ts = int(time.time())
    has_oauth = bool(settings.google_client_id and settings.google_client_secret and settings.google_refresh_token)
    has_script = bool(settings.google_calendar_script_url)

    if not has_oauth and not has_script:
        db.record_job_run("calendar_sync", "skipped", "No calendar source configured", now_ts + 300, now_ts)
        return {"status": "skipped", "count": 0}

    try:
        if has_oauth:
            events = await _fetch_from_oauth(settings)
        else:
            urls = [u.strip() for u in settings.google_calendar_script_url.split(",") if u.strip()]
            events = []
            for url in urls:
                events.extend(await _fetch_from_apps_script(url))
        db.replace_upcoming_calendar_events(events, now_ts=now_ts)
        db.record_job_run("calendar_sync", "ok", None, now_ts + 300, now_ts)
        return {"status": "ok", "count": len(events)}
    except Exception as exc:
        db.record_job_run("calendar_sync", "error", str(exc), now_ts + 300, now_ts)
        return {"status": "error", "error": str(exc)}
