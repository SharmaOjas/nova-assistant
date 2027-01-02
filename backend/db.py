"""Turso (libsql) persistence layer with schema setup, startup hydration, and deduplication."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import libsql


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS focus_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task TEXT NOT NULL DEFAULT 'Focus',
        phase TEXT NOT NULL CHECK (phase IN ('focus', 'break')),
        duration_sec INTEGER NOT NULL,
        started_at INTEGER NOT NULL,
        ends_at INTEGER NOT NULL,
        paused_at INTEGER,
        remaining_sec INTEGER,
        status TEXT NOT NULL CHECK (status IN ('active', 'completed', 'cancelled')),
        source TEXT NOT NULL DEFAULT 'web',
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_focus_status ON focus_sessions(status, ends_at)",
    """
    CREATE TABLE IF NOT EXISTS daily_stats (
        date_local TEXT PRIMARY KEY,
        focus_minutes INTEGER NOT NULL DEFAULT 0,
        sessions_completed INTEGER NOT NULL DEFAULT 0,
        streak_days INTEGER NOT NULL DEFAULT 0,
        steps INTEGER,
        sleep_minutes INTEGER,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS display_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe_key TEXT UNIQUE NOT NULL,
        kind TEXT NOT NULL,
        priority INTEGER NOT NULL,
        mode TEXT NOT NULL,
        mood TEXT NOT NULL,
        icon TEXT NOT NULL,
        title TEXT NOT NULL,
        subtitle TEXT NOT NULL,
        ttl_seconds INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        dismissed_at INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_alerts_active ON display_alerts(dismissed_at, expires_at, priority DESC)",
    """
    CREATE TABLE IF NOT EXISTS calendar_events (
        event_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        start_ts INTEGER NOT NULL,
        end_ts INTEGER NOT NULL,
        location TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_calendar_window ON calendar_events(start_ts, end_ts)",
    """
    CREATE TABLE IF NOT EXISTS processed_events (
        dedupe_key TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        external_id TEXT,
        payload_json TEXT,
        processed_at INTEGER NOT NULL,
        expires_at INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scheduler_jobs (
        job_id TEXT PRIMARY KEY,
        last_run_at INTEGER,
        next_run_at INTEGER,
        last_status TEXT,
        last_error TEXT,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mail_items (
        message_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        account_label TEXT NOT NULL,
        sender TEXT NOT NULL,
        subject TEXT NOT NULL,
        urgency_score INTEGER NOT NULL DEFAULT 0,
        is_high_priority INTEGER NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '',
        draft_id TEXT,
        draft_body TEXT NOT NULL DEFAULT '',
        draft_status TEXT NOT NULL DEFAULT 'none',
        received_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mail_received ON mail_items(received_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS follow_ups (
        thread_id TEXT PRIMARY KEY,
        account_label TEXT NOT NULL,
        recipient TEXT NOT NULL,
        subject TEXT NOT NULL,
        sent_at INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        suggested_nudge TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_followup_status ON follow_ups(status, sent_at ASC)",
    """
    CREATE TABLE IF NOT EXISTS captured_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        raw_text TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('task', 'event', 'focus', 'note')),
        title TEXT NOT NULL,
        tags_json TEXT NOT NULL DEFAULT '[]',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'open',
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_captured_created ON captured_items(created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS signal_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe_key TEXT UNIQUE NOT NULL,
        category TEXT NOT NULL,
        title TEXT NOT NULL,
        detail TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_signal_created ON signal_logs(created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS internships (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company TEXT NOT NULL,
        role TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'saved',
        deadline TEXT NOT NULL DEFAULT '',
        follow_up_date TEXT NOT NULL DEFAULT '',
        apply_url TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intern_deadline ON internships(deadline ASC, updated_at DESC)",
]


def _rows_to_dicts(cursor: Any) -> list[dict[str, Any]]:
    if not cursor.description:
        return []
    cols = [col[0] for col in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _row_to_dict(cursor: Any) -> dict[str, Any] | None:
    rows = _rows_to_dicts(cursor)
    return rows[0] if rows else None


class Database:
    """Thread-safe Turso/libSQL repository with automatic reconnect and read-through cache."""

    def __init__(self, url: str, auth_token: str = "", timezone: str = "Asia/Kolkata") -> None:
        self.url = url or ":memory:"
        self.auth_token = auth_token
        self.tz = ZoneInfo(timezone)
        self._lock = threading.RLock()
        self._conn = self._connect()
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_ttl = 15.0
        self._on_change: Any = None

    def set_change_callback(self, cb: Any) -> None:
        self._on_change = cb

    def _notify_change(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                pass

    _MISS = object()

    def _cache_get(self, key: str) -> Any:
        entry = self._cache.get(key)
        if entry is None:
            return self._MISS
        ts, val = entry
        if (time.monotonic() - ts) >= self._cache_ttl:
            self._cache.pop(key, None)
            return self._MISS
        return val

    def _cache_set(self, key: str, val: Any) -> Any:
        self._cache[key] = (time.monotonic(), val)
        return val

    def _cache_del(self, *keys: str) -> None:
        for k in keys:
            self._cache.pop(k, None)

    def _cache_del_prefix(self, prefix: str) -> None:
        for k in list(self._cache.keys()):
            if k.startswith(prefix):
                self._cache.pop(k, None)

    def _connect(self) -> Any:
        is_remote = self.url.startswith(("libsql://", "https://", "http://"))
        if is_remote:
            return libsql.connect(self.url, auth_token=self.auth_token)
        return libsql.connect(self.url)

    def _is_remote(self) -> bool:
        return self.url.startswith(("libsql://", "https://", "http://"))

    def _execute(self, sql: str, params: tuple[Any, ...] = (), commit: bool = False) -> Any:
        with self._lock:
            for attempt in range(2):
                try:
                    cur = self._conn.execute(sql, params)
                    if commit:
                        self._conn.commit()
                    return cur
                except Exception:
                    if attempt == 0 and self._is_remote():
                        try:
                            self._conn.close()
                        except Exception:
                            pass
                        self._conn = self._connect()
                        continue
                    raise

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def init_schema(self) -> None:
        with self._lock:
            for stmt in SCHEMA_STATEMENTS:
                self._execute(stmt)
            # Safe idempotent migrations for pre-Phase-3 daily_stats tables
            for col_sql in (
                "ALTER TABLE daily_stats ADD COLUMN steps INTEGER",
                "ALTER TABLE daily_stats ADD COLUMN sleep_minutes INTEGER",
            ):
                try:
                    self._execute(col_sql)
                except Exception:
                    pass
            self._conn.commit()

    def local_date_str(self, ts: int | None = None) -> str:
        dt = datetime.fromtimestamp(ts or int(time.time()), tz=self.tz)
        return dt.strftime("%Y-%m-%d")

    # ---- Settings ----

    def _all_settings(self) -> dict[str, Any]:
        with self._lock:
            cached = self._cache_get("settings")
            if cached is not self._MISS:
                return cached
            cur = self._execute("SELECT key, value_json FROM app_settings")
            data = {row["key"]: json.loads(row["value_json"]) for row in _rows_to_dicts(cur)}
            return self._cache_set("settings", data)

    def get_setting(self, key: str, default: Any = None) -> Any:
        return self._all_settings().get(key, default)

    def set_setting(self, key: str, value: Any, now_ts: int | None = None) -> None:
        ts = now_ts or int(time.time())
        with self._lock:
            self._execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), ts),
                commit=True,
            )
            cached = self._cache_get("settings")
            if cached is not self._MISS:
                cached[key] = value
                self._cache_set("settings", cached)
        self._notify_change()

    # ---- Focus sessions & daily stats ----

    def get_active_focus(self) -> dict[str, Any] | None:
        with self._lock:
            cached = self._cache_get("active_focus")
            if cached is not self._MISS:
                return dict(cached) if cached else None
            cur = self._execute(
                "SELECT * FROM focus_sessions WHERE status = 'active' ORDER BY id DESC LIMIT 1"
            )
            row = _row_to_dict(cur)
            self._cache_set("active_focus", row)
            self._notify_change()
            return dict(row) if row else None

    def start_focus(
        self,
        minutes: int,
        task: str = "Focus",
        phase: str = "focus",
        source: str = "web",
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        duration_sec = max(60, int(minutes) * 60)
        clean_task = (task or "Focus").strip()[:40] or "Focus"
        with self._lock:
            self._execute(
                "UPDATE focus_sessions SET status = 'cancelled' WHERE status = 'active'",
                (),
            )
            cur = self._execute(
                """
                INSERT INTO focus_sessions
                    (task, phase, duration_sec, started_at, ends_at, paused_at, remaining_sec, status, source, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, NULL, 'active', ?, ?)
                """,
                (clean_task, phase, duration_sec, ts, ts + duration_sec, source, ts),
            )
            session_id = cur.lastrowid
            self._conn.commit()
            row = _row_to_dict(
                self._execute("SELECT * FROM focus_sessions WHERE id = ?", (session_id,))
            )
            assert row is not None
            self._cache_set("active_focus", row)
            self._notify_change()
            return dict(row)

    def pause_or_resume_focus(self, now_ts: int | None = None) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        with self._lock:
            session = self.get_active_focus()
            if not session:
                return None
            if session["paused_at"] is None:
                rem = max(0, int(session["ends_at"]) - ts)
                self._execute(
                    "UPDATE focus_sessions SET paused_at = ?, remaining_sec = ? WHERE id = ?",
                    (ts, rem, session["id"]),
                    commit=True,
                )
            else:
                rem = max(1, int(session["remaining_sec"] or 0))
                self._execute(
                    "UPDATE focus_sessions SET paused_at = NULL, remaining_sec = NULL, ends_at = ? WHERE id = ?",
                    (ts + rem, session["id"]),
                    commit=True,
                )
            self._cache_del("active_focus")
            out = self.get_active_focus()
        self._notify_change()
        return out

    def stop_focus(self, now_ts: int | None = None) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        with self._lock:
            session = self.get_active_focus()
            if not session:
                return None
            if session["phase"] == "focus":
                rem = (
                    int(session["remaining_sec"] or 0)
                    if session["paused_at"] is not None
                    else max(0, int(session["ends_at"]) - ts)
                )
                elapsed_min = max(0, (int(session["duration_sec"]) - rem) // 60)
                if elapsed_min > 0:
                    self._add_focus_progress(elapsed_min, completed_session=False, now_ts=ts)
            self._execute(
                "UPDATE focus_sessions SET status = 'cancelled' WHERE id = ?",
                (session["id"],),
                commit=True,
            )
            self._cache_set("active_focus", None)
            self._notify_change()
            return session

    def _add_focus_progress(
        self, minutes: int, completed_session: bool, now_ts: int | None = None
    ) -> None:
        ts = now_ts or int(time.time())
        today_str = self.local_date_str(ts)
        yesterday_str = (
            datetime.fromtimestamp(ts, tz=self.tz) - timedelta(days=1)
        ).strftime("%Y-%m-%d")

        cur = self._execute("SELECT * FROM daily_stats WHERE date_local = ?", (today_str,))
        today_row = _row_to_dict(cur)
        y_row = _row_to_dict(
            self._execute("SELECT streak_days, sessions_completed FROM daily_stats WHERE date_local = ?", (yesterday_str,))
        )

        prev_streak = int(y_row["streak_days"]) if (y_row and int(y_row["sessions_completed"]) > 0) else 0
        if today_row:
            new_minutes = int(today_row["focus_minutes"]) + minutes
            new_sessions = int(today_row["sessions_completed"]) + (1 if completed_session else 0)
            streak = int(today_row["streak_days"])
            if completed_session and streak == 0:
                streak = prev_streak + 1
            self._execute(
                """
                UPDATE daily_stats
                SET focus_minutes = ?, sessions_completed = ?, streak_days = ?, updated_at = ?
                WHERE date_local = ?
                """,
                (new_minutes, new_sessions, streak, ts, today_str),
                commit=True,
            )
        else:
            streak = (prev_streak + 1) if completed_session else prev_streak
            self._execute(
                """
                INSERT INTO daily_stats (date_local, focus_minutes, sessions_completed, streak_days, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (today_str, minutes, 1 if completed_session else 0, streak, ts),
                commit=True,
            )
        self._cache_del(f"daily_stats:{today_str}")

    def complete_expired_focus_sessions(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = now_ts or int(time.time())
        with self._lock:
            active = self.get_active_focus()
            if not active or active["paused_at"] is not None or int(active["ends_at"]) > ts:
                return []
            cur = self._execute(
                """
                SELECT * FROM focus_sessions
                WHERE status = 'active' AND paused_at IS NULL AND ends_at <= ?
                ORDER BY ends_at ASC
                """,
                (ts,),
            )
            expired = _rows_to_dicts(cur)
            for sess in expired:
                self._execute(
                    "UPDATE focus_sessions SET status = 'completed' WHERE id = ?",
                    (sess["id"],),
                )
                mins = max(1, int(sess["duration_sec"]) // 60)
                if sess["phase"] == "focus":
                    self._add_focus_progress(mins, completed_session=True, now_ts=int(sess["ends_at"]))
                    title = "FOCUS COMPLETE"
                    sub = f"{mins}M SESSION DONE"
                    mood = "happy"
                    icon = "check"
                else:
                    title = "BREAK OVER"
                    sub = "READY TO FOCUS"
                    mood = "neutral"
                    icon = "timer"
                # Alert expires relative to actual completion time (or at least 18s from now if caught up on cold start)
                end_ts = int(sess["ends_at"])
                alert_created = ts if ts - end_ts <= 300 else end_ts
                self.enqueue_alert(
                    dedupe_key=f"focus_done:{sess['id']}",
                    kind="focus_done",
                    priority=90,
                    mode="alert",
                    mood=mood,
                    icon=icon,
                    title=title,
                    subtitle=sub,
                    ttl_seconds=18,
                    now_ts=alert_created,
                )
            if expired:
                self._conn.commit()
                self._cache_del("active_focus")
            return expired

    def get_daily_stats(self, now_ts: int | None = None) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        today_str = self.local_date_str(ts)
        with self._lock:
            cache_key = f"daily_stats:{today_str}"
            cached = self._cache_get(cache_key)
            if cached is not self._MISS:
                return dict(cached)
            row = _row_to_dict(
                self._execute("SELECT * FROM daily_stats WHERE date_local = ?", (today_str,))
            )
            if row:
                return dict(self._cache_set(cache_key, row))
            yesterday_str = (
                datetime.fromtimestamp(ts, tz=self.tz) - timedelta(days=1)
            ).strftime("%Y-%m-%d")
            y_row = _row_to_dict(
                self._execute("SELECT streak_days, sessions_completed FROM daily_stats WHERE date_local = ?", (yesterday_str,))
            )
            streak = int(y_row["streak_days"]) if (y_row and int(y_row["sessions_completed"]) > 0) else 0
            empty = {
                "date_local": today_str,
                "focus_minutes": 0,
                "sessions_completed": 0,
                "streak_days": streak,
                "steps": None,
                "sleep_minutes": None,
                "updated_at": ts,
            }
            return dict(self._cache_set(cache_key, empty))

    def upsert_health_metrics(
        self,
        steps: int | None = None,
        sleep_minutes: int | None = None,
        date_local: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        target_date = date_local or self.local_date_str(ts)
        with self._lock:
            existing = _row_to_dict(
                self._execute("SELECT * FROM daily_stats WHERE date_local = ?", (target_date,))
            )
            if existing:
                new_steps = steps if steps is not None else existing.get("steps")
                new_sleep = sleep_minutes if sleep_minutes is not None else existing.get("sleep_minutes")
                self._execute(
                    "UPDATE daily_stats SET steps = ?, sleep_minutes = ?, updated_at = ? WHERE date_local = ?",
                    (new_steps, new_sleep, ts, target_date),
                    commit=True,
                )
            else:
                base = self.get_daily_stats(ts)
                streak = base["streak_days"] if target_date == base["date_local"] else 0
                self._execute(
                    """
                    INSERT INTO daily_stats
                        (date_local, focus_minutes, sessions_completed, streak_days, steps, sleep_minutes, updated_at)
                    VALUES (?, 0, 0, ?, ?, ?, ?)
                    """,
                    (target_date, streak, steps, sleep_minutes, ts),
                    commit=True,
                )
            row = _row_to_dict(
                self._execute("SELECT * FROM daily_stats WHERE date_local = ?", (target_date,))
            )
            assert row is not None
            self._cache_set(f"daily_stats:{target_date}", row)
            self._notify_change()
            return dict(row)

    # ---- Phase 3: Signal Logs ----

    def log_signal(
        self,
        dedupe_key: str,
        category: str,
        title: str,
        detail: str,
        now_ts: int | None = None,
    ) -> bool:
        ts = now_ts or int(time.time())
        cur = self._execute(
            """
            INSERT OR IGNORE INTO signal_logs (dedupe_key, category, title, detail, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (dedupe_key, category[:24], title[:120], detail[:600], ts),
            commit=True,
        )
        if cur.rowcount > 0:
            self._cache_del("signals")
        return cur.rowcount > 0

    def list_signals(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock:
            cached = self._cache_get("signals")
            if cached is not self._MISS:
                return list(cached[:limit])
            cur = self._execute(
                "SELECT * FROM signal_logs ORDER BY created_at DESC, id DESC LIMIT 30"
            )
            rows = self._cache_set("signals", _rows_to_dicts(cur))
            return list(rows[:limit])

    def clear_signals(self) -> None:
        with self._lock:
            self._execute("DELETE FROM signal_logs", (), commit=True)
            self._cache_del("signals")

    # ---- Display alerts & deduplication ----

    def enqueue_alert(
        self,
        dedupe_key: str,
        kind: str,
        priority: int,
        mode: str,
        mood: str,
        icon: str,
        title: str,
        subtitle: str,
        ttl_seconds: int = 18,
        now_ts: int | None = None,
    ) -> int | None:
        ts = now_ts or int(time.time())
        ttl = max(5, min(300, int(ttl_seconds)))
        expires_at = ts + ttl
        with self._lock:
            cur = self._execute(
                """
                INSERT OR IGNORE INTO display_alerts
                    (dedupe_key, kind, priority, mode, mood, icon, title, subtitle, ttl_seconds, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedupe_key,
                    kind,
                    int(priority),
                    mode,
                    mood,
                    icon,
                    title[:40],
                    subtitle[:40],
                    ttl,
                    ts,
                    expires_at,
                ),
                commit=True,
            )
            if cur.rowcount == 0:
                existing = _row_to_dict(
                    self._execute("SELECT id FROM display_alerts WHERE dedupe_key = ?", (dedupe_key,))
                )
                return int(existing["id"]) if existing else None
            self._cache_del("alerts")
            self._notify_change()
            return int(cur.lastrowid)

    def get_active_alerts(self, min_priority: int = 0, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = now_ts or int(time.time())
        with self._lock:
            cached = self._cache_get("alerts")
            if cached is self._MISS:
                cur = self._execute(
                    """
                    SELECT * FROM display_alerts
                    WHERE dismissed_at IS NULL
                    ORDER BY priority DESC, created_at DESC, id DESC
                    LIMIT 50
                    """
                )
                cached = self._cache_set("alerts", _rows_to_dicts(cur))
            return [
                a for a in cached
                if int(a["expires_at"]) > ts and int(a["priority"]) >= min_priority
            ]

    def dismiss_alert(self, alert_id: int, now_ts: int | None = None) -> bool:
        ts = now_ts or int(time.time())
        cur = self._execute(
            "UPDATE display_alerts SET dismissed_at = ? WHERE id = ? AND dismissed_at IS NULL",
            (ts, alert_id),
            commit=True,
        )
        if cur.rowcount > 0:
            self._cache_del("alerts")
            self._notify_change()
        return cur.rowcount > 0

    def dismiss_manual_alerts(self, now_ts: int | None = None) -> int:
        ts = now_ts or int(time.time())
        cur = self._execute(
            "UPDATE display_alerts SET dismissed_at = ? WHERE dismissed_at IS NULL AND expires_at > ? AND dedupe_key LIKE 'manual:%'",
            (ts, ts),
            commit=True,
        )
        if cur.rowcount > 0:
            self._cache_del("alerts")
            self._notify_change()
        return cur.rowcount

    def prune_expired(self, now_ts: int | None = None) -> None:
        ts = now_ts or int(time.time())
        cutoff = ts - 86400  # keep recent 24h for audit, prune older
        with self._lock:
            self._execute(
                "DELETE FROM display_alerts WHERE (expires_at < ? OR dismissed_at < ?)",
                (cutoff, cutoff),
            )
            self._execute(
                "DELETE FROM processed_events WHERE expires_at IS NOT NULL AND expires_at < ?",
                (ts,),
            )
            self._execute("DELETE FROM calendar_events WHERE end_ts < ?", (cutoff,))
            self._conn.commit()
            self._cache_del("alerts", "calendar")

    # ---- Calendar events ----

    def upsert_calendar_event(
        self,
        event_id: str,
        title: str,
        start_ts: int,
        end_ts: int,
        location: str = "",
        now_ts: int | None = None,
    ) -> None:
        ts = now_ts or int(time.time())
        with self._lock:
            self._execute(
                """
                INSERT INTO calendar_events (event_id, title, start_ts, end_ts, location, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    title = excluded.title,
                    start_ts = excluded.start_ts,
                    end_ts = excluded.end_ts,
                    location = excluded.location,
                    updated_at = excluded.updated_at
                """,
                (str(event_id), str(title)[:80], int(start_ts), int(end_ts), str(location)[:80], ts),
                commit=True,
            )
            self._cache_del("calendar")
        self._notify_change()

    def replace_upcoming_calendar_events(self, events: list[dict[str, Any]], now_ts: int | None = None) -> None:
        ts = now_ts or int(time.time())
        with self._lock:
            self._execute("DELETE FROM calendar_events WHERE end_ts >= ?", (ts - 3600,))
            for ev in events:
                self._execute(
                    """
                    INSERT INTO calendar_events (event_id, title, start_ts, end_ts, location, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        title = excluded.title,
                        start_ts = excluded.start_ts,
                        end_ts = excluded.end_ts,
                        location = excluded.location,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(ev["event_id"]),
                        str(ev["title"])[:80],
                        int(ev["start_ts"]),
                        int(ev["end_ts"]),
                        str(ev.get("location", ""))[:80],
                        ts,
                    ),
                )
            self._conn.commit()
            self._cache_del("calendar")
        self._notify_change()

    def _cached_calendar_events(self) -> list[dict[str, Any]]:
        with self._lock:
            cached = self._cache_get("calendar")
            if cached is not self._MISS:
                return cached
            cur = self._execute(
                "SELECT * FROM calendar_events ORDER BY start_ts ASC LIMIT 50"
            )
            return self._cache_set("calendar", _rows_to_dicts(cur))

    def get_relevant_calendar_event(
        self, lead_minutes: int = 15, now_ts: int | None = None
    ) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        horizon = ts + max(1, lead_minutes) * 60
        for ev in self._cached_calendar_events():
            if int(ev["end_ts"]) > ts and int(ev["start_ts"]) <= horizon:
                return ev
        return None

    def get_next_calendar_event(self, now_ts: int | None = None) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        for ev in self._cached_calendar_events():
            if int(ev["end_ts"]) > ts:
                return ev
        return None

    # ---- Deduplication & Scheduler tracking ----

    def is_event_processed(self, dedupe_key: str) -> bool:
        cur = self._execute("SELECT 1 FROM processed_events WHERE dedupe_key = ?", (dedupe_key,))
        return cur.fetchone() is not None

    def mark_event_processed(
        self,
        dedupe_key: str,
        source: str,
        external_id: str | None = None,
        payload: dict[str, Any] | None = None,
        ttl_seconds: int | None = None,
        now_ts: int | None = None,
    ) -> bool:
        ts = now_ts or int(time.time())
        expires_at = (ts + ttl_seconds) if ttl_seconds else None
        cur = self._execute(
            """
            INSERT OR IGNORE INTO processed_events
                (dedupe_key, source, external_id, payload_json, processed_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                dedupe_key,
                source,
                external_id,
                json.dumps(payload) if payload is not None else None,
                ts,
                expires_at,
            ),
            commit=True,
        )
        return cur.rowcount > 0

    def record_job_run(
        self,
        job_id: str,
        status: str,
        error: str | None = None,
        next_run_at: int | None = None,
        now_ts: int | None = None,
    ) -> None:
        ts = now_ts or int(time.time())
        self._execute(
            """
            INSERT INTO scheduler_jobs (job_id, last_run_at, next_run_at, last_status, last_error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                last_run_at = excluded.last_run_at,
                next_run_at = excluded.next_run_at,
                last_status = excluded.last_status,
                last_error = excluded.last_error,
                updated_at = excluded.updated_at
            """,
            (job_id, ts, next_run_at, status, (error or "")[:300] or None, ts),
            commit=True,
        )

    def get_job_last_run(self, job_id: str) -> int | None:
        cur = self._execute("SELECT last_run_at FROM scheduler_jobs WHERE job_id = ?", (job_id,))
        row = _row_to_dict(cur)
        return int(row["last_run_at"]) if (row and row["last_run_at"] is not None) else None

    # ---- Phase 2: Mail Triage & Drafts ----

    def upsert_mail_item(
        self,
        message_id: str,
        thread_id: str,
        account_label: str,
        sender: str,
        subject: str,
        urgency_score: int,
        is_high_priority: bool,
        summary: str,
        draft_id: str | None = None,
        draft_body: str = "",
        draft_status: str = "none",
        received_at: int | None = None,
        now_ts: int | None = None,
    ) -> None:
        ts = now_ts or int(time.time())
        rec = received_at or ts
        self._execute(
            """
            INSERT INTO mail_items
                (message_id, thread_id, account_label, sender, subject, urgency_score,
                 is_high_priority, summary, draft_id, draft_body, draft_status, received_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                urgency_score = excluded.urgency_score,
                is_high_priority = excluded.is_high_priority,
                summary = excluded.summary,
                draft_id = COALESCE(excluded.draft_id, mail_items.draft_id),
                draft_body = CASE WHEN excluded.draft_body != '' THEN excluded.draft_body ELSE mail_items.draft_body END,
                draft_status = CASE WHEN excluded.draft_status != 'none' THEN excluded.draft_status ELSE mail_items.draft_status END,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                thread_id,
                account_label,
                sender[:120],
                subject[:200],
                int(urgency_score),
                1 if is_high_priority else 0,
                summary[:500],
                draft_id,
                draft_body[:4000],
                draft_status,
                rec,
                ts,
            ),
            commit=True,
        )
        self._cache_del("mail_items", "ready_drafts")
        self._notify_change()

    def clear_apps_script_mail(self, account_label: str) -> None:
        """Replace older Apps Script digest rows for an account so duplicates/stale emails do not pile up."""
        self._execute(
            "DELETE FROM mail_items WHERE account_label = ? AND message_id LIKE 'gs:%'",
            (account_label,),
            commit=True,
        )
        self._cache_del("mail_items", "ready_drafts")

    def replace_apps_script_mail_batch(
        self, account_label: str, items: list[dict[str, Any]], now_ts: int | None = None
    ) -> None:
        """Atomically delete old Apps Script rows for an account and insert the new batch in one transaction."""
        ts = now_ts or int(time.time())
        with self._lock:
            self._execute(
                "DELETE FROM mail_items WHERE account_label = ? AND message_id LIKE 'gs:%'",
                (account_label,),
                commit=False,
            )
            for it in items:
                self._execute(
                    """
                    INSERT INTO mail_items
                        (message_id, thread_id, account_label, sender, subject, urgency_score,
                         is_high_priority, summary, draft_id, draft_body, draft_status, received_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, '', 'none', ?, ?)
                    """,
                    (
                        it["message_id"],
                        it["thread_id"],
                        account_label,
                        str(it["sender"])[:120],
                        str(it["subject"])[:200],
                        int(it["urgency_score"]),
                        1 if it["is_high_priority"] else 0,
                        str(it["summary"])[:500],
                        int(it.get("received_at") or ts),
                        ts,
                    ),
                    commit=False,
                )
            self._conn.commit()
        self._cache_del("mail_items", "ready_drafts")
        self._notify_change()

    def acknowledge_mail_security(self, message_id: str, now_ts: int | None = None) -> dict[str, Any] | None:
        """Mark a security / password reset email as confirmed by the user ("That was me")."""
        ts = now_ts or int(time.time())
        with self._lock:
            row = _row_to_dict(self._execute("SELECT * FROM mail_items WHERE message_id = ?", (message_id,)))
            if not row:
                return None
            new_sum = str(row.get("summary") or row.get("subject") or "")
            if "(Confirmed by you)" not in new_sum:
                new_sum = f"{new_sum} (Confirmed by you)".strip()
            self._execute(
                """
                UPDATE mail_items
                SET is_high_priority = 0, urgency_score = 3, summary = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (new_sum[:500], ts, message_id),
                commit=False,
            )
            self._execute(
                "UPDATE display_alerts SET dismissed_at = ? WHERE kind = 'security' AND dismissed_at IS NULL",
                (ts,),
                commit=False,
            )
            self._conn.commit()
            updated = _row_to_dict(self._execute("SELECT * FROM mail_items WHERE message_id = ?", (message_id,)))
        self._cache_del("mail_items", "alerts")
        self._notify_change()
        return updated

    def list_mail_items(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock:
            cached = self._cache_get("mail_items")
            if cached is not self._MISS:
                return list(cached[:limit])
            cur = self._execute(
                "SELECT * FROM mail_items ORDER BY received_at DESC, updated_at DESC LIMIT 30"
            )
            rows = self._cache_set("mail_items", _rows_to_dicts(cur))
            return list(rows[:limit])

    def count_ready_drafts(self) -> int:
        with self._lock:
            cached = self._cache_get("ready_drafts")
            if cached is not self._MISS:
                return int(cached)
            cur = self._execute("SELECT COUNT(*) AS cnt FROM mail_items WHERE draft_status = 'ready'")
            row = _row_to_dict(cur)
            val = int(row["cnt"]) if row else 0
            return int(self._cache_set("ready_drafts", val))

    def dismiss_draft(self, message_id: str, now_ts: int | None = None) -> bool:
        ts = now_ts or int(time.time())
        cur = self._execute(
            "UPDATE mail_items SET draft_status = 'dismissed', updated_at = ? WHERE message_id = ?",
            (ts, message_id),
            commit=True,
        )
        if cur.rowcount > 0:
            self._cache_del("mail_items", "ready_drafts")
            self._notify_change()
        return cur.rowcount > 0

    # ---- Phase 2: Follow-Up Radar ----

    def upsert_follow_up(
        self,
        thread_id: str,
        account_label: str,
        recipient: str,
        subject: str,
        sent_at: int,
        reason: str,
        suggested_nudge: str,
        status: str = "open",
        now_ts: int | None = None,
    ) -> None:
        ts = now_ts or int(time.time())
        self._execute(
            """
            INSERT INTO follow_ups
                (thread_id, account_label, recipient, subject, sent_at, reason, suggested_nudge, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                recipient = excluded.recipient,
                subject = excluded.subject,
                sent_at = excluded.sent_at,
                reason = excluded.reason,
                suggested_nudge = excluded.suggested_nudge,
                status = CASE WHEN follow_ups.status = 'dismissed' THEN 'dismissed' ELSE excluded.status END,
                updated_at = excluded.updated_at
            """,
            (
                thread_id,
                account_label,
                recipient[:120],
                subject[:200],
                int(sent_at),
                reason[:300],
                suggested_nudge[:1000],
                status,
                ts,
            ),
            commit=True,
        )
        self._cache_del_prefix("follow_ups:")

    def resolve_follow_up(self, thread_id: str, status: str = "resolved", now_ts: int | None = None) -> bool:
        ts = now_ts or int(time.time())
        cur = self._execute(
            "UPDATE follow_ups SET status = ?, updated_at = ? WHERE thread_id = ?",
            (status, ts, thread_id),
            commit=True,
        )
        if cur.rowcount > 0:
            self._cache_del_prefix("follow_ups:")
        return cur.rowcount > 0

    def list_follow_ups(self, status: str = "open", limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            cache_key = f"follow_ups:{status}"
            cached = self._cache_get(cache_key)
            if cached is not self._MISS:
                return list(cached[:limit])
            cur = self._execute(
                "SELECT * FROM follow_ups WHERE status = ? ORDER BY sent_at ASC LIMIT 30",
                (status,),
            )
            rows = self._cache_set(cache_key, _rows_to_dicts(cur))
            return list(rows[:limit])

    # ---- Phase 2: Second Brain Capture ----

    def add_captured_item(
        self,
        raw_text: str,
        kind: str,
        title: str,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "open",
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        with self._lock:
            cur = self._execute(
                """
                INSERT INTO captured_items (raw_text, kind, title, tags_json, metadata_json, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    raw_text[:1000],
                    kind,
                    title[:120],
                    json.dumps(tags or []),
                    json.dumps(metadata or {}),
                    status,
                    ts,
                ),
                commit=True,
            )
            item_id = cur.lastrowid
            row = _row_to_dict(self._execute("SELECT * FROM captured_items WHERE id = ?", (item_id,)))
            assert row is not None
            self._cache_del("captured_items")
            return self._decode_captured(row)

    def _decode_captured(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["tags"] = json.loads(out.pop("tags_json", "[]") or "[]")
        out["metadata"] = json.loads(out.pop("metadata_json", "{}") or "{}")
        return out

    def list_captured_items(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            cached = self._cache_get("captured_items")
            if cached is not self._MISS:
                return list(cached[:limit])
            cur = self._execute(
                "SELECT * FROM captured_items ORDER BY created_at DESC, id DESC LIMIT 30"
            )
            rows = self._cache_set("captured_items", [self._decode_captured(r) for r in _rows_to_dicts(cur)])
            return list(rows[:limit])

    def toggle_captured_item(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = _row_to_dict(self._execute("SELECT * FROM captured_items WHERE id = ?", (item_id,)))
            if not row:
                return None
            new_status = "done" if row["status"] != "done" else "open"
            self._execute(
                "UPDATE captured_items SET status = ? WHERE id = ?",
                (new_status, item_id),
                commit=True,
            )
            self._cache_del("captured_items")
            updated = _row_to_dict(self._execute("SELECT * FROM captured_items WHERE id = ?", (item_id,)))
            return self._decode_captured(updated) if updated else None

    # ---- Internship & Application Tracker ----

    def list_internships(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            cached = self._cache_get("internships")
            if cached is not self._MISS:
                return list(cached[:limit])
            cur = self._execute(
                """
                SELECT * FROM internships
                ORDER BY
                    CASE WHEN status IN ('rejected','archived') THEN 1 ELSE 0 END ASC,
                    CASE WHEN deadline = '' THEN '9999-12-31' ELSE deadline END ASC,
                    updated_at DESC
                LIMIT 60
                """
            )
            rows = self._cache_set("internships", _rows_to_dicts(cur))
            return list(rows[:limit])

    def add_internship(
        self,
        company: str,
        role: str,
        status: str = "saved",
        deadline: str = "",
        follow_up_date: str = "",
        apply_url: str = "",
        notes: str = "",
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        with self._lock:
            cur = self._execute(
                """
                INSERT INTO internships (company, role, status, deadline, follow_up_date, apply_url, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    company.strip()[:80],
                    role.strip()[:120],
                    status.strip().lower()[:20],
                    deadline.strip()[:20],
                    follow_up_date.strip()[:20],
                    apply_url.strip()[:300],
                    notes.strip()[:300],
                    ts,
                    ts,
                ),
                commit=True,
            )
            row = _row_to_dict(self._execute("SELECT * FROM internships WHERE id = ?", (cur.lastrowid,)))
            assert row is not None
            self._cache_del("internships")
            return row

    def update_internship(self, item_id: int, fields: dict[str, Any], now_ts: int | None = None) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        allowed = {"company", "role", "status", "deadline", "follow_up_date", "apply_url", "notes"}
        updates = [(k, str(v).strip()) for k, v in fields.items() if k in allowed and v is not None]
        if not updates:
            return None
        with self._lock:
            set_sql = ", ".join(f"{k} = ?" for k, _ in updates) + ", updated_at = ?"
            params = tuple(v for _, v in updates) + (ts, item_id)
            self._execute(f"UPDATE internships SET {set_sql} WHERE id = ?", params, commit=True)
            row = _row_to_dict(self._execute("SELECT * FROM internships WHERE id = ?", (item_id,)))
            self._cache_del("internships")
            return row

    def delete_internship(self, item_id: int) -> bool:
        cur = self._execute("DELETE FROM internships WHERE id = ?", (item_id,), commit=True)
        if cur.rowcount > 0:
            self._cache_del("internships")
        return cur.rowcount > 0
