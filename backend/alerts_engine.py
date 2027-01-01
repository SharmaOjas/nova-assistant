"""Phase 3 modular background alert engine: stock signals, leave-now traffic, rain & night sky."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from backend.config import Settings
from backend.db import Database
from backend.state_machine import clean_oled_text


def compute_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    recent = deltas[-period:]
    gains = sum(d for d in recent if d > 0) / period
    losses = sum(-d for d in recent if d < 0) / period
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return 100.0 - (100.0 / (1.0 + rs))


def compute_sma(closes: list[float], period: int = 20) -> float | None:
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


def _is_market_open(settings: Settings, now_ts: int) -> bool:
    tz = ZoneInfo(settings.market_tz)
    dt = datetime.fromtimestamp(now_ts, tz=tz)
    if dt.weekday() >= 5:
        return False
    hhmm = dt.strftime("%H:%M")
    return settings.market_open_hhmm <= hhmm <= settings.market_close_hhmm


def _emit_signal(
    db: Database,
    dedupe_key: str,
    category: str,
    priority: int,
    mood: str,
    icon: str,
    oled_title: str,
    oled_subtitle: str,
    web_title: str,
    web_detail: str,
    ttl_seconds: int = 18,
    dedupe_ttl: int = 86400,
    now_ts: int | None = None,
) -> bool:
    ts = now_ts or int(time.time())
    is_new = db.mark_event_processed(
        dedupe_key=dedupe_key,
        source=category,
        external_id=dedupe_key,
        payload={"title": web_title, "detail": web_detail},
        ttl_seconds=dedupe_ttl,
        now_ts=ts,
    )
    if not is_new:
        return False
    db.log_signal(dedupe_key, category, web_title, web_detail, now_ts=ts)
    db.enqueue_alert(
        dedupe_key=dedupe_key,
        kind=category,
        priority=priority,
        mode="alert",
        mood=mood,
        icon=icon,
        title=clean_oled_text(oled_title),
        subtitle=clean_oled_text(oled_subtitle),
        ttl_seconds=ttl_seconds,
        now_ts=ts,
    )
    return True


async def run_stock_alerts(
    db: Database, settings: Settings, now_ts: int | None = None, force_market_open: bool = False
) -> dict[str, Any]:
    ts = now_ts or int(time.time())
    symbols = [s.strip() for s in settings.stock_watchlist.split(",") if s.strip()]
    if not symbols:
        db.record_job_run("stock_signals", "skipped", "No STOCK_WATCHLIST configured", ts + 300, ts)
        return {"status": "skipped", "alerts": 0}

    market_tz = ZoneInfo(settings.market_tz)
    market_open = force_market_open or _is_market_open(settings, ts)
    date_str = datetime.fromtimestamp(ts, tz=market_tz).strftime("%Y-%m-%d")
    baseline_date = str(db.get_setting("stock_baseline_date", settings.stock_baseline_date) or "2026-12-29").strip()[:10]
    alerts_emitted = 0
    quotes: list[dict[str, Any]] = []

    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": "Mozilla/5.0 (compatible; NovaAssistant/1.0)"},
        ) as client:
            for sym in symbols:
                res = await client.get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                    params={"range": "2mo", "interval": "1d"},
                )
                if res.status_code >= 400:
                    continue
                result = (res.json().get("chart", {}).get("result") or [None])[0]
                if not result:
                    continue
                meta = result.get("meta", {})
                timestamps = result.get("timestamp") or []
                raw_closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
                dated_closes: list[tuple[str, float]] = []
                for idx_c, c in enumerate(raw_closes):
                    if c is None:
                        continue
                    d_str = (
                        datetime.fromtimestamp(int(timestamps[idx_c]), tz=market_tz).strftime("%Y-%m-%d")
                        if idx_c < len(timestamps)
                        else ""
                    )
                    dated_closes.append((d_str, float(c)))
                closes = [c for _, c in dated_closes]
                if len(closes) < 2:
                    continue
                price = float(meta.get("regularMarketPrice") or closes[-1])
                # NOTE: meta["chartPreviousClose"] is the start of the 2mo window, NOT yesterday's close!
                prev_close = float(meta.get("previousClose") or closes[-2])
                pct = float(meta["regularMarketChangePercent"]) if meta.get("regularMarketChangePercent") is not None else (
                    ((price - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
                )
                if meta.get("previousClose") is None and abs(pct) > 0 and meta.get("regularMarketChangePercent") is not None:
                    prev_close = price / (1.0 + pct / 100.0)
                prev_diff = price - prev_close

                # Baseline close (e.g. 2026-12-29): exact match or latest trading bar on/before baseline_date
                base_price: float | None = None
                base_date_actual = baseline_date
                for d_str, c_val in dated_closes:
                    if d_str and d_str <= baseline_date:
                        base_price = c_val
                        base_date_actual = d_str
                base_diff = (price - base_price) if base_price else None
                base_pct = ((base_diff / base_price) * 100.0) if (base_price and base_price > 0 and base_diff is not None) else None

                rsi = compute_rsi(closes[:-1] + [price], period=14)
                short_sym = sym.split(".")[0].upper()[:8]
                quotes.append({
                    "symbol": sym,
                    "short": short_sym,
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "prev_diff": round(prev_diff, 2),
                    "pct": round(pct, 2),
                    "base_date": base_date_actual,
                    "base_price": round(base_price, 2) if base_price is not None else None,
                    "base_diff": round(base_diff, 2) if base_diff is not None else None,
                    "base_pct": round(base_pct, 2) if base_pct is not None else None,
                    "rsi": round(rsi, 1) if rsi is not None else None,
                })

                if not market_open:
                    continue

                if prev_close > 0 and abs(pct) >= settings.stock_move_pct_threshold:
                    emitted = _emit_signal(
                        db=db,
                        dedupe_key=f"stock:{sym}:move:{date_str}",
                        category="stock",
                        priority=84,
                        mood="surprised",
                        icon="stock",
                        oled_title=f"{short_sym} {pct:+.1f}%",
                        oled_subtitle=f"PRICE {price:.2f}",
                        web_title=f"{sym} {pct:+.2f}%",
                        web_detail=f"Price {price:.2f} vs prev close {prev_close:.2f}",
                        ttl_seconds=18,
                        now_ts=ts,
                    )
                    if emitted:
                        alerts_emitted += 1

                if rsi is not None and (rsi <= settings.stock_rsi_low or rsi >= settings.stock_rsi_high):
                    state_tag = "OVERSOLD" if rsi <= settings.stock_rsi_low else "OVERBOUGHT"
                    emitted = _emit_signal(
                        db=db,
                        dedupe_key=f"stock:{sym}:rsi:{state_tag.lower()}:{date_str}",
                        category="stock",
                        priority=83,
                        mood="surprised",
                        icon="stock",
                        oled_title=f"{short_sym} RSI {int(round(rsi))}",
                        oled_subtitle=f"{state_tag} SIGNAL",
                        web_title=f"{sym} RSI {rsi:.1f} ({state_tag})",
                        web_detail=f"14-day RSI crossed threshold at price {price:.2f}",
                        ttl_seconds=18,
                        now_ts=ts,
                    )
                    if emitted:
                        alerts_emitted += 1

                if len(closes) >= 21:
                    prev_sma = compute_sma(closes[:-1], period=20)
                    curr_sma = compute_sma(closes[:-1] + [price], period=20)
                    if prev_sma and curr_sma:
                        crossed_up = closes[-2] <= prev_sma and price > curr_sma
                        crossed_dn = closes[-2] >= prev_sma and price < curr_sma
                        if crossed_up or crossed_dn:
                            direction = "ABOVE" if crossed_up else "BELOW"
                            emitted = _emit_signal(
                                db=db,
                                dedupe_key=f"stock:{sym}:sma20:{direction.lower()}:{date_str}",
                                category="stock",
                                priority=82,
                                mood="happy" if crossed_up else "tired",
                                icon="stock",
                                oled_title=f"{short_sym} SMA20",
                                oled_subtitle=f"{direction} 20D SMA",
                                web_title=f"{sym} crossed {direction.lower()} 20-SMA",
                                web_detail=f"Price {price:.2f} vs 20-day SMA {curr_sma:.2f}",
                                ttl_seconds=18,
                                now_ts=ts,
                            )
                            if emitted:
                                alerts_emitted += 1

        if quotes:
            db.set_setting("stock_quotes", {"quotes": quotes, "updated_at": ts}, now_ts=ts)
        status = "ok" if market_open else "market_closed"
        db.record_job_run("stock_signals", status, None if market_open else "Market closed", ts + 300, ts)
        return {"status": status, "alerts": alerts_emitted, "quotes": quotes}
    except Exception as exc:
        db.record_job_run("stock_signals", "error", str(exc), ts + 300, ts)
        return {"status": "error", "error": str(exc)}


async def _estimate_travel_minutes(
    client: httpx.AsyncClient, settings: Settings, destination: str
) -> tuple[int, str]:
    if not settings.google_maps_api_key:
        return max(5, settings.default_travel_minutes), "estimated"

    res = await client.get(
        "https://maps.googleapis.com/maps/api/distancematrix/json",
        params={
            "origins": f"{settings.home_lat},{settings.home_lon}",
            "destinations": destination,
            "departure_time": "now",
            "key": settings.google_maps_api_key,
        },
    )
    res.raise_for_status()
    data = res.json()
    elem = (data.get("rows") or [{}])[0].get("elements", [{}])[0]
    if elem.get("status") != "OK":
        return max(5, settings.default_travel_minutes), "fallback"
    dur = elem.get("duration_in_traffic") or elem.get("duration") or {}
    mins = max(1, int(round(int(dur.get("value", 1500)) / 60)))
    return mins, "live_traffic"


async def run_traffic_alerts(db: Database, settings: Settings, now_ts: int | None = None) -> dict[str, Any]:
    ts = now_ts or int(time.time())
    cur = db._execute(
        """
        SELECT * FROM calendar_events
        WHERE start_ts > ? AND start_ts <= ? AND location != ''
        ORDER BY start_ts ASC
        """,
        (ts, ts + 5400),
    )
    cols = [c[0] for c in cur.description] if cur.description else []
    events = [dict(zip(cols, r)) for r in cur.fetchall()]
    if not events:
        db.record_job_run("traffic_alerts", "ok", None, ts + 120, ts)
        return {"status": "ok", "alerts": 0}

    alerts_emitted = 0
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for ev in events:
                travel_min, mode_src = await _estimate_travel_minutes(client, settings, ev["location"])
                leave_at = int(ev["start_ts"]) - (travel_min + 5) * 60
                if ts >= leave_at:
                    emitted = _emit_signal(
                        db=db,
                        dedupe_key=f"leave_now:{ev['event_id']}:{ev['start_ts']}",
                        category="traffic",
                        priority=92,
                        mood="surprised",
                        icon="calendar",
                        oled_title="LEAVE NOW",
                        oled_subtitle=f"{travel_min}M {ev['title']}",
                        web_title=f"Leave now for {ev['title']}",
                        web_detail=f"{travel_min} min ({mode_src}) to {ev['location']}",
                        ttl_seconds=20,
                        now_ts=ts,
                    )
                    if emitted:
                        alerts_emitted += 1
        db.record_job_run("traffic_alerts", "ok", None, ts + 120, ts)
        return {"status": "ok", "alerts": alerts_emitted}
    except Exception as exc:
        db.record_job_run("traffic_alerts", "error", str(exc), ts + 120, ts)
        return {"status": "error", "error": str(exc)}


async def _fetch_weather_snapshot(settings: Settings, local_hour: int) -> dict[str, Any]:
    """Fetch weather from Open-Meteo, falling back automatically to wttr.in on 429/errors."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            res = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": settings.home_lat,
                    "longitude": settings.home_lon,
                    "current": "temperature_2m,weather_code",
                    "hourly": "precipitation_probability,precipitation,cloud_cover,visibility",
                    "forecast_days": 1,
                    "timezone": settings.timezone,
                },
            )
            res.raise_for_status()
            data = res.json()
            hourly = data.get("hourly", {})
            probs = hourly.get("precipitation_probability") or []
            precips = hourly.get("precipitation") or []
            clouds = hourly.get("cloud_cover") or []
            vis_list = hourly.get("visibility") or []
            if local_hour < len(probs):
                w_probs = [float(p or 0) for p in probs[local_hour : min(len(probs), local_hour + 2)]]
                w_prec = [float(p or 0) for p in precips[local_hour : min(len(precips), local_hour + 2)]]
                max_prob = max(w_probs) if w_probs else 0.0
                max_prec = max(w_prec) if w_prec else 0.0
                curr_cloud = float(clouds[local_hour] or 100) if local_hour < len(clouds) else 100.0
                curr_vis_km = float(vis_list[local_hour] or 0) / 1000.0 if local_hour < len(vis_list) else 0.0
                temp_c = data.get("current", {}).get("temperature_2m")
                return {
                    "temp_c": round(float(temp_c)) if temp_c is not None else None,
                    "condition": "Rain" if max_prob >= 60 else ("Clear" if curr_cloud <= 20 else "Cloudy"),
                    "rain_prob_2h": int(round(max_prob)),
                    "rain_mm_2h": round(max_prec, 2),
                    "cloud_cover": int(round(curr_cloud)),
                    "visibility_km": round(curr_vis_km, 1),
                    "source": "open-meteo",
                }
        except Exception:
            pass

        # Fallback: wttr.in (avoids Render shared-IP 429 limits on Open-Meteo)
        wres = await client.get(f"https://wttr.in/{settings.home_lat:.4f},{settings.home_lon:.4f}?format=j1")
        wres.raise_for_status()
        wdata = wres.json()
        curr = (wdata.get("current_condition") or [{}])[0]
        hourly_list = ((wdata.get("weather") or [{}])[0].get("hourly") or [])
        slot = min(len(hourly_list) - 1, local_hour // 3) if hourly_list else -1
        h_item = hourly_list[slot] if slot >= 0 else {}
        prob = float(h_item.get("chanceofrain") or 0)
        prec = float(h_item.get("precipMM") or curr.get("precipMM") or 0)
        cloud = float(curr.get("cloudcover") or h_item.get("cloudcover") or 0)
        vis_km = float(curr.get("visibility") or 10)
        temp_c = curr.get("temp_C")
        desc = ((curr.get("weatherDesc") or [{}])[0].get("value") or "Clear").strip()
        return {
            "temp_c": int(round(float(temp_c))) if temp_c is not None else None,
            "condition": desc[:20],
            "rain_prob_2h": int(round(prob)),
            "rain_mm_2h": round(prec, 2),
            "cloud_cover": int(round(cloud)),
            "visibility_km": round(vis_km, 1),
            "source": "wttr.in",
        }


async def run_weather_alerts(db: Database, settings: Settings, now_ts: int | None = None) -> dict[str, Any]:
    ts = now_ts or int(time.time())
    tz = ZoneInfo(settings.timezone)
    local_dt = datetime.fromtimestamp(ts, tz=tz)
    date_str = local_dt.strftime("%Y-%m-%d")
    local_hour = local_dt.hour

    try:
        snap = await _fetch_weather_snapshot(settings, local_hour)
        snap["updated_at"] = ts
        db.set_setting("latest_weather", snap, now_ts=ts)

        max_prob = float(snap["rain_prob_2h"])
        max_prec = float(snap["rain_mm_2h"])
        curr_cloud = float(snap["cloud_cover"])
        curr_vis_km = float(snap["visibility_km"])
        alerts_emitted = 0

        if max_prob >= 60 or max_prec >= 0.5:
            emitted = _emit_signal(
                db=db,
                dedupe_key=f"rain:{date_str}:{local_hour // 3}",
                category="weather",
                priority=86,
                mood="surprised",
                icon="rain",
                oled_title="RAIN ALERT",
                oled_subtitle=f"{int(round(max_prob))}% NEXT 2H",
                web_title=f"Rain expected ({int(round(max_prob))}%)",
                web_detail=f"Up to {max_prec:.1f} mm/h expected in the next 2 hours.",
                ttl_seconds=18,
                dedupe_ttl=3 * 3600,
                now_ts=ts,
            )
            if emitted:
                alerts_emitted += 1

        if 19 <= local_hour <= 23 and curr_cloud <= 20 and curr_vis_km >= 10.0:
            emitted = _emit_signal(
                db=db,
                dedupe_key=f"sky:{date_str}",
                category="weather",
                priority=52,
                mood="happy",
                icon="moon",
                oled_title="CLEAR NIGHT SKY",
                oled_subtitle="GOOD STARGAZING",
                web_title="Clear Night Sky Tonight",
                web_detail=f"Cloud cover {int(round(curr_cloud))}%, visibility {curr_vis_km:.1f} km.",
                ttl_seconds=18,
                dedupe_ttl=12 * 3600,
                now_ts=ts,
            )
            if emitted:
                alerts_emitted += 1

        db.record_job_run("weather_alerts", "ok", None, ts + 900, ts)
        return {"status": "ok", "alerts": alerts_emitted, "weather": snap}
    except Exception as exc:
        db.record_job_run("weather_alerts", "error", str(exc), ts + 900, ts)
        return {"status": "error", "error": str(exc)}
