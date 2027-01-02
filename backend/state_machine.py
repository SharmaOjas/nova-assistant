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
        mail_ai = db.get_setting("mail_ai_digest")
        mails = db.list_mail_items(limit=4)
        if ready > 0:
            title = f"{ready} DRAFTS READY"
            sub = str(mail_ai.get("oled_sub")) if isinstance(mail_ai, dict) and mail_ai.get("oled_sub") else "CHECK GMAIL DRAFTS"
        elif isinstance(mail_ai, dict) and mail_ai.get("oled_title"):
            title = str(mail_ai["oled_title"])
            sub = str(mail_ai.get("oled_sub") or "NO URGENT MAIL")
        elif mails:
            cnt = len(mails)
            title = f"{cnt} MAIL IN INBOX"
            sub = mails[0]["summary"] if mails[0].get("summary") else "NO URGENT ACTION"
        else:
            title = "INBOX CLEAR"
            sub = "NO UNREAD MAIL"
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
        sq = db.get_setting("stock_quotes") or {}
        quotes = sq.get("quotes", []) if isinstance(sq, dict) else []
        ai = sq.get("ai_digest") if isinstance(sq, dict) else None
        tags = (ai.get("tags") or {}) if isinstance(ai, dict) else {}
        if quotes:
            step = 6
            total_slides = len(quotes) + (1 if isinstance(ai, dict) and ai.get("oled_headline") else 0)
            idx = int(ts // step) % total_slides
            ttl = min(ttl, max(2, step - (ts % step)))
            if idx == 0 and isinstance(ai, dict) and ai.get("oled_headline"):
                title = str(ai.get("oled_headline") or "AI STOCK BRIEF")
                sub = str(ai.get("oled_sub") or "WATCHLIST SUMMARY")
                mood = "surprised" if "HIT" in title.upper() else "happy"
            else:
                q_idx = idx - (1 if isinstance(ai, dict) and ai.get("oled_headline") else 0)
                q = quotes[q_idx % len(quotes)]
                sym = str(q.get("short", "STK"))
                pct = float(q.get("pct", 0))
                tag = str(q.get("entry_tag") or "")
                ai_phrase = str(tags.get(sym) or "").upper()
                if tag.startswith("HIT"):
                    title = f"{sym} ENTRY HIT"
                    sub = f"CROSSED {tag.replace('HIT>=', 'RS ')}"
                    mood = "surprised"
                elif ai_phrase:
                    title = f"{sym} {('UP' if (q.get('base_pct') or 0) >= 0.4 else ('DIP' if (q.get('base_pct') or 0) <= -0.4 else 'FLAT'))}"
                    sub = ai_phrase
                    mood = "happy" if pct >= 0 else "neutral"
                else:
                    title = f"{sym} {('STABLE' if abs(pct) < 0.4 else ('UP' if pct > 0 else 'DIPPED'))}"
                    sub = "IN BUY ZONE" if tag.startswith("<=") else "SINCE 29 DEC"
                    mood = "happy" if pct >= 0 else "neutral"
        else:
            title = "STOCK WATCHLIST"
            sub = "TAP REFRESH IN WEB"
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
        rmap = r.get("map") if isinstance(r, dict) else None
        icon = "plane"
        if isinstance(rmap, dict) and rmap.get("home") and rmap.get("rwy09"):
            h = rmap["home"]
            r9, r27 = rmap["rwy09"], rmap["rwy27"]
            r14, r32 = rmap["rwy14"], rmap["rwy32"]
            pts_str = ";".join(
                f"{p['x']},{p['y']},{p['hdg']}" for p in (rmap.get("planes") or [])[:4]
            )
            icon = f"rmap:{h[0]},{h[1]},{r9[0]},{r9[1]},{r27[0]},{r27[1]},{r14[0]},{r14[1]},{r32[0]},{r32[1]}|{pts_str}"
        if planes:
            p = planes[0]
            ac_word = str(p.get("type_label") or p.get("type") or "PLANE").upper()
            vert = str(p.get("vert") or "FLYING").upper()
            vert_short = "DESC" if vert.startswith("DESC") else ("CLIMB" if vert.startswith("CLIMB") else "LEVEL")
            title = f"{p.get('call', 'FLIGHT')} {ac_word} {vert_short}"
            sub = str(p.get("oled_hint") or p.get("hint") or f"{vert} OVER MUMBAI").upper()
        else:
            title = "MUMBAI SKY CLEAR"
            sub = "HOME + VABB RUNWAYS"
        return {
            "mode": "radar",
            "mood": "neutral",
            "icon": icon,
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
