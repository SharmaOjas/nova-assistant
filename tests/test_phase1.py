"""Phase 1 tests for Nova Cloud Brain (Turso/libSQL persistence, auth, state machine, hydration)."""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.db import Database
from backend.main import create_app
from backend.scheduler import hydrate_and_recover
from backend.state_machine import OLED_MAX_CHARS, compute_display_state


def make_settings(tmp_path) -> Settings:
    db_file = tmp_path / "test_nova.db"
    return Settings(
        turso_database_url=str(db_file),
        turso_auth_token="",
        nova_api_key="test-secret-key",
        timezone="Asia/Kolkata",
        night_start_hour=0,
        night_end_hour=7,
        calendar_plan_lead_minutes=15,
    )


def test_auth_required_on_protected_endpoints(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/display").status_code == 401
        assert client.get("/api/display", headers={"X-Nova-Key": "wrong"}).status_code == 401
        res = client.get("/api/display", headers={"X-Nova-Key": "test-secret-key"})
        assert res.status_code == 200
        data = res.json()
        assert set(data.keys()) == {"mode", "mood", "icon", "title", "subtitle", "priority", "ttl_seconds"}


def test_state_machine_priorities_and_oled_limits(tmp_path):
    settings = make_settings(tmp_path)
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()

    tz = ZoneInfo("Asia/Kolkata")
    day_ts = int(datetime(2026, 12, 31, 14, 0, 0, tzinfo=tz).timestamp())
    night_ts = int(datetime(2026, 12, 31, 2, 30, 0, tzinfo=tz).timestamp())

    # 1. Default idle eyes during daytime
    idle = compute_display_state(db, settings, now_ts=day_ts)
    assert idle["mode"] == "eyes"
    assert idle["mood"] == "happy"
    assert idle["priority"] == 10

    # 2. Late-night sleepy eyes
    night = compute_display_state(db, settings, now_ts=night_ts)
    assert night["mode"] == "eyes"
    assert night["mood"] == "sleepy"
    assert night["priority"] == 20

    # 3. Calendar Plan mode 10 minutes before event (with >21 char truncation check)
    db.upsert_calendar_event(
        event_id="ev1",
        title="Very Long Architecture Review Meeting",
        start_ts=day_ts + 600,
        end_ts=day_ts + 2400,
        now_ts=day_ts,
    )
    plan = compute_display_state(db, settings, now_ts=day_ts)
    assert plan["mode"] == "plan"
    assert plan["icon"] == "calendar"
    assert plan["title"] == "IN 10M"
    assert len(plan["subtitle"]) <= OLED_MAX_CHARS
    assert plan["priority"] == 40

    # 4. Active Focus overrides Plan
    db.start_focus(minutes=25, task="Deep Backend Refactoring Work", now_ts=day_ts)
    focus = compute_display_state(db, settings, now_ts=day_ts + 120)
    assert focus["mode"] == "focus"
    assert focus["mood"] == "angry"
    assert focus["title"] == "23:00 FOCUS"
    assert len(focus["subtitle"]) <= OLED_MAX_CHARS
    assert focus["priority"] == 60

    # 5. Urgent interrupt overrides Focus, then expires back to Focus
    db.enqueue_alert(
        dedupe_key="urgent:1",
        kind="manual",
        priority=90,
        mode="alert",
        mood="surprised",
        icon="bell",
        title="URGENT PING FROM TEAMMATE",
        subtitle="CHECK DEPLOY NOW",
        ttl_seconds=18,
        now_ts=day_ts + 120,
    )
    alert = compute_display_state(db, settings, now_ts=day_ts + 125)
    assert alert["mode"] == "alert"
    assert alert["priority"] == 90
    assert alert["ttl_seconds"] == 13
    assert len(alert["title"]) <= OLED_MAX_CHARS

    after_alert = compute_display_state(db, settings, now_ts=day_ts + 140)
    assert after_alert["mode"] == "focus"
    db.close()


def test_deduplication_and_cold_start_recovery(tmp_path):
    settings = make_settings(tmp_path)
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()

    now_ts = int(time.time())
    # Duplicate alert key should be ignored
    id1 = db.enqueue_alert("k1", "test", 90, "alert", "happy", "check", "ONCE", "SUB", 18, now_ts)
    id2 = db.enqueue_alert("k1", "test", 90, "alert", "happy", "check", "TWICE", "SUB", 18, now_ts)
    assert id1 == id2
    assert len(db.get_active_alerts(now_ts=now_ts)) == 1

    # Simulate a Focus session that expired 60s ago while Render was spun down
    db.start_focus(minutes=25, task="Thesis", now_ts=now_ts - 1560)
    db.close()

    # Fresh DB instance + startup recovery
    import asyncio
    db2 = Database(settings.turso_database_url, timezone=settings.timezone)
    asyncio.run(hydrate_and_recover(db2, settings))

    stats = db2.get_daily_stats(now_ts)
    assert stats["focus_minutes"] == 25
    assert stats["sessions_completed"] == 1
    assert stats["streak_days"] >= 1
    assert db2.get_active_focus() is None
    assert db2.get_job_last_run("calendar_sync") is not None
    db2.close()


def test_focus_api_lifecycle(tmp_path):
    app = create_app(make_settings(tmp_path))
    hdr = {"X-Nova-Key": "test-secret-key"}
    with TestClient(app) as client:
        r = client.post("/api/focus/start", json={"minutes": 15, "task": "Sprint"}, headers=hdr)
        assert r.status_code == 200
        assert r.json()["display"]["mode"] == "focus"

        r = client.post("/api/focus/pause", headers=hdr)
        assert r.status_code == 200
        assert r.json()["display"]["title"].startswith("PAUSED ")

        r = client.post("/api/focus/stop", headers=hdr)
        assert r.status_code == 200
        assert r.json()["stopped"] is True
