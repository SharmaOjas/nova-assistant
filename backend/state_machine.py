"""Priority state machine generating compact OLED payloads (<=21 chars/line)."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import Settings
from backend.db import Database

OLED_MAX_CHARS = 21
SCREEN_ORDER = ["auto", "clock", "plan", "focus", "mail", "weather", "stocks", "radar"]
ROTATE_SCREENS = ["eyes", "clock", "plan", "weather", "stocks", "mail", "radar"]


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


def display_signature(payload: dict[str, Any]) -> str:
    """Compact signature for long-polling; ignores Focus countdown seconds since ESP32 ticks locally."""
    title = str(payload.get("title", ""))
    if payload.get("mode") == "focus" and ("FOCUS" in title or "BREAK" in title):
        title = title.split(" ", 1)[-1]
    raw = (
        f"{payload.get('mode')}|{payload.get('mood')}|{payload.get('icon')}|"
        f"{title}|{payload.get('subtitle')}|{payload.get('priority')}"
    )
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


def get_active_screen_override(db: Database, now_ts: int | None = None) -> tuple[str, int]:
    """Return (screen_name, remaining_ttl_sec) or ('auto', 0) if inactive/expired."""
    ts = now_ts or int(time.time())
    ov = db.get_setting("screen_override")
    if isinstance(ov, dict) and int(ov.get("expires_at", 0)) > ts:
        screen = str(ov.get("screen", "auto"))
        if screen in {"clock", "plan", "focus", "mail", "weather", "stocks", "radar", "msg"}:
            return screen, int(ov["expires_at"]) - ts
    return "auto", 0


def _render_focus_payload(db: Database, focus: dict[str, Any], ts: int, priority: int) -> dict[str, Any]:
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
            "priority": priority,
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
        "priority": priority,
        "ttl_seconds": rem,
    }


def _render_screen_override(
    db: Database, settings: Settings, screen: str, rem_override: int, ts: int
) -> dict[str, Any]:
    ttl = max(5, min(60, rem_override))
    tz = ZoneInfo(settings.timezone)
    dt = datetime.fromtimestamp(ts, tz=tz)

    if screen == "clock":
        hour_12 = dt.strftime("%I").lstrip("0") or "12"
        return {
            "mode": "clock",
            "mood": "neutral",
            "icon": "timer",
            "title": clean_oled_text(f"{hour_12}:{dt.strftime('%M %p')}"),
            "subtitle": clean_oled_text(dt.strftime("%a %d %b").upper()),
            "priority": 75,
            "ttl_seconds": ttl,
        }

    if screen == "plan":
        ev = db.get_next_calendar_event(ts)
        if not ev:
            return {
                "mode": "plan",
                "mood": "neutral",
                "icon": "calendar",
                "title": "NEXT UP",
                "subtitle": "NOTHING PLANNED",
                "priority": 75,
                "ttl_seconds": ttl,
            }
        start_ts = int(ev["start_ts"])
        if start_ts > ts:
            mins = max(1, (start_ts - ts + 59) // 60)
            title = f"IN {mins}M" if mins < 60 else f"IN {mins // 60}H{mins % 60:02d}M"
        else:
            title = "NOW"
        return {
            "mode": "plan",
            "mood": "neutral",
            "icon": "calendar",
            "title": clean_oled_text(title),
            "subtitle": clean_oled_text(ev["title"]),
            "priority": 75,
            "ttl_seconds": ttl,
        }

    if screen == "focus":
        focus = db.get_active_focus()
        if focus:
            payload = _render_focus_payload(db, focus, ts, priority=75)
            payload["ttl_seconds"] = min(int(payload["ttl_seconds"]), rem_override)
            return payload
        stats = db.get_daily_stats(ts)
        return {
            "mode": "focus",
            "mood": "angry",
            "icon": "timer",
            "title": clean_oled_text(f"{stats['focus_minutes']}M TODAY"),
            "subtitle": clean_oled_text(f"{stats['sessions_completed']} SESS {stats['streak_days']}D STRK"),
            "priority": 75,
            "ttl_seconds": ttl,
        }

    if screen == "mail":
        ready = db.count_ready_drafts()
        mails = db.list_mail_items(limit=1)
        if ready > 0:
            title = f"{ready} DRAFTS READY"
            sub = mails[0]["subject"] if mails else "CHECK GMAIL DRAFTS"
        elif mails:
            title = mails[0]["sender"].split("<")[0].strip() or "INBOX"
            sub = mails[0]["subject"]
        else:
            title = "INBOX CLEAR"
            sub = "NO TRIAGED MAIL"
        return {
            "mode": "mail",
            "mood": "neutral",
            "icon": "mail",
            "title": clean_oled_text(title),
            "subtitle": clean_oled_text(sub),
            "priority": 75,
            "ttl_seconds": ttl,
        }

    if screen == "stocks":
        quotes = (db.get_setting("stock_quotes") or {}).get("quotes", [])
        if quotes:
            step = 6
            idx = int(ts // step) % len(quotes)
            q = quotes[idx]
            ttl = min(ttl, max(2, step - (ts % step)))
            p = float(q.get("price", 0))
            pct = float(q.get("pct", 0))
            p_str = f"{p:.0f}" if p >= 1000 else f"{p:.1f}"
            sym = str(q.get("short", "STK"))[:7]
            tag = str(q.get("entry_tag") or "")
            title = f"{sym} {p_str} {pct:+.1f}%"
            if tag.startswith("HIT"):
                sub = f"ENTRY {tag}"
            else:
                bp = q.get("base_price")
                if bp is not None:
                    bp_f = float(bp)
                    bd_f = float(q.get("base_diff", 0))
                    bpct = float(q.get("base_pct", 0))
                    b_str = f"{bp_f:.0f}" if bp_f >= 100 else f"{bp_f:.1f}"
                    d_str = f"{bd_f:+.0f}" if abs(bd_f) >= 10 else f"{bd_f:+.1f}"
                    bd_tag = str(q.get("base_date") or "")[-2:] or "29"
                    sub = f"D{bd_tag}:{b_str} {d_str} {bpct:+.1f}%"
                else:
                    pd_f = float(q.get("prev_diff", 0))
                    sub = f"PREV {pd_f:+.1f} ({idx + 1}/{len(quotes)})"
            mood = "surprised" if tag.startswith("HIT") else ("happy" if pct >= 0 else "neutral")
        else:
            title = "STOCK WATCHLIST"
            sub = "TAP CHECK IN WEB"
            mood = "neutral"
        return {
            "mode": "stocks",
            "mood": mood,
            "icon": "stock",
            "title": clean_oled_text(title),
            "subtitle": clean_oled_text(sub),
            "priority": 75,
            "ttl_seconds": ttl,
        }

    if screen == "radar":
        r = db.get_setting("latest_radar")
        planes = r.get("planes", []) if isinstance(r, dict) else []
        if planes:
            p = planes[0]
            trend = "^" if p.get("rate_fpm", 0) > 300 else ("v" if p.get("rate_fpm", 0) < -300 else "")
            title = f"{p.get('call', '?')} {p.get('alt_ft', 0)}FT{trend}"
            sub = f"{p.get('km', 0)}KM {p.get('type', '?')} ({len(planes)} NEAR)"
        else:
            title = "FLIGHT RADAR"
            sub = "NO PLANES NEARBY"
        return {
            "mode": "radar",
            "mood": "neutral",
            "icon": "plane",
            "title": clean_oled_text(title),
            "subtitle": clean_oled_text(sub),
            "priority": 75,
            "ttl_seconds": ttl,
        }

    if screen == "msg":
        ov = db.get_setting("screen_override") or {}
        return {
            "mode": "msg",
            "mood": "happy",
            "icon": "msg",
            "title": clean_oled_text(str(ov.get("title") or "NOVA NOTE")),
            "subtitle": clean_oled_text(str(ov.get("subtitle") or "")),
            "priority": 78,
            "ttl_seconds": ttl,
        }

    # screen == "weather"
    w = db.get_setting("latest_weather")
    if isinstance(w, dict):
        temp = w.get("temp_c")
        cond = str(w.get("condition") or "").upper()
        if temp is not None:
            title = f"{temp}C {cond}".strip()
        else:
            title = f"RAIN {w.get('rain_prob_2h', 0)}% CLD {w.get('cloud_cover', 0)}%"
        sub = f"RAIN {w.get('rain_prob_2h', 0)}% VIS {w.get('visibility_km', 0)}KM"
    else:
        title = "WEATHER"
        sub = "PRESS CHECK IN WEB"
    return {
        "mode": "weather",
        "mood": "neutral",
        "icon": "rain" if isinstance(w, dict) and w.get("rain_prob_2h", 0) >= 50 else ("moon" if dt.hour >= 19 or dt.hour < 6 else "rain"),
        "title": clean_oled_text(title),
        "subtitle": clean_oled_text(sub),
        "priority": 75,
        "ttl_seconds": ttl,
    }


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

    # 1.5. Manual screen override from web UI (Priority 75, temporary TTL)
    override_screen, rem_override = get_active_screen_override(db, ts)
    if override_screen != "auto":
        return _render_screen_override(db, settings, override_screen, rem_override, ts)

    # 2. Active Focus / Break session (Priority 55-60)
    focus = db.get_active_focus()
    if focus:
        return _render_focus_payload(db, focus, ts, priority=55 if focus["paused_at"] is not None else 60)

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

    # 6. Auto-rotate pages if enabled (when idle)
    rotate_sec = int(db.get_setting("rotate_sec", 0))
    if rotate_sec >= 15:
        idx = int(ts // rotate_sec) % len(ROTATE_SCREENS)
        rot_screen = ROTATE_SCREENS[idx]
        if rot_screen != "eyes":
            rem_rot = max(5, rotate_sec - (ts % rotate_sec))
            payload = _render_screen_override(db, settings, rot_screen, rem_rot, ts)
            payload["priority"] = 15
            return payload

    # 7. Default Idle Eyes (honour temporary mood override, else evening step accountability)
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
