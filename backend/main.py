"""Nova Cloud Brain FastAPI entrypoint."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from backend.alerts_engine import (
    _normalize_nse_symbol,
    get_stock_entry_rules,
    run_stock_alerts,
    run_traffic_alerts,
    run_weather_alerts,
)
from backend.auth import require_nova_key, verify_key_value
from backend.calendar_sync import sync_calendar_events
from backend.capture_service import handle_capture
from backend.config import Settings, get_settings
from backend.db import Database
from backend.gmail_service import scan_sent_followups, sync_gmail_triage
from backend.llm import generate_bedside_brief, get_last_llm_error
from backend.radar_service import fetch_nearby_flights
from backend.scheduler import create_scheduler, hydrate_and_recover
from backend.state_machine import (
    SCREEN_ORDER,
    clean_oled_text,
    compute_display_state,
    display_signature,
    get_active_screen_override,
)

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class FocusStartRequest(BaseModel):
    minutes: int = Field(default=25, ge=1, le=180)
    task: str = Field(default="Focus", max_length=40)
    phase: str = Field(default="focus", pattern="^(focus|break)$")


class AlertCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=40)
    subtitle: str = Field(default="", max_length=40)
    kind: str = Field(default="manual", max_length=24)
    mode: str = Field(default="alert", max_length=16)
    mood: str = Field(default="surprised", max_length=16)
    icon: str = Field(default="bell", max_length=24)
    priority: int = Field(default=90, ge=1, le=100)
    ttl_seconds: int = Field(default=18, ge=5, le=300)
    dedupe_key: str | None = Field(default=None, max_length=80)


class EventUpsertRequest(BaseModel):
    event_id: str | None = Field(default=None, max_length=80)
    title: str = Field(min_length=1, max_length=80)
    start_ts: int
    end_ts: int
    location: str = Field(default="", max_length=80)


class SettingsUpdateRequest(BaseModel):
    night_enabled: bool | None = None
    night_start_hour: int | None = Field(default=None, ge=0, le=23)
    night_end_hour: int | None = Field(default=None, ge=0, le=23)
    calendar_plan_lead_minutes: int | None = Field(default=None, ge=1, le=60)
    evening_start_hour: int | None = Field(default=None, ge=12, le=23)
    daily_step_target: int | None = Field(default=None, ge=1000, le=50000)
    rotate_sec: int | None = Field(default=None, ge=0, le=600)
    stock_baseline_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class MoodRequest(BaseModel):
    mood: str = Field(pattern="^(neutral|happy|tired|surprised|love|angry|sleepy)$")
    seconds: int = Field(default=30, ge=5, le=600)


class ScreenOverrideRequest(BaseModel):
    screen: str = Field(pattern="^(auto|clock|plan|focus|mail|weather|stocks|radar)$")
    seconds: int = Field(default=300, ge=15, le=3600)


class MessageCardRequest(BaseModel):
    text: str = Field(min_length=1, max_length=60)
    seconds: int = Field(default=120, ge=10, le=3600)


class CaptureRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class StockRuleRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=24)
    rule: str = Field(default="above", pattern="^(above|below)$")
    entry: float = Field(gt=0)
    stop: float | None = Field(default=None, gt=0)
    t2: float | None = Field(default=None, gt=0)
    plan: str = Field(default="custom", pattern="^(jan|lt|custom)$")


class InternshipCreateRequest(BaseModel):
    company: str = Field(min_length=1, max_length=80)
    role: str = Field(min_length=1, max_length=120)
    status: str = Field(default="saved", pattern="^(saved|applied|interview|offer|rejected)$")
    deadline: str = Field(default="", max_length=20)
    follow_up_date: str = Field(default="", max_length=20)
    apply_url: str = Field(default="", max_length=300)
    notes: str = Field(default="", max_length=300)


class InternshipUpdateRequest(BaseModel):
    company: str | None = Field(default=None, max_length=80)
    role: str | None = Field(default=None, max_length=120)
    status: str | None = Field(default=None, pattern="^(saved|applied|interview|offer|rejected)$")
    deadline: str | None = Field(default=None, max_length=20)
    follow_up_date: str | None = Field(default=None, max_length=20)
    apply_url: str | None = Field(default=None, max_length=300)
    notes: str | None = Field(default=None, max_length=300)


class HealthSyncRequest(BaseModel):
    steps: int | None = Field(default=None, ge=0, le=200000)
    sleep_minutes: int | None = Field(default=None, ge=0, le=1440)
    sleep_hours: float | None = Field(default=None, ge=0.0, le=24.0)
    date_local: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or get_settings()
    db = Database(
        url=settings.turso_database_url,
        auth_token=settings.turso_auth_token,
        timezone=settings.timezone,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.event_loop = asyncio.get_running_loop()
        app.state.display_event = asyncio.Event()
        db.set_change_callback(notify_display)
        await hydrate_and_recover(db, settings)
        scheduler = create_scheduler(db, settings)
        scheduler.start()
        app.state.db = db
        app.state.settings = settings
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            db.set_change_callback(None)
            scheduler.shutdown(wait=False)
            db.close()

    app = FastAPI(title="Nova Cloud Brain", version="1.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.settings = settings
    app.state.display_seq = 0
    app.state.display_event = None
    app.state.event_loop = None

    def notify_display() -> None:
        app.state.display_seq += 1
        loop = app.state.event_loop
        ev = app.state.display_event
        if loop is not None and ev is not None and not loop.is_closed():
            loop.call_soon_threadsafe(ev.set)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    async def web_ui() -> HTMLResponse:
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @app.get("/api/display", dependencies=[Depends(require_nova_key)])
    async def get_display(
        response: Response,
        wait: int = Query(default=0, ge=0, le=20),
        since: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        payload = await asyncio.to_thread(compute_display_state, db, settings)
        sig = display_signature(payload)
        if wait > 0 and since and sig == since and app.state.display_event is not None:
            ttl = int(payload.get("ttl_seconds") or wait)
            max_wait = min(wait, max(1, ttl)) if payload.get("mode") != "eyes" else wait
            deadline = time.monotonic() + max_wait
            while sig == since:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                ev = app.state.display_event
                seq_before = app.state.display_seq
                ev.clear()
                if app.state.display_seq != seq_before:
                    payload = await asyncio.to_thread(compute_display_state, db, settings)
                    sig = display_signature(payload)
                    continue
                try:
                    await asyncio.wait_for(ev.wait(), timeout=rem)
                except asyncio.TimeoutError:
                    break
                payload = await asyncio.to_thread(compute_display_state, db, settings)
                sig = display_signature(payload)
        response.headers["X-Display-Hash"] = sig
        return payload

    @app.websocket("/ws/display")
    async def ws_display(
        websocket: WebSocket,
        key: str | None = Query(default=None),
    ) -> None:
        header_key = websocket.headers.get("x-nova-key")
        if not verify_key_value(header_key or key, settings.nova_api_key):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        last_payload: dict[str, Any] | None = None
        try:
            while True:
                payload = await asyncio.to_thread(compute_display_state, db, settings)
                if payload != last_payload:
                    await websocket.send_json(payload)
                    last_payload = payload
                ev = app.state.display_event
                if ev is not None:
                    ev.clear()
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(2.0)
        except WebSocketDisconnect:
            return

    @app.get("/api/state", dependencies=[Depends(require_nova_key)])
    def get_state() -> dict[str, Any]:
        now_ts = int(time.time())
        display = compute_display_state(db, settings, now_ts)
        focus_row = db.get_active_focus()
        focus_payload = None
        if focus_row:
            paused = focus_row["paused_at"] is not None
            rem = (
                int(focus_row["remaining_sec"] or 0)
                if paused
                else max(0, int(focus_row["ends_at"]) - now_ts)
            )
            focus_payload = {
                "id": focus_row["id"],
                "task": focus_row["task"],
                "phase": focus_row["phase"],
                "paused": paused,
                "duration_sec": int(focus_row["duration_sec"]),
                "remaining_sec": rem,
            }

        tz = ZoneInfo(settings.timezone)
        local_time = datetime.fromtimestamp(now_ts, tz=tz).strftime("%H:%M")
        active_screen, screen_ttl = get_active_screen_override(db, now_ts)
        has_oauth = bool(settings.google_client_id and settings.google_client_secret and settings.google_refresh_token)
        return {
            "timezone": settings.timezone,
            "local_time": local_time,
            "display": display,
            "screen_override": active_screen,
            "screen_override_ttl": screen_ttl,
            "focus": focus_payload,
            "stats": db.get_daily_stats(now_ts),
            "next_event": db.get_next_calendar_event(now_ts),
            "active_alerts": db.get_active_alerts(min_priority=0, now_ts=now_ts),
            "mail_items": db.list_mail_items(limit=12),
            "mail_ai": db.get_setting("mail_ai_digest"),
            "job_alerts": (db.get_setting("job_alerts") or {}).get("items", []),
            "internships": db.list_internships(limit=50),
            "ready_drafts_count": db.count_ready_drafts(),
            "follow_ups": db.list_follow_ups(status="open", limit=15),
            "captured_items": db.list_captured_items(limit=20),
            "signals": db.list_signals(limit=12),
            "stock_quotes": (db.get_setting("stock_quotes") or {}).get("quotes", []),
            "stock_ai": (db.get_setting("stock_quotes") or {}).get("ai_digest"),
            "entry_triggers": (db.get_setting("stock_quotes") or {}).get("entries", []),
            "stock_rules": get_stock_entry_rules(db),
            "bedside_brief": db.get_setting("bedside_brief"),
            "weather": db.get_setting("latest_weather"),
            "radar": db.get_setting("latest_radar"),
            "capabilities": {
                "llm": bool(settings.effective_llm_key),
                "llm_provider": settings.effective_llm_provider if settings.effective_llm_key else "",
                "llm_error": get_last_llm_error(),
                "gmail_oauth": has_oauth,
                "apps_script": bool(settings.google_calendar_script_url),
                "stocks": bool(settings.stock_watchlist.strip()),
            },
            "settings": {
                "night_enabled": bool(db.get_setting("night_enabled", True)),
                "night_start_hour": int(db.get_setting("night_start_hour", settings.night_start_hour)),
                "night_end_hour": int(db.get_setting("night_end_hour", settings.night_end_hour)),
                "calendar_plan_lead_minutes": int(
                    db.get_setting("calendar_plan_lead_minutes", settings.calendar_plan_lead_minutes)
                ),
                "evening_start_hour": int(db.get_setting("evening_start_hour", settings.evening_start_hour)),
                "daily_step_target": int(db.get_setting("daily_step_target", settings.daily_step_target)),
                "rotate_sec": int(db.get_setting("rotate_sec", 0)),
                "stock_baseline_date": str(
                    db.get_setting("stock_baseline_date", settings.stock_baseline_date) or "2026-12-29"
                ),
            },
        }

    @app.post("/api/focus/start", dependencies=[Depends(require_nova_key)])
    def start_focus(body: FocusStartRequest) -> dict[str, Any]:
        sess = db.start_focus(minutes=body.minutes, task=body.task, phase=body.phase, source="web")
        return {"focus": sess, "display": compute_display_state(db, settings)}

    @app.post("/api/focus/pause", dependencies=[Depends(require_nova_key)])
    def pause_focus() -> dict[str, Any]:
        sess = db.pause_or_resume_focus()
        if not sess:
            raise HTTPException(status_code=404, detail="No active focus session")
        return {"focus": sess, "display": compute_display_state(db, settings)}

    @app.post("/api/focus/stop", dependencies=[Depends(require_nova_key)])
    def stop_focus() -> dict[str, Any]:
        sess = db.stop_focus()
        return {"stopped": sess is not None, "display": compute_display_state(db, settings)}

    @app.post("/api/alerts", dependencies=[Depends(require_nova_key)])
    def create_alert(body: AlertCreateRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        dedupe = body.dedupe_key or f"manual:{now_ts}:{clean_oled_text(body.title, 12)}"
        alert_id = db.enqueue_alert(
            dedupe_key=dedupe,
            kind=body.kind,
            priority=body.priority,
            mode=body.mode,
            mood=body.mood,
            icon=body.icon,
            title=clean_oled_text(body.title),
            subtitle=clean_oled_text(body.subtitle),
            ttl_seconds=body.ttl_seconds,
            now_ts=now_ts,
        )
        return {"id": alert_id, "display": compute_display_state(db, settings)}

    @app.post("/api/alerts/{alert_id}/dismiss", dependencies=[Depends(require_nova_key)])
    def dismiss_alert(alert_id: int) -> dict[str, Any]:
        ok = db.dismiss_alert(alert_id)
        return {"dismissed": ok, "display": compute_display_state(db, settings)}

    @app.post("/api/calendar/sync", dependencies=[Depends(require_nova_key)])
    async def trigger_calendar_sync() -> dict[str, Any]:
        result = await sync_calendar_events(db, settings)
        return {"sync": result, "display": compute_display_state(db, settings)}

    @app.post("/api/events", dependencies=[Depends(require_nova_key)])
    def upsert_event(body: EventUpsertRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        eid = body.event_id or f"manual:{body.start_ts}:{clean_oled_text(body.title, 12)}"
        db.upsert_calendar_event(
            event_id=eid,
            title=body.title,
            start_ts=body.start_ts,
            end_ts=body.end_ts,
            location=body.location,
            now_ts=now_ts,
        )
        return {"event_id": eid, "display": compute_display_state(db, settings)}

    @app.post("/api/settings", dependencies=[Depends(require_nova_key)])
    async def update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        if body.night_enabled is not None:
            db.set_setting("night_enabled", body.night_enabled, now_ts)
        if body.night_start_hour is not None:
            db.set_setting("night_start_hour", body.night_start_hour, now_ts)
        if body.night_end_hour is not None:
            db.set_setting("night_end_hour", body.night_end_hour, now_ts)
        if body.calendar_plan_lead_minutes is not None:
            db.set_setting("calendar_plan_lead_minutes", body.calendar_plan_lead_minutes, now_ts)
        if body.evening_start_hour is not None:
            db.set_setting("evening_start_hour", body.evening_start_hour, now_ts)
        if body.daily_step_target is not None:
            db.set_setting("daily_step_target", body.daily_step_target, now_ts)
        if body.rotate_sec is not None:
            db.set_setting("rotate_sec", body.rotate_sec, now_ts)
        if body.stock_baseline_date is not None:
            db.set_setting("stock_baseline_date", body.stock_baseline_date, now_ts)
            await run_stock_alerts(db, settings, now_ts=now_ts)
        return {"ok": True, "display": compute_display_state(db, settings, now_ts)}

    @app.post("/api/mood", dependencies=[Depends(require_nova_key)])
    def set_mood(body: MoodRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        db.set_setting("mood_override", {"mood": body.mood, "expires_at": now_ts + body.seconds}, now_ts)
        return {"ok": True, "display": compute_display_state(db, settings, now_ts)}

    async def _activate_screen(screen: str, seconds: int) -> dict[str, Any]:
        now_ts = int(time.time())
        if screen == "weather":
            w = db.get_setting("latest_weather")
            if not isinstance(w, dict) or (now_ts - int(w.get("updated_at", 0))) > 600:
                await run_weather_alerts(db, settings, now_ts=now_ts)
        elif screen == "stocks":
            sq = db.get_setting("stock_quotes")
            if not isinstance(sq, dict) or not sq.get("quotes") or (now_ts - int(sq.get("updated_at", 0))) > 300:
                await run_stock_alerts(db, settings, now_ts=now_ts)
        elif screen == "radar":
            await fetch_nearby_flights(db, settings)
        elif screen == "mail" and (not db.list_mail_items(limit=1) or not db.get_setting("mail_ai_digest")):
            await sync_gmail_triage(db, settings)

        if screen == "auto":
            db.set_setting("screen_override", None, now_ts)
        else:
            db.set_setting("screen_override", {"screen": screen, "expires_at": now_ts + seconds}, now_ts)
        return {"screen": screen, "display": compute_display_state(db, settings, now_ts)}

    @app.post("/api/screen", dependencies=[Depends(require_nova_key)])
    async def set_screen_override(body: ScreenOverrideRequest) -> dict[str, Any]:
        return await _activate_screen(body.screen, body.seconds)

    @app.post("/api/screen/next", dependencies=[Depends(require_nova_key)])
    async def next_screen_override(seconds: int = Query(default=300, ge=15, le=3600)) -> dict[str, Any]:
        curr, _ = get_active_screen_override(db)
        idx = SCREEN_ORDER.index(curr) if curr in SCREEN_ORDER else 0
        nxt = SCREEN_ORDER[(idx + 1) % len(SCREEN_ORDER)]
        return await _activate_screen(nxt, seconds)

    @app.post("/api/message", dependencies=[Depends(require_nova_key)])
    def show_message_card(body: MessageCardRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        # Clear any recent manual alert flash so the clean message shows immediately
        db.dismiss_manual_alerts(now_ts)
        clean = body.text.strip()
        line1 = clean_oled_text(clean[:21])
        line2 = clean_oled_text(clean[21:42]) if len(clean) > 21 else ""
        db.set_setting(
            "screen_override",
            {"screen": "msg", "title": line1, "subtitle": line2, "expires_at": now_ts + body.seconds},
            now_ts,
        )
        return {"ok": True, "display": compute_display_state(db, settings, now_ts)}

    @app.post("/api/radar/refresh", dependencies=[Depends(require_nova_key)])
    async def refresh_radar() -> dict[str, Any]:
        radar = await fetch_nearby_flights(db, settings, force=True)
        return {"radar": radar, "display": compute_display_state(db, settings)}

    @app.post("/api/brief", dependencies=[Depends(require_nova_key)])
    async def refresh_bedside_brief() -> dict[str, Any]:
        now_ts = int(time.time())
        brief = await generate_bedside_brief(
            weather=db.get_setting("latest_weather"),
            next_event=db.get_next_calendar_event(now_ts),
            mail_items=db.list_mail_items(limit=8),
            tasks=db.list_captured_items(limit=10),
            ai_stocks=(db.get_setting("stock_quotes") or {}).get("ai_digest"),
            settings=settings,
            mail_ai=db.get_setting("mail_ai_digest"),
            internships=db.list_internships(limit=15),
        )
        brief["updated_at"] = now_ts
        db.set_setting("bedside_brief", brief, now_ts)
        db.set_setting(
            "screen_override",
            {"screen": "msg", "title": brief["oled_title"], "subtitle": brief["oled_subtitle"], "expires_at": now_ts + 90},
            now_ts,
        )
        return {"brief": brief, "display": compute_display_state(db, settings, now_ts)}

    @app.get("/api/internships", dependencies=[Depends(require_nova_key)])
    def list_internships_api() -> dict[str, Any]:
        return {"items": db.list_internships()}

    @app.post("/api/internships", dependencies=[Depends(require_nova_key)])
    def create_internship_api(body: InternshipCreateRequest) -> dict[str, Any]:
        item = db.add_internship(
            company=body.company,
            role=body.role,
            status=body.status,
            deadline=body.deadline,
            follow_up_date=body.follow_up_date,
            apply_url=body.apply_url,
            notes=body.notes,
        )
        return {"item": item}

    @app.patch("/api/internships/{item_id}", dependencies=[Depends(require_nova_key)])
    def update_internship_api(item_id: int, body: InternshipUpdateRequest) -> dict[str, Any]:
        item = db.update_internship(item_id, body.model_dump(exclude_none=True))
        if not item:
            raise HTTPException(status_code=404, detail="Internship not found")
        return {"item": item}

    @app.delete("/api/internships/{item_id}", dependencies=[Depends(require_nova_key)])
    def delete_internship_api(item_id: int) -> dict[str, Any]:
        return {"deleted": db.delete_internship(item_id)}

    @app.post("/api/stocks/rules", dependencies=[Depends(require_nova_key)])
    async def add_stock_rule(body: StockRuleRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        sym = _normalize_nse_symbol(body.symbol)
        rules = get_stock_entry_rules(db)
        rule_id = f"{body.plan}:{sym}:{body.rule}:{int(round(body.entry))}"
        rules = [r for r in rules if r.get("id") != rule_id]
        rules.insert(0, {
            "id": rule_id,
            "symbol": sym,
            "plan": body.plan,
            "rule": body.rule,
            "entry": round(body.entry, 2),
            **({"stop": round(body.stop, 2)} if body.stop else {}),
            **({"t2": round(body.t2, 2)} if body.t2 else {}),
        })
        db.set_setting("stock_entry_rules", rules, now_ts)
        res = await run_stock_alerts(db, settings, now_ts=now_ts)
        return {"ok": True, "rules": rules, "entries": res.get("entries", []), "display": compute_display_state(db, settings)}

    @app.delete("/api/stocks/rules/{rule_id:path}", dependencies=[Depends(require_nova_key)])
    async def delete_stock_rule(rule_id: str) -> dict[str, Any]:
        now_ts = int(time.time())
        rules = [r for r in get_stock_entry_rules(db) if str(r.get("id")) != rule_id]
        db.set_setting("stock_entry_rules", rules, now_ts)
        sq = db.get_setting("stock_quotes") or {}
        if isinstance(sq, dict) and "entries" in sq:
            sq["entries"] = [e for e in sq["entries"] if str(e.get("id")) != rule_id]
            db.set_setting("stock_quotes", sq, now_ts)
        return {"ok": True, "rules": rules}

    @app.post("/api/capture", dependencies=[Depends(require_nova_key)])
    async def capture_note(body: CaptureRequest) -> dict[str, Any]:
        result = await handle_capture(body.text, db, settings)
        return {**result, "display": compute_display_state(db, settings)}

    @app.post("/api/capture/{item_id}/toggle", dependencies=[Depends(require_nova_key)])
    def toggle_capture(item_id: int) -> dict[str, Any]:
        item = db.toggle_captured_item(item_id)
        if not item:
            raise HTTPException(status_code=404, detail="Captured item not found")
        return {"item": item}

    @app.post("/api/gmail/sync", dependencies=[Depends(require_nova_key)])
    async def trigger_gmail_sync() -> dict[str, Any]:
        result = await sync_gmail_triage(db, settings)
        return {"sync": result, "display": compute_display_state(db, settings)}

    @app.post("/api/followups/scan", dependencies=[Depends(require_nova_key)])
    async def trigger_followup_scan() -> dict[str, Any]:
        result = await scan_sent_followups(db, settings)
        return {"scan": result}

    @app.post("/api/followups/{thread_id}/dismiss", dependencies=[Depends(require_nova_key)])
    def dismiss_followup(thread_id: str) -> dict[str, Any]:
        return {"dismissed": db.resolve_follow_up(thread_id, status="dismissed")}

    @app.post("/api/drafts/{message_id}/dismiss", dependencies=[Depends(require_nova_key)])
    def dismiss_draft(message_id: str) -> dict[str, Any]:
        return {"dismissed": db.dismiss_draft(message_id)}

    @app.post("/api/mail/{message_id:path}/ack", dependencies=[Depends(require_nova_key)])
    def ack_security_mail(message_id: str) -> dict[str, Any]:
        now_ts = int(time.time())
        row = db.acknowledge_mail_security(message_id, now_ts=now_ts)
        if not row:
            raise HTTPException(status_code=404, detail="Mail item not found")
        acks = list(db.get_setting("security_acks") or [])
        sig = f"{row['account_label']}:{row['sender'].lower()}:{row['subject'][:40].lower()}"
        if sig not in acks:
            acks.append(sig)
            db.set_setting("security_acks", acks[-40:], now_ts)
        return {"item": row, "display": compute_display_state(db, settings, now_ts)}

    @app.post("/api/health", dependencies=[Depends(require_nova_key)])
    def sync_health(body: HealthSyncRequest) -> dict[str, Any]:
        sleep_min = body.sleep_minutes
        if sleep_min is None and body.sleep_hours is not None:
            sleep_min = int(round(body.sleep_hours * 60))
        stats = db.upsert_health_metrics(
            steps=body.steps,
            sleep_minutes=sleep_min,
            date_local=body.date_local,
        )
        return {"stats": stats, "display": compute_display_state(db, settings)}

    @app.post("/api/signals/run", dependencies=[Depends(require_nova_key)])
    async def run_signals() -> dict[str, Any]:
        stock_res = await run_stock_alerts(db, settings)
        traffic_res = await run_traffic_alerts(db, settings)
        weather_res = await run_weather_alerts(db, settings)
        return {
            "stock": stock_res,
            "traffic": traffic_res,
            "weather": weather_res,
            "display": compute_display_state(db, settings),
        }

    @app.post("/api/signals/clear", dependencies=[Depends(require_nova_key)])
    def clear_signals() -> dict[str, Any]:
        db.clear_signals()
        return {"ok": True}

    return app


app = create_app()
