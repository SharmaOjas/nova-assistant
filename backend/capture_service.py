"""Second Brain quick capture router (tool-calling LLM -> task, event, focus, or note)."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import Settings
from backend.db import Database
from backend.gmail_service import create_google_calendar_event
from backend.llm import parse_capture_with_tools
from backend.state_machine import clean_oled_text


async def handle_capture(text: str, db: Database, settings: Settings) -> dict[str, Any]:
    now_ts = int(time.time())
    tz = ZoneInfo(settings.timezone)
    now_iso = datetime.fromtimestamp(now_ts, tz=tz).isoformat()

    parsed = await parse_capture_with_tools(text, now_iso, settings.timezone, settings)
    tool = parsed["tool"]
    args = parsed.get("args", {})

    if tool == "start_focus_timer":
        mins = max(1, min(180, int(args.get("minutes", 25))))
        task = str(args.get("task") or "Focus").strip()[:40]
        sess = db.start_focus(minutes=mins, task=task, phase="focus", source="capture", now_ts=now_ts)
        item = db.add_captured_item(
            raw_text=text,
            kind="focus",
            title=f"{mins}m Focus: {task}",
            tags=["focus"],
            metadata={"session_id": sess["id"], "minutes": mins},
            status="done",
            now_ts=now_ts,
        )
        flash_title = "FOCUS SAVED"
        flash_sub = clean_oled_text(f"{mins}M {task.upper()}")

    elif tool == "create_calendar_event":
        title = str(args.get("title") or text).strip()[:80]
        start_iso = str(args.get("start_iso") or now_iso)
        dur = int(args.get("duration_minutes") or 30)
        loc = str(args.get("location") or "")
        ev = await create_google_calendar_event(db, settings, title, start_iso, dur, loc)
        item = db.add_captured_item(
            raw_text=text,
            kind="event",
            title=title,
            tags=["calendar"],
            metadata=ev,
            now_ts=now_ts,
        )
        flash_title = "EVENT SAVED"
        flash_sub = clean_oled_text(title.upper())

    elif tool == "create_task":
        title = str(args.get("title") or text).strip()[:120]
        tags = [str(t).lstrip("#")[:20] for t in (args.get("tags") or ["task"])][:5]
        due = str(args.get("due_hint") or "")
        item = db.add_captured_item(
            raw_text=text,
            kind="task",
            title=title,
            tags=tags,
            metadata={"due_hint": due} if due else {},
            now_ts=now_ts,
        )
        flash_title = "TASK SAVED"
        flash_sub = clean_oled_text(title.upper())

    else:
        title = str(args.get("title") or text).strip()[:120]
        tags = [str(t).lstrip("#")[:20] for t in (args.get("tags") or ["note"])][:5]
        item = db.add_captured_item(
            raw_text=text,
            kind="note",
            title=title,
            tags=tags,
            metadata={},
            now_ts=now_ts,
        )
        flash_title = "NOTE SAVED"
        flash_sub = clean_oled_text(title.upper())

    db.enqueue_alert(
        dedupe_key=f"capture:{item['id']}:{now_ts}",
        kind="capture",
        priority=85,
        mode="alert",
        mood="happy",
        icon="check",
        title=flash_title,
        subtitle=flash_sub,
        ttl_seconds=8,
        now_ts=now_ts,
    )
    return {"tool": tool, "item": item}
