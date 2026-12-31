"""Phase 2 tests: Gmail triage/auto-drafts, >48h follow-up radar, and tool-calling capture."""

from __future__ import annotations

import asyncio
import base64
import time
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.config import Settings
from backend.db import Database
from backend.gmail_service import scan_sent_followups, sync_gmail_triage
from backend.main import create_app
from backend.scheduler import hydrate_and_recover


def make_settings(tmp_path, **overrides) -> Settings:
    defaults = dict(
        turso_database_url=str(tmp_path / "phase2.db"),
        turso_auth_token="",
        nova_api_key="test-secret-key",
        timezone="Asia/Kolkata",
        google_client_id="cid",
        google_client_secret="csec",
        google_refresh_token="rtok",
        llm_api_key="",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def test_capture_endpoint_auth_tools_and_checkmark_flash(tmp_path):
    app = create_app(make_settings(tmp_path))
    hdr = {"X-Nova-Key": "test-secret-key"}
    with TestClient(app) as client:
        assert client.post("/api/capture", json={"text": "buy milk"}).status_code == 401

        # 1. Focus capture (heuristic/tool)
        r = client.post("/api/capture", json={"text": "focus 20m Write specs"}, headers=hdr)
        assert r.status_code == 200
        body = r.json()
        assert body["tool"] == "start_focus_timer"
        assert body["display"]["mode"] == "alert"
        assert body["display"]["icon"] == "check"
        assert body["display"]["title"] == "FOCUS SAVED"
        assert len(body["display"]["subtitle"]) <= 21

        # 2. Task capture via mocked LLM tool call + toggle
        with patch(
            "backend.capture_service.parse_capture_with_tools",
            new=AsyncMock(return_value={
                "tool": "create_task",
                "args": {"title": "Submit internship application", "tags": ["career", "urgent"]},
            }),
        ):
            r2 = client.post("/api/capture", json={"text": "submit internship app #career"}, headers=hdr)
            assert r2.status_code == 200
            item_id = r2.json()["item"]["id"]
            assert r2.json()["item"]["tags"] == ["career", "urgent"]

        r3 = client.post(f"/api/capture/{item_id}/toggle", headers=hdr)
        assert r3.status_code == 200
        assert r3.json()["item"]["status"] == "done"

        # 3. Calendar event capture via mocked LLM tool call
        with patch(
            "backend.capture_service.parse_capture_with_tools",
            new=AsyncMock(return_value={
                "tool": "create_calendar_event",
                "args": {
                    "title": "Design Sync",
                    "start_iso": "2026-12-31T18:00:00+05:30",
                    "duration_minutes": 45,
                },
            }),
        ), patch("backend.gmail_service._refresh_access_token", new=AsyncMock(return_value="tok")):
            class FakeCalResp:
                status_code = 200
                def json(self):
                    return {"id": "gcal_123"}
            with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=FakeCalResp())):
                r4 = client.post("/api/capture", json={"text": "Design sync at 6pm"}, headers=hdr)
                assert r4.status_code == 200
                assert r4.json()["tool"] == "create_calendar_event"

        state = client.get("/api/state", headers=hdr).json()
        assert len(state["captured_items"]) == 3


def test_gmail_triage_auto_draft_and_dedupe(tmp_path):
    settings = make_settings(tmp_path, llm_api_key="gsk_fake_key")
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()
    now_ts = int(time.time())

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    async def fake_get(self, url, **kwargs):
        if url.endswith("/messages"):
            return FakeResp(200, {"messages": [{"id": "msg_1", "threadId": "thr_1"}]})
        if url.endswith("/messages/msg_1"):
            return FakeResp(200, {
                "id": "msg_1",
                "threadId": "thr_1",
                "internalDate": str(now_ts * 1000),
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [
                        {"name": "From", "value": "Priya <priya@example.com>"},
                        {"name": "Subject", "value": "Interview at 4pm today"},
                        {"name": "Message-ID", "value": "<m1@example.com>"},
                    ],
                    "body": {"data": _b64("Can you confirm 4pm today for your interview?")},
                },
            })
        raise AssertionError(f"Unexpected GET {url}")

    async def fake_post(self, url, **kwargs):
        if url.endswith("/drafts"):
            return FakeResp(200, {"id": "draft_99"})
        raise AssertionError(f"Unexpected POST {url}")

    with (
        patch("backend.gmail_service._refresh_access_token", new=AsyncMock(return_value="tok")),
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("httpx.AsyncClient.post", new=fake_post),
        patch(
            "backend.gmail_service.score_incoming_email",
            new=AsyncMock(return_value={
                "urgency_score": 9,
                "is_high_priority": True,
                "short_title": "URGENT: PRIYA",
                "short_subtitle": "INTERVIEW AT 4PM",
                "summary": "Priya asked to confirm your 4pm interview today.",
                "needs_reply": True,
                "draft_reply": "Hi Priya,\n\nYes, 4pm today works great for me. Looking forward to it!\n\nBest,\nOjas",
            }),
        ),
    ):
        res1 = asyncio.run(sync_gmail_triage(db, settings))
        assert res1 == {"status": "ok", "processed": 1, "drafts_created": 1}

        # Second run must deduplicate and skip msg_1
        res2 = asyncio.run(sync_gmail_triage(db, settings))
        assert res2 == {"status": "ok", "processed": 0, "drafts_created": 0}

    assert db.count_ready_drafts() == 1
    alerts = db.get_active_alerts(now_ts=now_ts)
    titles = {a["title"] for a in alerts}
    assert "URGENT: PRIYA" in titles
    assert "1 DRAFTS READY" in titles
    db.close()


def test_followup_radar_over_48h_and_startup_catchup(tmp_path):
    settings = make_settings(tmp_path, llm_api_key="gsk_fake_key")
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()
    old_ts = int(time.time()) - 52 * 3600  # 52 hours ago

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    async def fake_get(self, url, **kwargs):
        if url.endswith("/messages"):
            return FakeResp({"messages": [{"id": "s_1", "threadId": "thr_old"}]})
        if url.endswith("/threads/thr_old"):
            return FakeResp({
                "id": "thr_old",
                "messages": [{
                    "id": "s_1",
                    "labelIds": ["SENT"],
                    "internalDate": str(old_ts * 1000),
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "To", "value": "recruiter@acme.com"},
                            {"name": "Subject", "value": "Portfolio & Next Steps"},
                        ],
                        "body": {"data": _b64("I've attached my portfolio—could you share interview slots?")},
                    },
                }],
            })
        raise AssertionError(f"Unexpected GET {url}")

    with (
        patch("backend.gmail_service._refresh_access_token", new=AsyncMock(return_value="tok")),
        patch("httpx.AsyncClient.get", new=fake_get),
        patch(
            "backend.gmail_service.analyze_sent_followup",
            new=AsyncMock(return_value={
                "awaiting_reply": True,
                "reason": "Asked for interview slots 52h ago",
                "suggested_nudge": "Hi, just bumping this in case it got buried—happy to share my availability anytime.",
            }),
        ),
        patch("backend.scheduler.sync_calendar_events", new=AsyncMock(return_value={"status": "skipped"})),
        patch("backend.scheduler.sync_gmail_triage", new=AsyncMock(return_value={"status": "skipped"})),
    ):
        # Verify startup recovery triggers missed daily followup_scan automatically
        asyncio.run(hydrate_and_recover(db, settings))
        followups = db.list_follow_ups(status="open")
        assert len(followups) == 1
        assert followups[0]["thread_id"] == "thr_old"
        assert "interview slots" in followups[0]["reason"]
        assert db.get_job_last_run("followup_scan") is not None

        # Dismiss follow-up
        assert db.resolve_follow_up("thr_old", status="dismissed") is True
        assert db.list_follow_ups(status="open") == []
    db.close()
