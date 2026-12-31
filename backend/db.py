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
    """Thread-safe Turso/libSQL repository with automatic reconnect on transient remote drops."""

    def __init__(self, url: str, auth_token: str = "", timezone: str = "Asia/Kolkata") -> None:
        self.url = url or ":memory:"
        self.auth_token = auth_token
        self.tz = ZoneInfo(timezone)
        self._lock = threading.RLock()
        self._conn = self._connect()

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
            self._conn.commit()

    def local_date_str(self, ts: int | None = None) -> str:
        dt = datetime.fromtimestamp(ts or int(time.time()), tz=self.tz)
        return dt.strftime("%Y-%m-%d")

    # ---- Settings ----

    def get_setting(self, key: str, default: Any = None) -> Any:
        cur = self._execute("SELECT value_json FROM app_settings WHERE key = ?", (key,))
        row = _row_to_dict(cur)
        if not row:
            return default
        return json.loads(row["value_json"])

    def set_setting(self, key: str, value: Any, now_ts: int | None = None) -> None:
        ts = now_ts or int(time.time())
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

    # ---- Focus sessions & daily stats ----

    def get_active_focus(self) -> dict[str, Any] | None:
        cur = self._execute(
            "SELECT * FROM focus_sessions WHERE status = 'active' ORDER BY id DESC LIMIT 1"
        )
        return _row_to_dict(cur)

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
            return row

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
            return self.get_active_focus()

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

    def complete_expired_focus_sessions(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = now_ts or int(time.time())
        with self._lock:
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
            return expired

    def get_daily_stats(self, now_ts: int | None = None) -> dict[str, Any]:
        ts = now_ts or int(time.time())
        today_str = self.local_date_str(ts)
        row = _row_to_dict(
            self._execute("SELECT * FROM daily_stats WHERE date_local = ?", (today_str,))
        )
        if row:
            return row
        yesterday_str = (
            datetime.fromtimestamp(ts, tz=self.tz) - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        y_row = _row_to_dict(
            self._execute("SELECT streak_days, sessions_completed FROM daily_stats WHERE date_local = ?", (yesterday_str,))
        )
        streak = int(y_row["streak_days"]) if (y_row and int(y_row["sessions_completed"]) > 0) else 0
        return {
            "date_local": today_str,
            "focus_minutes": 0,
            "sessions_completed": 0,
            "streak_days": streak,
            "updated_at": ts,
        }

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
            return int(cur.lastrowid)

    def get_active_alerts(self, min_priority: int = 0, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = now_ts or int(time.time())
        cur = self._execute(
            """
            SELECT * FROM display_alerts
            WHERE dismissed_at IS NULL AND expires_at > ? AND priority >= ?
            ORDER BY priority DESC, created_at DESC, id DESC
            """,
            (ts, min_priority),
        )
        return _rows_to_dicts(cur)

    def dismiss_alert(self, alert_id: int, now_ts: int | None = None) -> bool:
        ts = now_ts or int(time.time())
        cur = self._execute(
            "UPDATE display_alerts SET dismissed_at = ? WHERE id = ? AND dismissed_at IS NULL",
            (ts, alert_id),
            commit=True,
        )
        return cur.rowcount > 0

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

    def get_relevant_calendar_event(
        self, lead_minutes: int = 15, now_ts: int | None = None
    ) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        horizon = ts + max(1, lead_minutes) * 60
        cur = self._execute(
            """
            SELECT * FROM calendar_events
            WHERE end_ts > ? AND start_ts <= ?
            ORDER BY start_ts ASC
            LIMIT 1
            """,
            (ts, horizon),
        )
        return _row_to_dict(cur)

    def get_next_calendar_event(self, now_ts: int | None = None) -> dict[str, Any] | None:
        ts = now_ts or int(time.time())
        cur = self._execute(
            "SELECT * FROM calendar_events WHERE end_ts > ? ORDER BY start_ts ASC LIMIT 1",
            (ts,),
        )
        return _row_to_dict(cur)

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
