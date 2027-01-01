"""Cloud Flight Radar service (fetches nearby flights on Render so ESP32 saves TLS heap)."""

from __future__ import annotations

import math
import time
from typing import Any

import httpx

from backend.config import Settings
from backend.db import Database


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


async def fetch_nearby_flights(db: Database, settings: Settings, force: bool = False) -> dict[str, Any]:
    now_ts = int(time.time())
    cached = db.get_setting("latest_radar")
    if not force and isinstance(cached, dict) and (now_ts - int(cached.get("updated_at", 0))) < 20:
        return cached

    lat, lon = settings.home_lat, settings.home_lon
    planes: list[dict[str, Any]] = []
    source = "none"

    try:
        headers = {"User-Agent": "NovaAssistant/1.0"}
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            # Try OpenSky first (strong coverage across India / Mumbai)
            try:
                d_lat = 0.35
                d_lon = 0.35
                res = await client.get(
                    "https://opensky-network.org/api/states/all",
                    params={
                        "lamin": round(lat - d_lat, 3),
                        "lomin": round(lon - d_lon, 3),
                        "lamax": round(lat + d_lat, 3),
                        "lomax": round(lon + d_lon, 3),
                    },
                )
                if res.status_code == 200:
                    for s in res.json().get("states") or []:
                        if len(s) < 12 or s[8] or s[7] is None or s[5] is None or s[6] is None:
                            continue
                        call = str(s[1] or "UNKNOWN").strip()
                        planes.append({
                            "call": call or "UNKNOWN",
                            "alt_ft": int(round(float(s[7]) * 3.28084)),
                            "rate_fpm": int(round(float(s[11]) * 196.85)) if s[11] is not None else 0,
                            "type": "?",
                            "km": round(_haversine_km(lat, lon, float(s[6]), float(s[5])), 1),
                        })
                    if planes:
                        source = "opensky"
            except Exception:
                pass

            # Fall back to adsb.fi (~1 req/s, zero daily cap, includes aircraft type)
            if not planes:
                res = await client.get(f"https://opendata.adsb.fi/api/v2/lat/{lat:.4f}/lon/{lon:.4f}/dist/60")
                if res.status_code == 200:
                    for a in res.json().get("aircraft", []):
                        alt = a.get("alt_baro")
                        plat, plon = a.get("lat"), a.get("lon")
                        if not isinstance(alt, (int, float)) or plat is None or plon is None:
                            continue
                        call = str(a.get("flight") or "UNKNOWN").strip()
                        planes.append({
                            "call": call or "UNKNOWN",
                            "alt_ft": int(round(alt)),
                            "rate_fpm": int(round(a.get("baro_rate") or 0)),
                            "type": str(a.get("t") or "?"),
                            "km": round(_haversine_km(lat, lon, float(plat), float(plon)), 1),
                        })
                    if planes:
                        source = "adsb.fi"

            # Final fallback: adsb.lol regional traffic
            if not planes:
                res = await client.get(f"https://api.adsb.lol/v2/lat/{lat:.4f}/lon/{lon:.4f}/dist/80")
                if res.status_code == 200:
                    for a in res.json().get("ac", []):
                        alt = a.get("alt_baro")
                        plat, plon = a.get("lat"), a.get("lon")
                        if not isinstance(alt, (int, float)) or plat is None or plon is None:
                            continue
                        call = str(a.get("flight") or "UNKNOWN").strip()
                        planes.append({
                            "call": call or "UNKNOWN",
                            "alt_ft": int(round(alt)),
                            "rate_fpm": int(round(a.get("baro_rate") or 0)),
                            "type": str(a.get("t") or "?"),
                            "km": round(_haversine_km(lat, lon, float(plat), float(plon)), 1),
                        })
                    if planes:
                        source = "adsb.lol"
    except Exception:
        pass

    planes.sort(key=lambda p: p["km"])
    payload = {"source": source, "planes": planes[:10], "updated_at": now_ts}
    db.set_setting("latest_radar", payload, now_ts)
    return payload
