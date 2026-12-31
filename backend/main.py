"""Nova Cloud Brain FastAPI entrypoint."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from backend.auth import require_nova_key, verify_key_value
from backend.calendar_sync import sync_calendar_events
from backend.config import Settings, get_settings
from backend.db import Database
from backend.scheduler import create_scheduler, hydrate_and_recover
from backend.state_machine import clean_oled_text, compute_display_state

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


class MoodRequest(BaseModel):
    mood: str = Field(pattern="^(neutral|happy|tired|surprised|love|angry|sleepy)$")
    seconds: int = Field(default=30, ge=5, le=600)


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or get_settings()
    db = Database(
        url=settings.turso_database_url,
        auth_token=settings.turso_auth_token,
        timezone=settings.timezone,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await hydrate_and_recover(db, settings)
        scheduler = create_scheduler(db, settings)
        scheduler.start()
        app.state.db = db
        app.state.settings = settings
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            scheduler.shutdown(wait=False)
            db.close()

    app = FastAPI(title="Nova Cloud Brain", version="1.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.settings = settings

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    async def web_ui() -> HTMLResponse:
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @app.get("/api/display", dependencies=[Depends(require_nova_key)])
    async def get_display() -> dict[str, Any]:
        return compute_display_state(db, settings)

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
                payload = compute_display_state(db, settings)
                if payload != last_payload:
                    await websocket.send_json(payload)
                    last_payload = payload
                await asyncio.sleep(2.0)
        except WebSocketDisconnect:
            return

    @app.get("/api/state", dependencies=[Depends(require_nova_key)])
    async def get_state() -> dict[str, Any]:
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
        return {
            "local_time": local_time,
            "display": display,
            "focus": focus_payload,
            "stats": db.get_daily_stats(now_ts),
            "next_event": db.get_next_calendar_event(now_ts),
            "active_alerts": db.get_active_alerts(min_priority=0, now_ts=now_ts),
            "settings": {
                "night_enabled": bool(db.get_setting("night_enabled", True)),
                "night_start_hour": int(db.get_setting("night_start_hour", settings.night_start_hour)),
                "night_end_hour": int(db.get_setting("night_end_hour", settings.night_end_hour)),
                "calendar_plan_lead_minutes": int(
                    db.get_setting("calendar_plan_lead_minutes", settings.calendar_plan_lead_minutes)
                ),
            },
        }

    @app.post("/api/focus/start", dependencies=[Depends(require_nova_key)])
    async def start_focus(body: FocusStartRequest) -> dict[str, Any]:
        sess = db.start_focus(minutes=body.minutes, task=body.task, phase=body.phase, source="web")
        return {"focus": sess, "display": compute_display_state(db, settings)}

    @app.post("/api/focus/pause", dependencies=[Depends(require_nova_key)])
    async def pause_focus() -> dict[str, Any]:
        sess = db.pause_or_resume_focus()
        if not sess:
            raise HTTPException(status_code=404, detail="No active focus session")
        return {"focus": sess, "display": compute_display_state(db, settings)}

    @app.post("/api/focus/stop", dependencies=[Depends(require_nova_key)])
    async def stop_focus() -> dict[str, Any]:
        sess = db.stop_focus()
        return {"stopped": sess is not None, "display": compute_display_state(db, settings)}

    @app.post("/api/alerts", dependencies=[Depends(require_nova_key)])
    async def create_alert(body: AlertCreateRequest) -> dict[str, Any]:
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
    async def dismiss_alert(alert_id: int) -> dict[str, Any]:
        ok = db.dismiss_alert(alert_id)
        return {"dismissed": ok, "display": compute_display_state(db, settings)}

    @app.post("/api/calendar/sync", dependencies=[Depends(require_nova_key)])
    async def trigger_calendar_sync() -> dict[str, Any]:
        result = await sync_calendar_events(db, settings)
        return {"sync": result, "display": compute_display_state(db, settings)}

    @app.post("/api/events", dependencies=[Depends(require_nova_key)])
    async def upsert_event(body: EventUpsertRequest) -> dict[str, Any]:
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
        return {"ok": True, "display": compute_display_state(db, settings, now_ts)}

    @app.post("/api/mood", dependencies=[Depends(require_nova_key)])
    async def set_mood(body: MoodRequest) -> dict[str, Any]:
        now_ts = int(time.time())
        db.set_setting("mood_override", {"mood": body.mood, "expires_at": now_ts + body.seconds}, now_ts)
        return {"ok": True, "display": compute_display_state(db, settings, now_ts)}

    return app


app = create_app()
