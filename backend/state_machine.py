"""Priority state machine generating compact OLED payloads (<=21 chars/line)."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import Settings
from backend.db import Database

OLED_MAX_CHARS = 21


def clean_oled_text(text: str, max_len: int = OLED_MAX_CHARS) -> str:
    """Keep plain printable ASCII <= 21 chars so SSD1306 textSize(1) never wraps."""
    ascii_only = text.encode("ascii", "ignore").decode("ascii")
    collapsed = re.sub(r"\s+", " ", ascii_only).strip()
    return collapsed[:max_len]


def is_night_hour(hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def compute_display_state(
    db: Database, settings: Settings, now_ts: int | None = None
) -> dict[str, Any]:
    ts = now_ts or int(time.time())

    # Hydrate/settle any expired focus sessions first (even between APScheduler ticks)
    db.complete_expired_focus_sessions(ts)

    # 1. High-priority interrupts (15-20s bursts, priority >= 80)
    urgent = db.get_active_alerts(min_priority=80, now_ts=ts)
    if urgent:
        top = urgent[0]
        rem = max(1, min(int(top["ttl_seconds"]), int(top["expires_at"]) - ts))
        return {
            "mode": top["mode"],
            "mood": top["mood"],
            "icon": top["icon"],
            "title": clean_oled_text(top["title"]),
            "subtitle": clean_oled_text(top["subtitle"]),
            "priority": int(top["priority"]),
            "ttl_seconds": rem,
        }

    # 2. Active Focus / Break session (Priority 55-60)
    focus = db.get_active_focus()
    if focus:
        is_break = focus["phase"] == "break"
        if focus["paused_at"] is not None:
            rem = max(0, int(focus["remaining_sec"] or 0))
            mm, ss = divmod(rem, 60)
            return {
                "mode": "focus",
                "mood": "neutral",
                "icon": "pause",
                "title": clean_oled_text(f"PAUSED {mm:02d}:{ss:02d}"),
                "subtitle": clean_oled_text(focus["task"]),
                "priority": 55,
                "ttl_seconds": 30,
            }
        rem = max(1, int(focus["ends_at"]) - ts)
        mm, ss = divmod(rem, 60)
        label = "BREAK" if is_break else "FOCUS"
        mood = "happy" if is_break else "angry"
        return {
            "mode": "focus",
            "mood": mood,
            "icon": "timer",
            "title": clean_oled_text(f"{mm:02d}:{ss:02d} {label}"),
            "subtitle": clean_oled_text("Break time" if is_break else focus["task"]),
            "priority": 60,
            "ttl_seconds": rem,
        }

    # 3. Medium-priority notifications (priority >= 45)
    medium = db.get_active_alerts(min_priority=45, now_ts=ts)
    if medium:
        top = medium[0]
        rem = max(1, min(int(top["ttl_seconds"]), int(top["expires_at"]) - ts))
        return {
            "mode": top["mode"],
            "mood": top["mood"],
            "icon": top["icon"],
            "title": clean_oled_text(top["title"]),
            "subtitle": clean_oled_text(top["subtitle"]),
            "priority": int(top["priority"]),
            "ttl_seconds": rem,
        }

    # 4. Google Calendar event within lead window (default 15 min before start)
    lead_min = int(db.get_setting("calendar_plan_lead_minutes", settings.calendar_plan_lead_minutes))
    ev = db.get_relevant_calendar_event(lead_minutes=lead_min, now_ts=ts)
    if ev:
        start_ts = int(ev["start_ts"])
        end_ts = int(ev["end_ts"])
        if start_ts > ts:
            mins = max(1, (start_ts - ts + 59) // 60)
            title = f"IN {mins}M"
        else:
            title = "NOW"
        return {
            "mode": "plan",
            "mood": "neutral",
            "icon": "calendar",
            "title": clean_oled_text(title),
            "subtitle": clean_oled_text(ev["title"]),
            "priority": 40,
            "ttl_seconds": max(15, min(60, end_ts - ts)),
        }

    # 5. Late-night sleepy eyes
    night_enabled = bool(db.get_setting("night_enabled", True))
    night_start = int(db.get_setting("night_start_hour", settings.night_start_hour))
    night_end = int(db.get_setting("night_end_hour", settings.night_end_hour))
    tz = ZoneInfo(settings.timezone)
    local_hour = datetime.fromtimestamp(ts, tz=tz).hour
    if night_enabled and is_night_hour(local_hour, night_start, night_end):
        return {
            "mode": "eyes",
            "mood": "sleepy",
            "icon": "moon",
            "title": "",
            "subtitle": "",
            "priority": 20,
            "ttl_seconds": 60,
        }

    # 6. Default Idle Eyes (honour temporary mood override, else evening step accountability)
    mood = "happy"
    override = db.get_setting("mood_override")
    if isinstance(override, dict) and int(override.get("expires_at", 0)) > ts:
        mood = str(override.get("mood", "happy"))
    else:
        evening_start = int(db.get_setting("evening_start_hour", settings.evening_start_hour))
        step_target = int(db.get_setting("daily_step_target", settings.daily_step_target))
        if local_hour >= evening_start and step_target > 0:
            stats = db.get_daily_stats(ts)
            steps = stats.get("steps")
            if steps is not None and int(steps) < step_target:
                mood = "tired"

    return {
        "mode": "eyes",
        "mood": mood,
        "icon": "none",
        "title": "",
        "subtitle": "",
        "priority": 10,
        "ttl_seconds": 60,
    }
