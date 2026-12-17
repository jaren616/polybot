"""Weather value: price Polymarket's daily city temperature markets from weather-model ensembles.

Polymarket lists "Highest temperature in NYC on December 15?" (and "Lowest ...") for ~60 cities.
Each event has ~11 brackets: "53°F or below", "54-55°F", ..., "72°F or higher" (1°C brackets outside the US).
They settle on one airport's routine METAR reports; the description names it, e.g. "LaGuardia Airport (KLGA)".

Fair chance per bracket:
  * airport position from aviationweather.gov (free, no key)
  * ~80 forecast runs from the ECMWF and GFS ensembles via Open-Meteo (free, no key)
  * each run is shifted by how far the models missed at that airport on recent finished days
    (they under-forecast highs by a few degrees), using the airport's own METARs
  * then blurred by the size of those misses (at least WEATHER_BLUR_C), and the chance is the
    average share of each blurred run inside the bracket
Buy when Polymarket is cheaper than that by WEATHER_MIN_EDGE. Only days that haven't started
locally (the model's daily max for today includes hours already gone), at most one bracket per event.

NOT BACKTESTED: small paper stakes until 50+ settled trades say whether it works.
"""
import math
import re
import time
from datetime import datetime, timezone

import requests

import config
import data

S = requests.Session()
S.headers["User-Agent"] = "polybot/2 (personal research)"


# ---------------------------------------------------------------------
#  Reading the markets
# ---------------------------------------------------------------------
def classify(title: str, description: str) -> dict | None:
    """{kind: max/min, station: ICAO} for a daily city temperature event, else None."""
    m = re.match(r"(highest|lowest) temperature in .+ on \w+ \d{1,2}\??$", title.strip().lower())
    st = re.search(r"\(([A-Z]{4})\)", description or "")
    if not m or not st:
        return None
    return {"kind": "max" if m.group(1) == "highest" else "min", "station": st.group(1)}


def bracket(group_title: str) -> tuple[float, float, str] | None:
    """'54-55°F' -> (53.5, 55.5, 'F'). Readings are whole degrees, so each covers +-0.5."""
    g = group_title.replace("º", "°").strip()
    unit = re.search(r"°\s*([CF])", g)
    if not unit:
        return None
    u = unit.group(1)
    if m := re.match(r"(-?\d+)\s*-\s*(-?\d+)\s*°", g):
        return int(m.group(1)) - 0.5, int(m.group(2)) + 0.5, u
    if m := re.match(r"(-?\d+)\s*°\s*[CF]\s+or\s+(below|lower|less)", g):
        return -math.inf, int(m.group(1)) + 0.5, u
    if m := re.match(r"(-?\d+)\s*°\s*[CF]\s+or\s+(higher|above|more)", g):
        return int(m.group(1)) - 0.5, math.inf, u
    if m := re.match(r"(-?\d+)\s*°\s*[CF]$", g):
        return int(m.group(1)) - 0.5, int(m.group(1)) + 0.5, u
    return None


# ---------------------------------------------------------------------
#  Live data
# ---------------------------------------------------------------------
def station_position(icao: str) -> tuple[float, float] | None:
    try:
        r = S.get("https://aviationweather.gov/api/data/stationinfo", params={"ids": icao, "format": "json"}, timeout=15)
        r.raise_for_status()
        s = r.json()[0]
        return float(s["lat"]), float(s["lon"])
    except Exception:
        return None


def ensemble(lat: float, lon: float, unit: str) -> dict | None:
    """{'offset': seconds from UTC, 'max'/'min': {date: [one value per forecast run]}}."""
    try:
        r = S.get("https://ensemble-api.open-meteo.com/v1/ensemble", timeout=30, params={
            "latitude": lat, "longitude": lon, "daily": "temperature_2m_max,temperature_2m_min",
            "models": config.WEATHER_MODELS, "timezone": "auto", "forecast_days": 4, "past_days": 10,
            "temperature_unit": "fahrenheit" if unit == "F" else "celsius"})
        r.raise_for_status()
        j = r.json()
    except Exception:
        return None
    d = j.get("daily") or {}
    out = {"offset": j.get("utc_offset_seconds", 0), "max": {}, "min": {}}
    for i, day in enumerate(d.get("time", [])):
        for kind in ("max", "min"):
            vals = [v[i] for k, v in d.items() if k.startswith(f"temperature_2m_{kind}") and v[i] is not None]
            out[kind][day] = vals
    return out


def observed(icao: str, offset: int, unit: str) -> dict:
    """{'max'/'min': {local date: reading}} from the airport's routine METARs over the last 10 days."""
    try:
        r = S.get("https://aviationweather.gov/api/data/metar", params={"ids": icao, "format": "json", "hours": 240}, timeout=30)
        r.raise_for_status()
        obs = r.json()
    except Exception:
        return {"max": {}, "min": {}}
    days = {}
    for o in obs:
        if o.get("metarType") != "METAR" or o.get("temp") is None:
            continue   # SPECI reports don't count for settlement
        t = o["temp"] * 1.8 + 32 if unit == "F" else o["temp"]
        days.setdefault(datetime.fromtimestamp(o["obsTime"] + offset, timezone.utc).strftime("%Y-%m-%d"), []).append(t)
    return {"max": {d: max(v) for d, v in days.items()}, "min": {d: min(v) for d, v in days.items()}}


def calibrate(fc: dict, obs: dict, today: str) -> dict:
    """Per kind: how far the model's average run was from what the airport recorded on finished days.
    {'max': (bias, spread of misses, days)}. The models under-forecast highs by a few degrees."""
    out = {}
    for kind in ("max", "min"):
        misses = [obs[kind][d] - sum(r) / len(r) for d, r in fc[kind].items()
                  if d < today and r and d in obs[kind]]
        if len(misses) >= config.WEATHER_MIN_CALIBRATION_DAYS:
            mean = sum(misses) / len(misses)
            sd = math.sqrt(sum((x - mean) ** 2 for x in misses) / len(misses))
            out[kind] = (mean, sd, len(misses))
    return out


class Feed:
    """Station positions, forecasts and recent readings, fetched once per station per scan (tests pass their own)."""
    def __init__(self):
        self._pos, self._fc = {}, {}

    def forecast(self, icao, unit):
        if icao not in self._pos:
            self._pos[icao] = station_position(icao)
        key = (icao, unit)
        if key not in self._fc:
            fc = ensemble(*self._pos[icao], unit) if self._pos[icao] else None
            if fc:
                today = datetime.fromtimestamp(time.time() + fc["offset"], timezone.utc).strftime("%Y-%m-%d")
                fc["calibration"] = calibrate(fc, observed(icao, fc["offset"], unit), today)
            self._fc[key] = fc
        return self._fc[key]


# ---------------------------------------------------------------------
#  The maths
# ---------------------------------------------------------------------
def _N(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def p_bracket(runs: list[float], lo: float, hi: float, blur: float) -> float:
    """Average chance, over forecast runs, that the reading lands in [lo, hi) given +-blur error per run."""
    return sum(_N((hi - x) / blur) - _N((lo - x) / blur) for x in runs) / len(runs)


# ---------------------------------------------------------------------
#  Finding cheap markets
# ---------------------------------------------------------------------
def load_events() -> list[dict]:
    out = []
    for off in range(0, 600, 100):
        try:
            r = data.S.get(f"{config.GAMMA_URL}/events", timeout=20, params={
                "tag_slug": "weather", "active": "true", "closed": "false", "limit": 100, "offset": off})
            r.raise_for_status()
            batch = r.json()
        except Exception:
            break
        out += batch
        if len(batch) < 100:
            break
    return out


def find_opportunities(events, feed, now=None) -> list[dict]:
    now = now or time.time()
    found = []
    for ev in events:
        spec = classify(ev.get("title", ""), ev.get("description", ""))
        day = (ev.get("endDate") or "")[:10]   # the endDate is the day the market asks about
        if not spec or not day:
            continue
        best = None
        for raw in ev.get("markets", []):
            m = data.parse_market(raw)
            b = bracket(m.group_title) if m else None
            if not b or m.closed or not m.is_yes_no or m.liquidity < config.WEATHER_MIN_LIQUIDITY:
                continue
            lo, hi, unit = b
            fc = feed.forecast(spec["station"], unit)
            cal = (fc or {}).get("calibration", {}).get(spec["kind"])
            if not fc or not fc[spec["kind"]].get(day) or not cal:
                continue   # no forecast, or not enough finished days to correct the model's bias
            today = datetime.fromtimestamp(now + fc["offset"], timezone.utc).strftime("%Y-%m-%d")
            if day <= today:
                continue   # the local day has started: the model's daily max/min includes hours already gone
            bias, miss_sd, _ = cal
            blur = max(config.WEATHER_BLUR_C * (1.8 if unit == "F" else 1), miss_sd)
            p = p_bracket([x + bias for x in fc[spec["kind"]][day]], lo, hi, blur)
            for side, fp, price in (("YES", p, m.best_ask), ("NO", 1 - p, round(1 - m.best_bid, 4))):
                edge = fp - price
                if edge >= config.WEATHER_MIN_EDGE and config.WEATHER_MIN_PRICE <= price <= config.WEATHER_MAX_PRICE \
                        and (not best or edge > best["edge"]):
                    best = {"market": m, "side": side, "fair": fp, "price": price, "edge": edge,
                            "station": spec["station"], "kind": spec["kind"], "day": day,
                            "runs": len(fc[spec["kind"]][day]), "event": ev.get("title", "")}
        if best:
            found.append(best)   # one bracket per event: they all hang on the same temperature
    found.sort(key=lambda x: -x["edge"])
    return found
