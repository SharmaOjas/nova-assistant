"""Phase 3 tests: /api/health, evening step mood, stock/traffic/weather alerts & deduplication."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from backend.alerts_engine import run_stock_alerts, run_traffic_alerts, run_weather_alerts
from backend.config import Settings
from backend.db import Database
from backend.main import create_app
from backend.state_machine import OLED_MAX_CHARS, compute_display_state


def make_settings(tmp_path, **overrides) -> Settings:
    defaults = dict(
        turso_database_url=str(tmp_path / "phase3.db"),
        turso_auth_token="",
        nova_api_key="test-secret-key",
        timezone="Asia/Kolkata",
        night_start_hour=0,
        night_end_hour=7,
        evening_start_hour=18,
        daily_step_target=8000,
        stock_watchlist="NVDA,TCS.NS",
        market_tz="Asia/Kolkata",
        market_open_hhmm="09:15",
        market_close_hhmm="15:30",
        stock_move_pct_threshold=2.0,
        default_travel_minutes=25,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_health_webhook_and_evening_mood(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    hdr = {"X-Nova-Key": "test-secret-key"}
    tz = ZoneInfo("Asia/Kolkata")
    morning_ts = int(datetime(2026, 12, 31, 10, 0, 0, tzinfo=tz).timestamp())
    evening_ts = int(datetime(2026, 12, 31, 20, 0, 0, tzinfo=tz).timestamp())

    with TestClient(app) as client:
        assert client.post("/api/health", json={"steps": 2500}).status_code == 401

        r = client.post("/api/health", json={"steps": 2500, "sleep_hours": 7.5, "date_local": "2026-12-31"}, headers=hdr)
        assert r.status_code == 200
        assert r.json()["stats"]["steps"] == 2500
        assert r.json()["stats"]["sleep_minutes"] == 450

        db: Database = app.state.db
        # Morning remains happy even with 2500 steps so far
        assert compute_display_state(db, settings, now_ts=morning_ts)["mood"] == "happy"
        # Evening shifts subtly to tired when behind 8000-step target
        ev_state = compute_display_state(db, settings, now_ts=evening_ts)
        assert ev_state["mode"] == "eyes"
        assert ev_state["mood"] == "tired"

        # Hitting step target restores happy mood
        r2 = client.post("/api/health", json={"steps": 9200, "date_local": "2026-12-31"}, headers=hdr)
        assert r2.status_code == 200
        assert compute_display_state(db, settings, now_ts=evening_ts)["mood"] == "happy"


def test_stock_signals_and_deduplication(tmp_path):
    settings = make_settings(tmp_path)
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()
    tz = ZoneInfo("Asia/Kolkata")
    # Thursday 2026-12-31 11:00 IST (market open)
    market_ts = int(datetime(2026, 12, 31, 11, 0, 0, tzinfo=tz).timestamp())
    closed_ts = int(datetime(2026, 12, 31, 20, 0, 0, tzinfo=tz).timestamp())

    # Skips when market is closed
    closed_res = asyncio.run(run_stock_alerts(db, settings, now_ts=closed_ts))
    assert closed_res["status"] == "market_closed"

    # Rising closes -> strong RSI + +4% jump + SMA20 cross
    closes = [100.0 + i * 0.4 for i in range(21)] + [109.0]

    class FakeResp:
        status_code = 200
        def __init__(self, sym):
            self._sym = sym
        def json(self):
            return {
                "chart": {
                    "result": [{
                        "meta": {"regularMarketPrice": 115.0, "chartPreviousClose": 110.0},
                        "indicators": {"quote": [{"close": closes}]},
                    }]
                }
            }

    async def fake_get(self, url, **kwargs):
        sym = url.rsplit("/", 1)[-1]
        return FakeResp(sym)

    with patch("httpx.AsyncClient.get", new=fake_get):
        res1 = asyncio.run(run_stock_alerts(db, settings, now_ts=market_ts))
        assert res1["status"] == "ok"
        assert res1["alerts"] >= 2

        # Second run on same trading day must deduplicate completely
        res2 = asyncio.run(run_stock_alerts(db, settings, now_ts=market_ts + 300))
        assert res2["alerts"] == 0

    alerts = db.get_active_alerts(now_ts=market_ts)
    assert all(len(a["title"]) <= OLED_MAX_CHARS and len(a["subtitle"]) <= OLED_MAX_CHARS for a in alerts)
    assert len(db.list_signals()) >= 2
    db.close()


def test_traffic_leave_now_and_weather_alerts_dedupe(tmp_path):
    settings = make_settings(tmp_path)
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()
    tz = ZoneInfo("Asia/Kolkata")
    now_ts = int(datetime(2026, 12, 31, 20, 15, 0, tzinfo=tz).timestamp())

    # Event starting in 25 min with 25 min travel + 5 min buffer -> leave now!
    db.upsert_calendar_event(
        event_id="ev_dinner",
        title="Dinner Meeting",
        start_ts=now_ts + 25 * 60,
        end_ts=now_ts + 85 * 60,
        location="BKC Mumbai",
        now_ts=now_ts,
    )

    tr1 = asyncio.run(run_traffic_alerts(db, settings, now_ts=now_ts))
    assert tr1["alerts"] == 1
    tr2 = asyncio.run(run_traffic_alerts(db, settings, now_ts=now_ts + 60))
    assert tr2["alerts"] == 0

    # Mock Open-Meteo with rain at hour 20 AND clear night sky check
    class FakeWeatherResp:
        def raise_for_status(self):
            pass
        def json(self):
            probs = [0] * 24
            prec = [0.0] * 24
            clouds = [50] * 24
            vis = [10000] * 24
            probs[20] = 85
            prec[20] = 2.4
            clouds[20] = 10
            vis[20] = 22000
            return {
                "hourly": {
                    "precipitation_probability": probs,
                    "precipitation": prec,
                    "cloud_cover": clouds,
                    "visibility": vis,
                }
            }

    with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=FakeWeatherResp())):
        w1 = asyncio.run(run_weather_alerts(db, settings, now_ts=now_ts))
        assert w1["alerts"] == 2
        w2 = asyncio.run(run_weather_alerts(db, settings, now_ts=now_ts + 900))
        assert w2["alerts"] == 0

    alerts = db.get_active_alerts(now_ts=now_ts)
    titles = {a["title"] for a in alerts}
    assert "LEAVE NOW" in titles
    assert "RAIN ALERT" in titles
    assert "CLEAR NIGHT SKY" in titles
    assert all(len(a["title"]) <= OLED_MAX_CHARS and len(a["subtitle"]) <= OLED_MAX_CHARS for a in alerts)
    db.close()


def test_manual_screen_override_modes_and_auto_clear(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    hdr = {"X-Nova-Key": "test-secret-key"}

    with TestClient(app) as client:
        assert client.post("/api/screen", json={"screen": "clock"}).status_code == 401

        for scr in ("clock", "plan", "focus", "mail", "weather"):
            r = client.post("/api/screen", json={"screen": scr, "seconds": 300}, headers=hdr)
            assert r.status_code == 200
            d = r.json()["display"]
            assert d["priority"] == 75
            assert len(d["title"]) <= OLED_MAX_CHARS
            assert len(d["subtitle"]) <= OLED_MAX_CHARS
            assert client.get("/api/state", headers=hdr).json()["screen_override"] == scr

        # Urgent interrupt (priority 90) still takes precedence over manual override (priority 75)
        client.post("/api/alerts", json={"title": "DOORBELL", "subtitle": "CHECK FRONT"}, headers=hdr)
        assert client.get("/api/display", headers=hdr).json()["title"] == "DOORBELL"

        # Eyes (Auto) clears the override cleanly
        r_auto = client.post("/api/screen", json={"screen": "auto"}, headers=hdr)
        assert r_auto.status_code == 200
        assert client.get("/api/state", headers=hdr).json()["screen_override"] == "auto"

        # Long-poll signature header returns cleanly and wakes immediately when changed
        r_disp = client.get("/api/display", headers=hdr)
        sig = r_disp.headers.get("X-Display-Hash")
        assert sig and len(sig) == 12
        r_changed = client.get("/api/display?wait=5&since=stale_hash", headers=hdr)
        assert r_changed.status_code == 200
        assert r_changed.headers.get("X-Display-Hash") == sig

        # Next Page cycles through screens and Message renders cleanly without warning flash
        r_next = client.post("/api/screen/next", headers=hdr)
        assert r_next.status_code == 200
        assert r_next.json()["screen"] == "clock"

        r_msg = client.post("/api/message", json={"text": "HELLO WORLD"}, headers=hdr)
        assert r_msg.status_code == 200
        assert r_msg.json()["display"]["mode"] == "msg"
        assert r_msg.json()["display"]["icon"] == "msg"
        assert r_msg.json()["display"]["title"] == "HELLO WORLD"


def test_stock_uses_previous_close_and_capture_remember_task(tmp_path):
    from backend.llm import _heuristic_capture
    cap = _heuristic_capture("remeber to mail Vpromatics company", "Asia/Kolkata")
    assert cap["tool"] == "create_task"
    assert "Vpromatics" in cap["args"]["title"]

    settings = make_settings(tmp_path, stock_watchlist="ICICIBANK.NS")
    db = Database(settings.turso_database_url, timezone=settings.timezone)
    db.init_schema()
    tz = ZoneInfo("Asia/Kolkata")
    market_ts = int(datetime(2027, 1, 1, 11, 0, 0, tzinfo=tz).timestamp())

    # Simulate chartPreviousClose (2mo ago) being way lower, while regularMarketChangePercent is +0.22%
    ts_dec29 = int(datetime(2026, 12, 29, 15, 30, 0, tzinfo=tz).timestamp())
    ts_dec31 = int(datetime(2026, 12, 31, 15, 30, 0, tzinfo=tz).timestamp())
    ts_jan01 = int(datetime(2027, 1, 1, 15, 30, 0, tzinfo=tz).timestamp())

    class FakeYahoo:
        status_code = 200
        def json(self):
            return {
                "chart": {
                    "result": [{
                        "meta": {
                            "regularMarketPrice": 1627.4,
                            "chartPreviousClose": 1398.0,
                            "regularMarketChangePercent": 0.222,
                        },
                        "timestamp": [ts_dec29, ts_dec31, ts_jan01],
                        "indicators": {"quote": [{"close": [1610.0, 1623.8, 1627.4]}]},
                    }]
                }
            }

    with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=FakeYahoo())):
        res = asyncio.run(run_stock_alerts(db, settings, now_ts=market_ts))
        assert res["alerts"] == 0
        q = res["quotes"][0]
        assert q["pct"] == 0.22
        assert q["base_price"] == 1610.0
        assert q["base_diff"] == 17.4
        assert q["base_pct"] == 1.08

    # Verify OLED Stocks screen renders plain-English AI summary within 21 chars
    db.set_setting("screen_override", {"screen": "stocks", "expires_at": market_ts + 300}, now_ts=market_ts)
    disp = compute_display_state(db, settings, now_ts=market_ts)
    assert disp["mode"] == "stocks"
    assert disp["icon"] == "stock"
    assert len(disp["title"]) <= OLED_MAX_CHARS
    assert len(disp["subtitle"]) <= OLED_MAX_CHARS

    # Verify CSMIA crossed-runway radar projection (NO altitude digits, human aircraft type)
    from backend.radar_service import _build_oled_map, human_aircraft
    assert human_aircraft("B738") == "B737"
    assert human_aircraft("A20N") == "A320"
    sample_planes = [{
        "call": "AIC642", "lat": 19.092, "lon": 72.95, "hdg": 270,
        "type_label": "B737", "vert": "DESCENDING", "hint": "Approaching from E", "oled_hint": "APPR FROM E",
    }]
    rmap = _build_oled_map(settings.home_lat, settings.home_lon, sample_planes)
    assert len(rmap["home"]) == 2 and len(rmap["planes"]) == 1
    db.set_setting("latest_radar", {"source": "opensky", "planes": sample_planes, "map": rmap, "updated_at": market_ts}, now_ts=market_ts)
    db.set_setting("screen_override", {"screen": "radar", "expires_at": market_ts + 300}, now_ts=market_ts)
    rdisp = compute_display_state(db, settings, now_ts=market_ts)
    assert rdisp["mode"] == "radar"
    assert rdisp["icon"].startswith("rmap:")
    assert "B737" in rdisp["title"] and "FT" not in rdisp["title"]
    assert "APPR" in rdisp["subtitle"]

    # Verify security mail detection, internship tracker CRUD, and Top-3 brief consistency
    from backend.llm import extract_job_alerts_with_ai, generate_bedside_brief, is_security_mail
    assert is_security_mail("hirist.com", "Password reset request") is True
    assert is_security_mail("Hirist", "Password changed successfully") is True
    assert asyncio.run(extract_job_alerts_with_ai(
        [{"account_label": "MAIN", "sender": "Hirist", "subject": "Password changed successfully", "summary": "Password changed successfully"}],
        settings,
    )) == []
    db.add_internship(company="Optimspace", role="Data Science Intern", status="saved", deadline="2027-01-05", follow_up_date="2027-01-04", now_ts=market_ts)
    ints = db.list_internships()
    assert len(ints) == 1 and ints[0]["company"] == "Optimspace"
    brief = asyncio.run(generate_bedside_brief(
        weather={"temp_c": 29, "condition": "Clear"},
        next_event=None,
        mail_items=[{"sender": "hirist.com", "subject": "Password reset OTP", "summary": "Password reset"}],
        tasks=[],
        ai_stocks=None,
        settings=settings,
        mail_ai={"summary": "1 security alert on hirist."},
        internships=ints,
    ))
    assert "password reset" in brief["top_3"][0].lower()
    assert any("Optimspace" in x for x in brief["top_3"])

    # Verify PDF entry rules trigger deduplicated OLED alert (breakout >= entry AND LT ceiling cross)
    db.set_setting("stock_entry_rules", [
        {"id": "jan:KSB.NS", "symbol": "KSB.NS", "plan": "jan", "rule": "above", "entry": 627.0, "stop": 600.0, "t2": 681.0},
        {"id": "lt:POWERGRID.NS", "symbol": "POWERGRID.NS", "plan": "lt", "rule": "below", "entry": 268.0},
    ], now_ts=market_ts)

    class FakeEntryYahoo:
        status_code = 200
        def __init__(self, px, prev, sym):
            self.px = px
            self.prev = prev
            self.sym = sym
        def json(self):
            return {
                "chart": {
                    "result": [{
                        "meta": {"regularMarketPrice": self.px, "previousClose": self.prev},
                        "timestamp": [ts_dec29, ts_dec31, ts_jan01],
                        "indicators": {"quote": [{"close": [615.0, self.prev, self.px], "high": [620.0, self.prev, self.px], "low": [610.0, self.prev - 1, self.px - 1]}]},
                    }]
                }
            }

    async def fake_entry_get(self, url, **kwargs):
        if "KSB" in url:
            return FakeEntryYahoo(641.3, 622.0, "KSB.NS")
        if "POWERGRID" in url:
            return FakeEntryYahoo(266.0, 271.0, "POWERGRID.NS")
        return FakeEntryYahoo(1627.4, 1623.8, "ICICIBANK.NS")

    with patch("httpx.AsyncClient.get", new=fake_entry_get):
        r1 = asyncio.run(run_stock_alerts(db, settings, now_ts=market_ts))
        assert r1["alerts"] >= 2
        titles = {a["title"] for a in db.get_active_alerts(now_ts=market_ts)}
        assert "KSB BUY >=627" in titles
        assert "POWERGRI <=268" in titles
        # Must deduplicate second run on same day
        r2 = asyncio.run(run_stock_alerts(db, settings, now_ts=market_ts + 300))
        assert r2["alerts"] == 0
    db.close()



def test_security_ack_atomic_sync_hallucination_guard_and_ist_midnight(tmp_path):
    from backend.gmail_service import _sync_gmail_via_apps_script
    from backend.llm import generate_bedside_brief

    settings = make_settings(
        tmp_path,
        google_calendar_script_url="https://script.example/main",
        llm_api_key="gsk_fake_key",
    )
    app = create_app(settings)
    hdr = {"X-Nova-Key": "test-secret-key"}
    tz = ZoneInfo("Asia/Kolkata")

    with TestClient(app) as client:
        # 1. Privacy check: /api/state and /api/internships MUST reject unauthenticated requests
        assert client.get("/api/state").status_code == 401
        assert client.get("/api/internships").status_code == 401
        assert client.post("/api/internships", json={"company": "X", "role": "Y"}).status_code == 401

        # 2. Seed existing mail, then simulate failed Apps Script fetch -> inbox must NOT become blank
        db: Database = app.state.db
        now_ts = int(datetime(2027, 1, 3, 1, 15, 0, tzinfo=tz).timestamp())  # 01:15 AM IST (19:45 UTC prev day!)
        db.upsert_mail_item(
            "gs:MAIN:1:0", "gs:MAIN:1:0", "MAIN", "Indeed", "Data Science",
            8, True, "Data Science Intern", received_at=now_ts, now_ts=now_ts,
        )

        class FailingClient:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, url, **kw):
                raise RuntimeError("network timeout")

        with patch("backend.gmail_service.httpx.AsyncClient", FailingClient):
            res_fail = asyncio.run(_sync_gmail_via_apps_script(db, settings, now_ts))
            assert res_fail["status"] == "error"
            assert len(db.list_mail_items()) == 1  # untouched!

        # 3. Successful sync replaces stale rows atomically, dedupes Indeed, separates Indeed vs hirist, flags hirist
        class OkResp:
            def raise_for_status(self): pass
            def json(self):
                return {
                    "unread": 3,
                    "ai": {
                        "t": now_ts,
                        "sum": "1 internship alert, 1 password reset",
                        "items": [
                            {"who": "Indeed", "gist": "Data Science Intern at Optimspace (Remote)"},
                            {"who": "Indeed", "gist": "Data Science Intern at Optimspace (Remote)"},
                            {"who": "hirist.com", "gist": "Password reset request"},
                        ],
                    },
                }

        class OkClient:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, url, **kw):
                return OkResp()

        with patch("backend.gmail_service.httpx.AsyncClient", OkClient), patch(
            "backend.gmail_service.summarize_inbox_with_ai",
            new=AsyncMock(return_value={"oled_title": "2 IMPORTANT", "oled_sub": "SECURITY & INTERN", "summary": "Indeed and hirist items."}),
        ), patch("backend.gmail_service.extract_job_alerts_with_ai", new=AsyncMock(return_value=[])):
            res_ok = asyncio.run(_sync_gmail_via_apps_script(db, settings, now_ts))
            assert res_ok["processed"] == 2
            items = db.list_mail_items()
            by_sender = {m["sender"]: m for m in items}
            assert len(items) == 2
            assert by_sender["Indeed"]["summary"] != by_sender["hirist.com"]["summary"]
            assert by_sender["hirist.com"]["is_high_priority"] == 1
            hirist_id = by_sender["hirist.com"]["message_id"]

        # 4. "That was me" acknowledges hirist password reset & persists across subsequent syncs
        ack_res = client.post(f"/api/mail/{hirist_id}/ack", headers=hdr)
        assert ack_res.status_code == 200
        assert ack_res.json()["item"]["is_high_priority"] == 0
        with patch("backend.gmail_service.httpx.AsyncClient", OkClient), patch(
            "backend.gmail_service.summarize_inbox_with_ai",
            new=AsyncMock(return_value={"oled_title": "1 INTERN", "oled_sub": "OPTIMSPACE", "summary": "Indeed intern alert."}),
        ), patch("backend.gmail_service.extract_job_alerts_with_ai", new=AsyncMock(return_value=[])):
            asyncio.run(_sync_gmail_via_apps_script(db, settings, now_ts + 60))
            by_sender2 = {m["sender"]: m for m in db.list_mail_items()}
            assert by_sender2["hirist.com"]["is_high_priority"] == 0

        # 5. Programmatic hallucination guard rejects invented entity ("GhostCompany") from LLM brief
        with patch(
            "backend.llm._chat_json",
            new=AsyncMock(return_value={
                "top_3": ["Apply to GhostCompany immediately"],
                "summary": "You got an offer from GhostCompany today.",
                "oled_title": "GHOST",
                "oled_subtitle": "CHECK",
            }),
        ):
            guarded = asyncio.run(generate_bedside_brief(
                weather={"temp_c": 26, "condition": "Clear"},
                next_event=None,
                mail_items=db.list_mail_items(),
                tasks=[],
                ai_stocks=None,
                settings=settings,
                mail_ai={"summary": "Indeed intern alert."},
                internships=[],
            ))
            assert "GhostCompany" not in guarded["summary"]
            assert all("GhostCompany" not in x for x in guarded["top_3"])

        # 6. IST midnight-to-05:30AM check + Internship Tracker CRUD & Top-3 integration
        vp = client.post("/api/internships", json={
            "company": "Vproteomics", "role": "Bioinformatics Intern",
            "status": "applied", "follow_up_date": "2027-01-04",
        }, headers=hdr)
        assert vp.status_code == 200
        assert vp.json()["item"]["company"] == "Vproteomics"
        st = client.get("/api/state", headers=hdr).json()
        assert st["timezone"] == "Asia/Kolkata"
        assert any(i["company"] == "Vproteomics" for i in st["internships"])
