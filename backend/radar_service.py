"""Cloud Flight Radar service for CSMIA (VABB) crossed runways + Home + approaching planes."""

from __future__ import annotations

import math
import time
from typing import Any

import httpx

from backend.config import Settings
from backend.db import Database

# Official AIP India WGS-84 threshold coordinates for Mumbai CSMIA (VABB)
VABB_RWY_09 = (19.08846, 72.84925)
VABB_RWY_27 = (19.08883, 72.87608)
VABB_RWY_14 = (19.09601, 72.85992)
VABB_RWY_32 = (19.08172, 72.87543)
VABB_CENTER = (19.0887, 72.8677)

_HEX_TYPE_CACHE: dict[str, str] = {}

AIRCRAFT_NAMES = {
    "A19N": "A319neo", "A318": "A318", "A319": "A319", "A320": "A320",
    "A20N": "A320", "A321": "A321", "A21N": "A321",
    "A332": "A330", "A333": "A330", "A338": "A330", "A339": "A330",
    "A359": "A350", "A35K": "A350", "A388": "A380",
    "B737": "B737", "B738": "B737", "B739": "B737", "B38M": "B737", "B39M": "B737",
    "B744": "B747", "B748": "B747", "B752": "B757", "B763": "B767",
    "B772": "B777", "B77L": "B777", "B77W": "B777", "B773": "B777",
    "B788": "B787", "B789": "B787", "B78X": "B787",
    "AT72": "ATR72", "AT75": "ATR72", "AT76": "ATR72", "DH8D": "Q400",
    "E170": "E170", "E175": "E175", "E190": "E190", "E195": "E195",
}


def human_aircraft(code: str) -> str:
    c = (code or "").strip().upper()
    if not c or c == "?":
        return "PLANE"
    return AIRCRAFT_NAMES.get(c, c[:6])


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _cardinal(deg: float) -> str:
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    return dirs[int((deg + 22.5) // 45) % 8]


def _vertical_label(rate_fpm: int) -> str:
    if rate_fpm <= -220:
        return "DESCENDING"
    if rate_fpm >= 220:
        return "CLIMBING"
    return "CRUISING"


def _approach_hint(lat: float, lon: float, hdg: float, rate_fpm: int, route: str = "", oled: bool = False) -> str:
    brg_from_apt = _bearing_deg(VABB_CENTER[0], VABB_CENTER[1], lat, lon)
    brg_to_apt = (brg_from_apt + 180.0) % 360.0
    diff = abs((hdg - brg_to_apt + 180.0) % 360.0 - 180.0)
    pos_card = _cardinal(brg_from_apt)
    hdg_card = _cardinal(hdg)
    prefix = f"{route} · " if (route and not oled) else (f"{route} " if route else "")
    if rate_fpm <= -220 and diff <= 65:
        return f"{prefix}APPR FROM {pos_card}" if oled else f"{prefix}Approaching from {pos_card}"
    if rate_fpm >= 220:
        return f"{prefix}CLIMB TO {hdg_card}" if oled else f"{prefix}Heading {hdg_card} · Climbing ({pos_card} of you)"
    if rate_fpm <= -220:
        return f"{prefix}DESC {pos_card} OF YOU" if oled else f"{prefix}Heading {hdg_card} · Descending ({pos_card} of you)"
    return f"HDG {hdg_card} ({pos_card} OF YOU)" if oled else f"{prefix}Heading {hdg_card} · {pos_card} of you"


def _build_oled_map(
    home_lat: float, home_lon: float, planes: list[dict[str, Any]]
) -> dict[str, Any]:
    """Project Home, CSMIA crossed runways, and nearest planes onto a 128x46 OLED frame."""
    lats = [home_lat, VABB_RWY_09[0], VABB_RWY_27[0], VABB_RWY_14[0], VABB_RWY_32[0]]
    lons = [home_lon, VABB_RWY_09[1], VABB_RWY_27[1], VABB_RWY_14[1], VABB_RWY_32[1]]
    pts = [p for p in planes[:4] if p.get("lat") is not None and p.get("lon") is not None]
    for p in pts:
        lats.append(float(p["lat"]))
        lons.append(float(p["lon"]))

    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)

    # Guarantee minimum local window (~14km N-S x ~25km E-W) so crossed runways + Home are clear
    c_lat = (min_lat + max_lat) / 2.0
    c_lon = (min_lon + max_lon) / 2.0
    lat_span = max(0.11, (max_lat - min_lat) * 1.25)
    lon_span = max(0.24, (max_lon - min_lon) * 1.25)

    # Keep physical aspect ratio aligned with 122px x 42px canvas
    cos_lat = math.cos(math.radians(c_lat))
    target_ratio = 122.0 / 42.0  # km_x / km_y
    cur_ratio = (lon_span * cos_lat) / lat_span
    if cur_ratio < target_ratio:
        lon_span = (lat_span * target_ratio) / max(0.2, cos_lat)
    else:
        lat_span = (lon_span * cos_lat) / target_ratio

    lat0, lat1 = c_lat - lat_span / 2.0, c_lat + lat_span / 2.0
    lon0, lon1 = c_lon - lon_span / 2.0, c_lon + lon_span / 2.0

    def proj(la: float, lo: float) -> tuple[int, int]:
        x = int(round(3 + ((lo - lon0) / max(1e-6, lon1 - lon0)) * 121))
        y = int(round(3 + ((lat1 - la) / max(1e-6, lat1 - lat0)) * 41))
        return max(2, min(125, x)), max(2, min(44, y))

    hx, hy = proj(home_lat, home_lon)
    r9x, r9y = proj(*VABB_RWY_09)
    r27x, r27y = proj(*VABB_RWY_27)
    r14x, r14y = proj(*VABB_RWY_14)
    r32x, r32y = proj(*VABB_RWY_32)

    # Enforce minimum 12px visible crossed runway span when zoomed out for far aircraft
    if math.hypot(r27x - r9x, r27y - r9y) < 12:
        ax, ay = proj(*VABB_CENTER)
        r9x, r9y = max(4, ax - 7), ay
        r27x, r27y = min(123, ax + 7), ay
        r14x, r14y = max(4, ax - 4), max(4, ay - 5)
        r32x, r32y = min(123, ax + 4), min(43, ay + 5)

    plane_pts = []
    for p in pts:
        px, py = proj(float(p["lat"]), float(p["lon"]))
        plane_pts.append({
            "x": px,
            "y": py,
            "hdg": int(round(float(p.get("hdg") or 0))) % 360,
            "call": p["call"],
            "type": p["type_label"],
            "vert": p["vert"],
            "hint": p["hint"],
        })

    return {
        "home": [hx, hy],
        "rwy09": [r9x, r9y],
        "rwy27": [r27x, r27y],
        "rwy14": [r14x, r14y],
        "rwy32": [r32x, r32y],
        "planes": plane_pts,
    }


async def _lookup_icao_types(client: httpx.AsyncClient, planes: list[dict[str, Any]]) -> None:
    for p in planes[:4]:
        if p.get("type") not in ("?", "", None):
            continue
        hex_id = str(p.get("hex") or "").strip().lower()
        if not hex_id:
            continue
        if hex_id in _HEX_TYPE_CACHE:
            p["type"] = _HEX_TYPE_CACHE[hex_id]
            continue
        try:
            r = await client.get(f"https://hexdb.io/api/v1/aircraft/{hex_id}", timeout=2.5)
            if r.status_code == 200:
                icao_code = str(r.json().get("ICAOTypeCode") or "?").strip()
                _HEX_TYPE_CACHE[hex_id] = icao_code
                p["type"] = icao_code
        except Exception:
            pass


async def fetch_nearby_flights(db: Database, settings: Settings, force: bool = False) -> dict[str, Any]:
    now_ts = int(time.time())
    cached = db.get_setting("latest_radar")
    if not force and isinstance(cached, dict) and (now_ts - int(cached.get("updated_at", 0))) < 20 and "map" in cached:
        return cached

    lat, lon = settings.home_lat, settings.home_lon
    planes: list[dict[str, Any]] = []
    source = "none"

    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; NovaAssistant/1.0)"}
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            # 1. Public Flightradar24 Mumbai zone feed (complete coverage + aircraft type + origin/dest + vrate)
            try:
                lat_hi, lat_lo = round(lat + 0.25, 3), round(lat - 0.28, 3)
                lon_lo, lon_hi = round(lon - 0.30, 3), round(lon + 0.35, 3)
                res = await client.get(
                    f"https://data-cloud.flightradar24.com/zones/fcgi/feed.js?bounds={lat_hi},{lat_lo},{lon_lo},{lon_hi}&adsb=1&mlat=1&gnd=0&air=1",
                    timeout=6.0,
                )
                if res.status_code == 200:
                    data = res.json()
                    for k, v in data.items():
                        if not isinstance(v, list) or len(v) < 17:
                            continue
                        plat, plon = v[1], v[2]
                        if plat is None or plon is None or v[14] == 1:
                            continue
                        flight_no = str(v[13] or v[16] or "FLIGHT").strip() or "FLIGHT"
                        orig = str(v[11] or "").strip()
                        dest = str(v[12] or "").strip()
                        route = f"{orig}->{dest}" if orig and dest else (f"TO {dest}" if dest else "")
                        rate = int(v[15] or 0)
                        hdg = float(v[3] or 0.0)
                        planes.append({
                            "hex": str(v[0] or ""),
                            "call": flight_no,
                            "route": route,
                            "lat": float(plat),
                            "lon": float(plon),
                            "hdg": round(hdg),
                            "rate_fpm": rate,
                            "type": str(v[8] or "?"),
                            "km": round(_haversine_km(lat, lon, float(plat), float(plon)), 1),
                        })
                    if planes:
                        source = "fr24"
            except Exception:
                pass

            # 2. Fall back to OpenSky (short 4s timeout in case cloud IP throttled)
            if not planes:
                try:
                    d_lat, d_lon = 0.30, 0.35
                    res = await client.get(
                        "https://opensky-network.org/api/states/all",
                        timeout=4.0,
                        params={
                            "lamin": round(lat - d_lat, 3),
                            "lomin": round(lon - d_lon, 3),
                            "lamax": round(lat + d_lat, 3),
                            "lomax": round(lon + d_lon, 3),
                        },
                    )
                    if res.status_code == 200:
                        for s in res.json().get("states") or []:
                            if len(s) < 12 or s[8] or s[5] is None or s[6] is None:
                                continue
                            call = str(s[1] or "FLIGHT").strip() or "FLIGHT"
                            rate = int(round(float(s[11]) * 196.85)) if s[11] is not None else 0
                            hdg = float(s[10]) if s[10] is not None else 0.0
                            planes.append({
                                "hex": str(s[0] or ""),
                                "call": call,
                                "lat": float(s[6]),
                                "lon": float(s[5]),
                                "hdg": round(hdg),
                                "rate_fpm": rate,
                                "type": "?",
                                "km": round(_haversine_km(lat, lon, float(s[6]), float(s[5])), 1),
                            })
                        if planes:
                            source = "opensky"
                except Exception:
                    pass

            # 3. Fall back to adsb.fi (dist=70nm catches Mumbai arrivals/departures cleanly)
            if not planes:
                try:
                    res = await client.get(f"https://opendata.adsb.fi/api/v2/lat/{lat:.4f}/lon/{lon:.4f}/dist/70")
                    if res.status_code == 200:
                        for a in res.json().get("aircraft", []):
                            alt = a.get("alt_baro")
                            plat, plon = a.get("lat"), a.get("lon")
                            if alt == "ground" or plat is None or plon is None:
                                continue
                            call = str(a.get("flight") or "FLIGHT").strip() or "FLIGHT"
                            rate = int(round(a.get("baro_rate") or 0))
                            hdg = float(a.get("track") or 0.0)
                            planes.append({
                                "hex": str(a.get("hex") or ""),
                                "call": call,
                                "lat": float(plat),
                                "lon": float(plon),
                                "hdg": round(hdg),
                                "rate_fpm": rate,
                                "type": str(a.get("t") or "?"),
                                "km": round(_haversine_km(lat, lon, float(plat), float(plon)), 1),
                            })
                        if planes:
                            source = "adsb.fi"
                except Exception:
                    pass

            # 4. Fall back to adsb.lol
            if not planes:
                res = await client.get(f"https://api.adsb.lol/v2/lat/{lat:.4f}/lon/{lon:.4f}/dist/80")
                if res.status_code == 200:
                    for a in res.json().get("ac", []):
                        alt = a.get("alt_baro")
                        plat, plon = a.get("lat"), a.get("lon")
                        if alt == "ground" or plat is None or plon is None:
                            continue
                        call = str(a.get("flight") or "FLIGHT").strip() or "FLIGHT"
                        rate = int(round(a.get("baro_rate") or 0))
                        hdg = float(a.get("track") or 0.0)
                        planes.append({
                            "hex": str(a.get("hex") or ""),
                            "call": call,
                            "lat": float(plat),
                            "lon": float(plon),
                            "hdg": round(hdg),
                            "rate_fpm": rate,
                            "type": str(a.get("t") or "?"),
                            "km": round(_haversine_km(lat, lon, float(plat), float(plon)), 1),
                        })
                    if planes:
                        source = "adsb.lol"

            planes.sort(key=lambda p: p["km"])
            if planes:
                await _lookup_icao_types(client, planes)
    except Exception:
        pass

    for p in planes:
        p["type_label"] = human_aircraft(str(p.get("type", "?")))
        p["vert"] = _vertical_label(int(p.get("rate_fpm", 0)))
        p["hint"] = _approach_hint(
            float(p["lat"]), float(p["lon"]), float(p.get("hdg", 0)), int(p.get("rate_fpm", 0)), str(p.get("route", "")), oled=False
        )
        p["oled_hint"] = _approach_hint(
            float(p["lat"]), float(p["lon"]), float(p.get("hdg", 0)), int(p.get("rate_fpm", 0)), str(p.get("route", "")), oled=True
        )

    oled_map = _build_oled_map(lat, lon, planes)
    payload = {"source": source, "planes": planes[:8], "map": oled_map, "updated_at": now_ts}
    db.set_setting("latest_radar", payload, now_ts)
    return payload
