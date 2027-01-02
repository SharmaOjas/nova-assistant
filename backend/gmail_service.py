"""Gmail triage, auto-drafting, >48h sent follow-up radar, and Calendar event creation."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any
from zoneinfo import ZoneInfo

from dateutil import parser as dateutil_parser
import httpx

from backend.config import Settings
from backend.db import Database
from backend.llm import (
    analyze_sent_followup,
    extract_job_alerts_with_ai,
    is_security_mail,
    score_incoming_email,
    summarize_inbox_with_ai,
)
from backend.state_machine import clean_oled_text

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def _configured_accounts(settings: Settings) -> list[tuple[str, str]]:
    accounts: list[tuple[str, str]] = []
    if settings.google_client_id and settings.google_client_secret:
        if settings.google_refresh_token:
            accounts.append(("MAIN", settings.google_refresh_token))
        if settings.google_refresh_token_second:
            accounts.append(("SECOND", settings.google_refresh_token_second))
    return accounts


async def _refresh_access_token(
    client: httpx.AsyncClient, settings: Settings, refresh_token: str
) -> str:
    res = await client.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    res.raise_for_status()
    return res.json()["access_token"]


def _headers_map(msg: dict[str, Any]) -> dict[str, str]:
    headers = msg.get("payload", {}).get("headers", [])
    return {h["name"].lower(): h["value"] for h in headers if "name" in h and "value" in h}


def _extract_plain_body(payload: dict[str, Any]) -> str:
    mime = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")
    if body_data and mime in ("text/plain", ""):
        padded = body_data + "=" * (-len(body_data) % 4)
        return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")
    for part in payload.get("parts", []) or []:
        text = _extract_plain_body(part)
        if text:
            return text
    if body_data:
        padded = body_data + "=" * (-len(body_data) % 4)
        return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")
    return ""


async def _create_gmail_draft(
    client: httpx.AsyncClient,
    token: str,
    to_addr: str,
    subject: str,
    thread_id: str,
    message_id_hdr: str,
    reply_body: str,
) -> str | None:
    em = EmailMessage()
    em["To"] = to_addr
    em["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if message_id_hdr:
        em["In-Reply-To"] = message_id_hdr
        em["References"] = message_id_hdr
    em.set_content(reply_body)
    raw = base64.urlsafe_b64encode(em.as_bytes()).decode("ascii")

    res = await client.post(
        f"{GMAIL_BASE}/drafts",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": {"raw": raw, "threadId": thread_id}},
    )
    if res.status_code >= 400:
        return None
    return res.json().get("id")


async def _sync_gmail_via_apps_script(db: Database, settings: Settings, now_ts: int) -> dict[str, Any]:
    """Read Gmail AI digests from deployed nova_gmail.gs Apps Script URLs when OAuth2 is not set."""
    urls = [u.strip() for u in settings.google_calendar_script_url.split(",") if u.strip()]
    if not urls:
        db.record_job_run("gmail_sync", "skipped", "No Gmail OAuth or Apps Script configured", now_ts + 180, now_ts)
        return {"status": "skipped", "processed": 0, "drafts_created": 0}

    labels = ["MAIN", "SECOND"]
    processed = 0
    accounts_meta: list[dict[str, Any]] = []
    fetched: list[tuple[str, dict[str, Any]]] = []
    try:
        # Phase 1: Fetch all configured Apps Script endpoints before mutating existing DB rows
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            for idx, url in enumerate(urls):
                label = labels[idx] if idx < len(labels) else f"ACCT{idx + 1}"
                res = await client.get(url)
                res.raise_for_status()
                fetched.append((label, res.json()))

        acked = set(db.get_setting("security_acks") or [])

        # Phase 2: Prepare & atomically replace per-account rows in one transaction each
        for label, data in fetched:
            unread = int(data.get("unread") or 0)
            ai = data.get("ai") or {}
            ai_items = ai.get("items") or []
            ai_t = int(ai.get("t") or data.get("t") or now_ts)
            accounts_meta.append({
                "account": label,
                "unread": unread,
                "ai_sum": ai.get("sum") or "",
                "latest_from": data.get("from") or "",
                "latest_subj": data.get("subj") or "",
            })

            batch_rows: list[dict[str, Any]] = []
            if ai_items:
                seen_pairs: set[str] = set()
                for k, it in enumerate(ai_items[:5]):
                    who = str(it.get("who") or "Sender").strip()
                    gist = str(it.get("gist") or "").strip()
                    dedupe_pair = f"{who.lower()}:{gist[:36].lower()}"
                    if dedupe_pair in seen_pairs:
                        continue
                    seen_pairs.add(dedupe_pair)
                    sec = is_security_mail(who, gist)
                    ack_sig = f"{label}:{who.lower()}:{gist[:40].lower()}"
                    is_acked = sec and (ack_sig in acked)
                    urgent = (sec and not is_acked) or (k == 0 and not is_acked)
                    score = 3 if is_acked else (10 if sec else (8 if k == 0 else 7))
                    msg_id = f"gs:{label}:{ai_t}:{k}"
                    item_summary = (
                        f"Security alert: verify directly on site — {gist}" + (" (Confirmed by you)" if is_acked else "")
                        if sec
                        else (gist or f"{unread} unread today")
                    )
                    batch_rows.append({
                        "message_id": msg_id,
                        "thread_id": msg_id,
                        "sender": who,
                        "subject": gist[:90] or f"{unread} unread today",
                        "urgency_score": score,
                        "is_high_priority": urgent,
                        "summary": item_summary,
                        "received_at": ai_t,
                    })
                    if sec and not is_acked:
                        sec_key = f"gs_sec:{label}:{ai_t}:{k}"
                        if db.mark_event_processed(sec_key, "gmail_security", sec_key, ttl_seconds=86400, now_ts=now_ts):
                            db.enqueue_alert(
                                dedupe_key=sec_key,
                                kind="security",
                                priority=93,
                                mode="alert",
                                mood="surprised",
                                icon="mail_urgent",
                                title=clean_oled_text(f"SECURITY: {who}".upper()),
                                subtitle="CHECK PW RESET/OTP",
                                ttl_seconds=22,
                                now_ts=now_ts,
                            )
                db.replace_apps_script_mail_batch(label, batch_rows, now_ts=now_ts)
                processed += len(batch_rows)

                alert = ai.get("alert")
                if isinstance(alert, dict) and alert.get("who"):
                    dedupe = f"gs_alert:{label}:{ai_t}"
                    if db.mark_event_processed(dedupe, "gmail_script", dedupe, ttl_seconds=86400, now_ts=now_ts):
                        db.enqueue_alert(
                            dedupe_key=dedupe,
                            kind="mail",
                            priority=88,
                            mode="alert",
                            mood="surprised",
                            icon="mail_urgent",
                            title=clean_oled_text(f"{label}: {alert['who']}".upper()),
                            subtitle=clean_oled_text(str(alert.get("gist") or "NEW IMPORTANT MAIL").upper()),
                            ttl_seconds=18,
                            now_ts=now_ts,
                        )
            elif unread > 0:
                msg_t = int(data.get("t") or now_ts)
                from_str = str(data.get("from") or label)
                subj_str = str(data.get("subj") or f"{unread} unread today")
                sec = is_security_mail(from_str, subj_str, str(ai.get("sum") or ""))
                ack_sig = f"{label}:{from_str.lower()}:{subj_str[:40].lower()}"
                is_acked = sec and (ack_sig in acked)
                msg_id = f"gs:{label}:{msg_t}"
                batch_rows.append({
                    "message_id": msg_id,
                    "thread_id": msg_id,
                    "sender": from_str,
                    "subject": subj_str,
                    "urgency_score": 3 if is_acked else (10 if sec else 5),
                    "is_high_priority": sec and not is_acked,
                    "summary": (
                        f"Security alert: verify directly on site — {subj_str}" + (" (Confirmed by you)" if is_acked else "")
                        if sec
                        else subj_str
                    ),
                    "received_at": msg_t,
                })
                db.replace_apps_script_mail_batch(label, batch_rows, now_ts=now_ts)
                processed += 1
            else:
                # 0 unread reported cleanly by Apps Script -> clear stale rows atomically
                db.replace_apps_script_mail_batch(label, [], now_ts=now_ts)

        recent_mails = db.list_mail_items(limit=8)
        mail_ai = await summarize_inbox_with_ai(accounts_meta, recent_mails, settings)
        mail_ai["updated_at"] = now_ts
        db.set_setting("mail_ai_digest", mail_ai, now_ts)
        job_alerts = await extract_job_alerts_with_ai(recent_mails, settings)
        db.set_setting("job_alerts", {"items": job_alerts, "updated_at": now_ts}, now_ts)
        db.record_job_run("gmail_sync", "ok", None, now_ts + settings.gmail_sync_interval_minutes * 60, now_ts)
        return {"status": "ok", "source": "apps_script", "processed": processed, "drafts_created": 0, "mail_ai": mail_ai}
    except Exception as exc:
        db.record_job_run("gmail_sync", "error", str(exc), now_ts + settings.gmail_sync_interval_minutes * 60, now_ts)
        return {"status": "error", "error": str(exc)}


async def sync_gmail_triage(db: Database, settings: Settings) -> dict[str, Any]:
    now_ts = int(time.time())
    accounts = _configured_accounts(settings)
    if not accounts:
        return await _sync_gmail_via_apps_script(db, settings, now_ts)

    processed = 0
    drafts_created = 0
    latest_draft_msg: str | None = None

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for label, refresh_tok in accounts:
                token = await _refresh_access_token(client, settings, refresh_tok)
                hdr = {"Authorization": f"Bearer {token}"}
                list_res = await client.get(
                    f"{GMAIL_BASE}/messages",
                    headers=hdr,
                    params={"q": "in:inbox is:unread newer_than:1d", "maxResults": 10},
                )
                list_res.raise_for_status()
                for ref in list_res.json().get("messages", []):
                    msg_id = ref["id"]
                    dedupe = f"gmail_triage:{label}:{msg_id}"
                    if db.is_event_processed(dedupe):
                        continue

                    m_res = await client.get(
                        f"{GMAIL_BASE}/messages/{msg_id}",
                        headers=hdr,
                        params={"format": "full"},
                    )
                    m_res.raise_for_status()
                    msg = m_res.json()
                    hmap = _headers_map(msg)
                    sender = hmap.get("from", "Unknown")
                    subject = hmap.get("subject", "(no subject)")
                    msg_id_hdr = hmap.get("message-id", "")
                    body = _extract_plain_body(msg.get("payload", {})) or msg.get("snippet", "")
                    rec_ts = int(msg.get("internalDate", now_ts * 1000)) // 1000

                    triaged = await score_incoming_email(sender, subject, body, settings)
                    draft_id = None
                    draft_status = "none"
                    if triaged["needs_reply"] and triaged["draft_reply"] and triaged["urgency_score"] >= 6:
                        draft_id = await _create_gmail_draft(
                            client,
                            token,
                            sender,
                            subject,
                            msg.get("threadId", ""),
                            msg_id_hdr,
                            triaged["draft_reply"],
                        )
                        if draft_id:
                            draft_status = "ready"
                            drafts_created += 1
                            latest_draft_msg = msg_id

                    db.upsert_mail_item(
                        message_id=msg_id,
                        thread_id=msg.get("threadId", msg_id),
                        account_label=label,
                        sender=sender,
                        subject=subject,
                        urgency_score=triaged["urgency_score"],
                        is_high_priority=triaged["is_high_priority"],
                        summary=triaged["summary"],
                        draft_id=draft_id,
                        draft_body=triaged["draft_reply"],
                        draft_status=draft_status,
                        received_at=rec_ts,
                        now_ts=now_ts,
                    )
                    db.mark_event_processed(dedupe, "gmail", msg_id, ttl_seconds=7 * 86400, now_ts=now_ts)
                    processed += 1

                    if triaged["is_high_priority"]:
                        db.enqueue_alert(
                            dedupe_key=f"mail_alert:{msg_id}",
                            kind="mail",
                            priority=88,
                            mode="alert",
                            mood="surprised",
                            icon="mail_urgent",
                            title=triaged["short_title"],
                            subtitle=triaged["short_subtitle"],
                            ttl_seconds=18,
                            now_ts=now_ts,
                        )

        if drafts_created > 0 and latest_draft_msg:
            ready_total = db.count_ready_drafts()
            db.enqueue_alert(
                dedupe_key=f"drafts_ready:{latest_draft_msg}",
                kind="drafts",
                priority=82,
                mode="alert",
                mood="happy",
                icon="drafts",
                title=clean_oled_text(f"{ready_total} DRAFTS READY"),
                subtitle="CHECK GMAIL DRAFTS",
                ttl_seconds=15,
                now_ts=now_ts,
            )

        db.record_job_run("gmail_sync", "ok", None, now_ts + settings.gmail_sync_interval_minutes * 60, now_ts)
        return {"status": "ok", "processed": processed, "drafts_created": drafts_created}
    except Exception as exc:
        db.record_job_run("gmail_sync", "error", str(exc), now_ts + settings.gmail_sync_interval_minutes * 60, now_ts)
        return {"status": "error", "error": str(exc)}


async def scan_sent_followups(db: Database, settings: Settings) -> dict[str, Any]:
    now_ts = int(time.time())
    accounts = _configured_accounts(settings)
    if not accounts:
        db.record_job_run("followup_scan", "skipped", "No Gmail OAuth accounts configured", now_ts + 86400, now_ts)
        return {"status": "skipped", "flagged": 0}

    min_age_sec = max(1, settings.followup_hours) * 3600
    flagged = 0

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for label, refresh_tok in accounts:
                token = await _refresh_access_token(client, settings, refresh_tok)
                hdr = {"Authorization": f"Bearer {token}"}
                list_res = await client.get(
                    f"{GMAIL_BASE}/messages",
                    headers=hdr,
                    params={"q": "in:sent newer_than:14d", "maxResults": 20},
                )
                list_res.raise_for_status()
                seen_threads: set[str] = set()
                for ref in list_res.json().get("messages", []):
                    tid = ref.get("threadId")
                    if not tid or tid in seen_threads:
                        continue
                    seen_threads.add(tid)

                    t_res = await client.get(f"{GMAIL_BASE}/threads/{tid}", headers=hdr, params={"format": "full"})
                    t_res.raise_for_status()
                    msgs = [m for m in t_res.json().get("messages", []) if "DRAFT" not in m.get("labelIds", [])]
                    if not msgs:
                        continue
                    last_msg = msgs[-1]
                    if "SENT" not in last_msg.get("labelIds", []):
                        # Someone already replied; resolve any prior open follow-up
                        db.resolve_follow_up(tid, status="resolved", now_ts=now_ts)
                        continue

                    sent_ts = int(last_msg.get("internalDate", now_ts * 1000)) // 1000
                    age_sec = now_ts - sent_ts
                    if age_sec < min_age_sec:
                        continue

                    last_id = last_msg["id"]
                    dedupe = f"followup:{tid}:{last_id}"
                    if db.is_event_processed(dedupe):
                        continue

                    hmap = _headers_map(last_msg)
                    recipient = hmap.get("to", "Unknown")
                    if "noreply" in recipient.lower() or "no-reply" in recipient.lower():
                        db.mark_event_processed(dedupe, "followup", tid, ttl_seconds=14 * 86400, now_ts=now_ts)
                        continue

                    subject = hmap.get("subject", "(no subject)")
                    body = _extract_plain_body(last_msg.get("payload", {})) or last_msg.get("snippet", "")
                    analysis = await analyze_sent_followup(recipient, subject, body, age_sec / 3600.0, settings)
                    db.mark_event_processed(dedupe, "followup", tid, ttl_seconds=14 * 86400, now_ts=now_ts)
                    if analysis["awaiting_reply"]:
                        db.upsert_follow_up(
                            thread_id=tid,
                            account_label=label,
                            recipient=recipient,
                            subject=subject,
                            sent_at=sent_ts,
                            reason=analysis["reason"],
                            suggested_nudge=analysis["suggested_nudge"],
                            status="open",
                            now_ts=now_ts,
                        )
                        flagged += 1

        db.record_job_run("followup_scan", "ok", None, now_ts + 86400, now_ts)
        return {"status": "ok", "flagged": flagged}
    except Exception as exc:
        db.record_job_run("followup_scan", "error", str(exc), now_ts + 86400, now_ts)
        return {"status": "error", "error": str(exc)}


async def create_google_calendar_event(
    db: Database,
    settings: Settings,
    title: str,
    start_iso: str,
    duration_minutes: int = 30,
    location: str = "",
) -> dict[str, Any]:
    try:
        dt_start = datetime.fromisoformat(start_iso)
    except ValueError:
        dt_start = dateutil_parser.parse(start_iso)
    if dt_start.tzinfo is None:
        dt_start = dt_start.replace(tzinfo=ZoneInfo(settings.timezone))
    dur = max(5, min(480, int(duration_minutes)))
    dt_end = dt_start + timedelta(minutes=dur)
    start_ts = int(dt_start.timestamp())
    end_ts = int(dt_end.timestamp())
    event_id = f"cap:{start_ts}:{clean_oled_text(title, 10)}"

    synced_remote = False
    if settings.google_client_id and settings.google_client_secret and settings.google_refresh_token:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token = await _refresh_access_token(client, settings, settings.google_refresh_token)
            cal_id = settings.google_calendar_id or "primary"
            res = await client.post(
                f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "summary": title,
                    "location": location,
                    "start": {"dateTime": dt_start.isoformat()},
                    "end": {"dateTime": dt_end.isoformat()},
                },
            )
            if res.status_code < 400:
                event_id = res.json().get("id", event_id)
                synced_remote = True

    db.upsert_calendar_event(
        event_id=event_id,
        title=title,
        start_ts=start_ts,
        end_ts=end_ts,
        location=location,
    )
    return {"event_id": event_id, "start_ts": start_ts, "end_ts": end_ts, "synced_remote": synced_remote}
