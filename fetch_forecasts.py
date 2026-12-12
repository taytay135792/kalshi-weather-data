"""Nightly forecast-data collector for the Kalshi daily-high practice bot.

Runs on GitHub Actions (open internet). Standard library only.
Writes two files, kept separate so the forecasting bot can read the weather
before it ever sees a market price ("no peeking"):

  data/latest/forecast.json   weather only: models, ensembles, NBM, MOS, NWS
  data/latest/kalshi.json     Kalshi markets for the target date + recent results

plus dated copies under data/archive/<target date>/.

Usage: python fetch_forecasts.py [--date YYYY-MM-DD]
Default target date: tomorrow in Pacific time (today if run before noon PT).
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

UA = "kalshi-weather-practice/1.0 (GitHub Actions; personal forecasting practice)"
PT = ZoneInfo("America/Los_Angeles")
UTC = dt.timezone.utc

# lst = UTC offset of local STANDARD time. NWS climate days (what Kalshi settles on)
# run midnight to midnight local standard time, even during daylight saving time.
# Seattle (KXHIGHTSEA) was dropped on Dec 12, 2026; Miami and Phoenix were added for Dec 13.
CITIES = {
    "Boston":  {"station": "KBOS", "lat": 42.3606, "lon": -71.0097,  "lst": -5, "series": "KXHIGHTBOS"},
    "LA":      {"station": "KLAX", "lat": 33.9382, "lon": -118.3866, "lst": -8, "series": "KXHIGHLAX"},
    # NYC settles on Central Park (KNYC), not an airport.
    "NYC":     {"station": "KNYC", "lat": 40.7790, "lon": -73.9692,  "lst": -5, "series": "KXHIGHNY"},
    # Chicago settles on Midway (KMDW), not O'Hare.
    "Chicago": {"station": "KMDW", "lat": 41.7861, "lon": -87.7522,  "lst": -6, "series": "KXHIGHCHI"},
    # Miami International Airport.
    "Miami":   {"station": "KMIA", "lat": 25.7932, "lon": -80.2906,  "lst": -5, "series": "KXHIGHMIA"},
    # Phoenix Sky Harbor. Arizona keeps standard time all year (UTC-7).
    "Phoenix": {"station": "KPHX", "lat": 33.4342, "lon": -112.0116, "lst": -7, "series": "KXHIGHTPHX"},
}

# Daily LOW temperature markets (added Dec 7, 2026). Same climate day as the highs
# (midnight to midnight local standard time); settle on CLINYC / CLIATL.
# Trenton low (KXLOWTTTN) was dropped on Dec 12, 2026.
LOWS = {
    "NYC low":     {"station": "KNYC", "lat": 40.7790, "lon": -73.9692, "lst": -5, "series": "KXLOWTNYC"},
    "Atlanta low": {"station": "KATL", "lat": 33.6367, "lon": -84.4281, "lst": -5, "series": "KXLOWTATL"},
}
ALL = {**CITIES, **LOWS}

# Deterministic models on Open-Meteo. Each entry lists alternative model ids;
# the first one that returns a full day of data is used.
# NAM was retired by NOAA on Nov 3, 2026 (NWS SCN 26-47) and is no longer listed.
# RRFS replaced it; Open-Meteo serves RRFS but its docs do not give the model id,
# so several likely ids are tried and the one that works is recorded as model_id.
OPEN_METEO_MODELS = {
    "gfs":         ["ncep_gfs_seamless", "gfs_seamless"],
    "hrrr":        ["ncep_hrrr_conus", "gfs_hrrr"],
    "rrfs":        ["ncep_rrfs_conus", "ncep_rrfs_north_america", "ncep_rrfs", "rrfs_conus", "rrfs"],
    "nbm_om":      ["ncep_nbm_conus"],
    "ecmwf":       ["ecmwf_ifs025", "ecmwf_ifs"],
    "ecmwf_aifs":  ["ecmwf_aifs025_single", "ecmwf_aifs025"],
    "icon":        ["icon_seamless"],
    "gem":         ["gem_seamless"],
    "ukmo":        ["ukmo_seamless"],
    "jma":         ["jma_seamless"],
    "meteofrance": ["meteofrance_seamless"],
}

# Ensembles on Open-Meteo (each member is one plausible future).
ENSEMBLES = {
    "gefs":        ["gfs025", "gfs_seamless"],
    "ecmwf_ens":   ["ecmwf_ifs025"],
    "icon_ens":    ["icon_seamless"],
    "gem_ens":     ["gem_global"],
}

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"


# ---------------------------------------------------------------- helpers
def http_get(url, accept="application/json", tries=4, timeout=45):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 404):  # bad request / not found: retrying will not help
                raise
            time.sleep(3 * (i + 1) if e.code != 429 else 8 * (i + 1))
        except Exception as e:  # network hiccup
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"GET failed after {tries} tries: {url} ({last})")


def get_json(url, **kw):
    return json.loads(http_get(url, **kw))


def lst_window(city, day):
    """UTC start/end of the NWS climate day (local standard time) for `day`."""
    off = dt.timezone(dt.timedelta(hours=ALL[city]["lst"]))
    start = dt.datetime.combine(day, dt.time(0, 0), off).astimezone(UTC)
    return start, start + dt.timedelta(days=1)


def r1(x):
    return None if x is None else round(float(x), 1)


def stats(values):
    v = [x for x in values if x is not None]
    if not v:
        return None
    v.sort()
    def pct(p):
        k = (len(v) - 1) * p
        lo, hi = math.floor(k), math.ceil(k)
        return v[lo] + (v[hi] - v[lo]) * (k - lo)
    return {
        "n": len(v), "mean": r1(statistics.fmean(v)),
        "sd": r1(statistics.pstdev(v)) if len(v) > 1 else 0.0,
        "min": r1(v[0]), "p10": r1(pct(0.1)), "p50": r1(pct(0.5)),
        "p90": r1(pct(0.9)), "max": r1(v[-1]),
    }


def max_in_window(times, temps, start, end, min_hours=20, agg=max):
    """Max (or, with agg=min, min) of hourly values whose time is in [start, end). Needs most hours present."""
    s, e = start.timestamp(), end.timestamp()
    vals = [t for ts, t in zip(times, temps) if t is not None and s <= ts < e]
    return (agg(vals) if len(vals) >= min_hours else None), len(vals)


def kalshi_code(day):
    return day.strftime("%y%b%d").upper()  # 2026-12-06 -> 26DEC06


# ---------------------------------------------------------------- Open-Meteo
def open_meteo_url(base, city, day, model):
    c = ALL[city]
    q = {
        "latitude": c["lat"], "longitude": c["lon"], "hourly": "temperature_2m",
        "temperature_unit": "fahrenheit", "timezone": "GMT", "timeformat": "unixtime",
        "start_date": (day - dt.timedelta(days=1)).isoformat(),
        "end_date": (day + dt.timedelta(days=1)).isoformat(),
        "models": model,
    }
    return f"{base}?{urllib.parse.urlencode(q)}"


def window_series(times, temps, start, end):
    """{unix time: temp} for the hours in [start, end)."""
    s, e = start.timestamp(), end.timestamp()
    return {t: v for t, v in zip(times, temps) if v is not None and s <= t < e}


def same_series(a, b, tol=0.05):
    """True if two hourly series are the same forecast (one model standing in for another)."""
    common = set(a) & set(b)
    return len(common) >= 12 and all(abs(a[t] - b[t]) <= tol for t in common)


def drop_duplicates(series, city, errors, label="model"):
    """Keep the first of any group of identical series; log the ones dropped. Returns kept names."""
    kept = []
    for name in series:
        twin = next((k for k in kept if same_series(series[name], series[k])), None)
        if twin:
            errors.append(f"{city} {label} {name} dropped: identical to {twin} (the data source is substituting one model for another)")
        else:
            kept.append(name)
    return kept


REJECTED_MODEL_IDS = set()  # ids Open-Meteo refused (HTTP 400) in this run; not retried for other cities


def fetch_models(city, day, errors, agg=max):
    """Each model's daily max (or min, with agg=min) over the climate day."""
    field = "max_f" if agg is max else "min_f"
    start, end = lst_window(city, day)
    out, series = {}, {}
    for name, ids in OPEN_METEO_MODELS.items():
        for mid in ids:
            if mid in REJECTED_MODEL_IDS:
                continue
            try:
                d = get_json(open_meteo_url("https://api.open-meteo.com/v1/forecast", city, day, mid))
                h = d.get("hourly", {})
                key = "temperature_2m" if "temperature_2m" in h else f"temperature_2m_{mid}"
                mx, n = max_in_window(h.get("time", []), h.get(key, []), start, end, agg=agg)
                if mx is not None:
                    out[name] = {"model_id": mid, field: r1(mx), "hours": n}
                    series[name] = window_series(h.get("time", []), h.get(key, []), start, end)
                    break
                errors.append(f"{city} open-meteo {mid}: only {n} hours for the day")
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    REJECTED_MODEL_IDS.add(mid)
                errors.append(f"{city} open-meteo {mid}: {e}")
            except Exception as e:
                errors.append(f"{city} open-meteo {mid}: {e}")
            time.sleep(0.3)
    try:
        kept = drop_duplicates(series, city, errors)
        out = {k: v for k, v in out.items() if k in kept}
    except Exception as e:  # never let the check itself stop the run
        errors.append(f"{city} duplicate check failed: {e}")
    return out


def fetch_ensembles(city, day, errors, agg=max):
    start, end = lst_window(city, day)
    out = {}
    for name, ids in ENSEMBLES.items():
        for mid in ids:
            try:
                d = get_json(open_meteo_url("https://ensemble-api.open-meteo.com/v1/ensemble", city, day, mid))
                h = d.get("hourly", {})
                times = h.get("time", [])
                members = [k for k in h if k.startswith("temperature_2m")]
                maxes = []
                for k in members:
                    mx, _ = max_in_window(times, h[k], start, end, agg=agg)
                    if mx is not None:
                        maxes.append(mx)
                if len(maxes) >= 5:
                    out[name] = {"model_id": mid, **stats(maxes), "members": [r1(x) for x in sorted(maxes)]}
                    break
            except Exception as e:
                errors.append(f"{city} ensemble {mid}: {e}")
            time.sleep(0.3)
    return out


# ---------------------------------------------------------------- NWS text bulletins
def parse_bulletin(block, day, kind="max"):
    """Parse an NBM 'NBS' or GFS MOS 'MAV' station block.
    Returns (run_time_utc, value_for_day, sd_for_day). The daytime max for a local
    date sits under the 00 UTC column at the start of the NEXT UTC date; with
    kind="min", the overnight min ending that morning sits under the 12 UTC column
    of the date itself (for US stations; the guidance min covers roughly 7 PM-8 AM local)."""
    lines = block.splitlines()
    head = next((l for l in lines if re.search(r"\d\d/\d\d/\d{4}\s+\d{4}\s+UTC", l)), None)
    if not head:
        return None, None, None
    m = re.search(r"(\d\d)/(\d\d)/(\d{4})\s+(\d\d)(\d\d)\s+UTC", head)
    run = dt.datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)), int(m.group(4)), tzinfo=UTC)
    hour_line = next((l for l in lines if re.match(r"^\s*(UTC|HR)\s", l)), None)
    if not hour_line:
        return run, None, None
    cols = []  # (end_position, hour)
    label_end = re.match(r"^\s*(UTC|HR)", hour_line).end()
    for mt in re.finditer(r"\d+", hour_line[label_end:]):
        cols.append((label_end + mt.end(), int(mt.group())))
    # date of each column
    dates, cur, prev = [], run.date(), None
    for i, (_, hr) in enumerate(cols):
        if i == 0:
            if hr < run.hour:
                cur = cur + dt.timedelta(days=1)
        elif hr < prev:
            cur = cur + dt.timedelta(days=1)
        dates.append(cur)
        prev = hr
    target_col = None
    for i, (_, hr) in enumerate(cols):
        if (kind == "max" and hr == 0 and dates[i] == day + dt.timedelta(days=1)) or \
           (kind == "min" and hr == 12 and dates[i] == day):
            target_col = cols[i][0]
            break
    if target_col is None:
        return run, None, None

    def value_at(label_regex):
        for l in lines:
            mm = re.match(r"^\s*(" + label_regex + r")\s", l)
            if not mm:
                continue
            for t in re.finditer(r"-?\d+", l[mm.end():]):
                endpos = mm.end() + t.end()
                if abs(endpos - target_col) <= 1:
                    return float(t.group())
            return None
        return None

    return run, value_at(r"TXN|N/X|X/N"), value_at(r"XND")


def station_block(text, station):
    """Cut one station's block out of a multi-station bulletin file."""
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if l.strip().startswith(station) and "GUIDANCE" in l:
            j = i + 1
            while j < len(lines) and "GUIDANCE" not in lines[j]:
                j += 1
            return "\n".join(lines[i:j])
    return None


def fetch_nbm_file(errors):
    """Latest NBM station text file (all stations) from NOAA NOMADS."""
    now = dt.datetime.now(UTC)
    for back in range(1, 31):
        t = now - dt.timedelta(hours=back)
        url = (f"https://nomads.ncep.noaa.gov/pub/data/nccf/com/blend/prod/blend.{t:%Y%m%d}/"
               f"{t:%H}/text/blend_nbstx.t{t:%H}z")
        try:
            return url, http_get(url, accept="text/plain", tries=2, timeout=120).decode("latin-1")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                errors.append(f"NBM NOMADS {url}: HTTP {e.code}")
        except Exception as e:
            errors.append(f"NBM NOMADS {url}: {e}")
    return None, None


def fetch_iem_bulletin(pil, errors):
    url = f"https://mesonet.agron.iastate.edu/cgi-bin/afos/retrieve.py?pil={pil}&limit=1&fmt=text"
    try:
        return url, http_get(url, accept="text/plain").decode("latin-1")
    except Exception as e:
        errors.append(f"IEM {pil}: {e}")
        return url, None


def fetch_nam_mos(st, station, day, errors, max_age_h=24):
    """NAM MOS ('MET' bulletin): station-specific guidance from NOAA's NAM model, read the
    same way as GFS MOS. Never raises, so a problem here cannot stop the nightly run."""
    try:
        u, t = fetch_iem_bulletin(f"MET{st}", errors)
        return bulletin_result(t, station, day, u, max_age_h=max_age_h)
    except Exception as e:
        errors.append(f"NAM MOS MET{st}: {e}")
        return {"error": str(e)}


def bulletin_result(text, station, day, source, max_age_h=24, kind="max"):
    block = station_block(text, station) if text else None
    if not block:
        return {"source": source, "error": f"{station} block not found"}
    run, mx, sd = parse_bulletin(block, day, kind)
    age = None if run is None else round((dt.datetime.now(UTC) - run).total_seconds() / 3600, 1)
    res = {"source": source, "run_utc": run.isoformat() if run else None, "age_hours": age,
           ("max_f" if kind == "max" else "min_f"): mx, "sd_f": sd}
    if age is not None and age > max_age_h:
        res["stale"] = True
    return res


# ---------------------------------------------------------------- NWS forecast API
def fetch_nws(city, day, errors, kind="max"):
    """NWS forecast for the day: the daytime high, or with kind="min" the overnight low
    from the night period that starts the evening before (the low usually comes near dawn)."""
    c = ALL[city]
    try:
        p = get_json(f"https://api.weather.gov/points/{c['lat']},{c['lon']}", accept="application/geo+json")
        props = p["properties"]
        out = {}
        fc = get_json(props["forecast"], accept="application/geo+json")["properties"]
        prev = (day - dt.timedelta(days=1)).isoformat()
        for per in fc.get("periods", []):
            if kind == "min" and not per.get("isDaytime") and per["startTime"][:10] == prev:
                out["overnight_low_f"] = per["temperature"]
                out["period_name"] = per.get("name")
                out["short_forecast"] = per.get("shortForecast")
                break
            if kind == "max" and per.get("isDaytime") and per["startTime"][:10] == day.isoformat():
                out["daytime_high_f"] = per["temperature"]
                out["period_name"] = per.get("name")
                out["short_forecast"] = per.get("shortForecast")
                break
        out["forecast_updated"] = fc.get("updateTime") or fc.get("generatedAt")
        start, end = lst_window(city, day)
        hr = get_json(props["forecastHourly"], accept="application/geo+json")["properties"]
        vals = []
        for per in hr.get("periods", []):
            t = dt.datetime.fromisoformat(per["startTime"]).astimezone(UTC)
            if start <= t < end and per.get("temperature") is not None:
                vals.append(per["temperature"])
        out["hourly_max_f" if kind == "max" else "hourly_min_f"] = (max(vals) if kind == "max" else min(vals)) if len(vals) >= 20 else None
        return out
    except Exception as e:
        errors.append(f"{city} NWS API: {e}")
        return {}


# ---------------------------------------------------------------- Kalshi
def kalshi_markets(series, day, errors):
    ev = f"{series}-{kalshi_code(day)}"
    try:
        d = get_json(f"{KALSHI}/markets?event_ticker={ev}&limit=100")
    except Exception as e:
        errors.append(f"Kalshi {ev}: {e}")
        return ev, []
    time.sleep(1.2)
    out = []
    for m in d.get("markets", []):
        if m.get("event_ticker") != ev:
            continue
        st, fl, cp = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
        if st == "between":
            lo, hi = fl - 0.5, cp + 0.5
        elif st == "less":
            lo, hi = -200, cp - 0.5
        elif st == "greater":
            lo, hi = fl + 0.5, 200
        else:
            lo = hi = None
        c = lambda k: None if m.get(k) in (None, "") else round(float(m[k]) * 100)
        out.append({
            "ticker": m["ticker"], "range": m.get("yes_sub_title"), "strike_type": st,
            "low_edge": lo, "high_edge": hi, "yes_bid": c("yes_bid_dollars"), "yes_ask": c("yes_ask_dollars"),
            "last": c("last_price_dollars"), "volume": m.get("volume_fp"), "status": m.get("status"),
            "result": m.get("result"), "expiration_value": m.get("expiration_value"),
        })
    out.sort(key=lambda x: (x["low_edge"] if x["low_edge"] is not None else 999))
    return ev, out


# ---------------------------------------------------------------- main
def default_target():
    now = dt.datetime.now(PT)
    return now.date() + dt.timedelta(days=1 if now.hour >= 12 else 0)


def summarize(city_data):
    models = [v["max_f"] for v in city_data["models"].values()]
    ens_members = [x for v in city_data["ensembles"].values() for x in v["members"]]
    nbm = city_data.get("nbm", {})
    mos = city_data.get("gfs_mos", {})
    nam = city_data.get("nam_mos") or {}
    return {
        "models_mean_f": r1(statistics.fmean(models)) if models else None,
        "models_sd_f": r1(statistics.pstdev(models)) if len(models) > 1 else None,
        "models_count": len(models),
        "ensemble_mean_f": r1(statistics.fmean(ens_members)) if ens_members else None,
        "ensemble_sd_f": r1(statistics.pstdev(ens_members)) if len(ens_members) > 1 else None,
        "ensemble_members": len(ens_members),
        "nbm_max_f": None if nbm.get("stale") else nbm.get("max_f"),
        "nbm_sd_f": None if nbm.get("stale") else nbm.get("sd_f"),
        "gfs_mos_max_f": None if mos.get("stale") else mos.get("max_f"),
        "nam_mos_max_f": None if nam.get("stale") else nam.get("max_f"),
        "nws_high_f": city_data.get("nws", {}).get("daytime_high_f"),
    }


def summarize_low(city_data):
    """Summary for a daily LOW market: the same sources as the highs, each giving its minimum."""
    models = [v["min_f"] for v in city_data["models"].values()]
    ens_members = [x for v in city_data["ensembles"].values() for x in v["members"]]
    nbm = city_data.get("nbm", {})
    mos = city_data.get("gfs_mos", {})
    return {
        "kind": "low",
        "models_mean_f": r1(statistics.fmean(models)) if models else None,
        "models_sd_f": r1(statistics.pstdev(models)) if len(models) > 1 else None,
        "models_count": len(models),
        "ensemble_mean_f": r1(statistics.fmean(ens_members)) if ens_members else None,
        "ensemble_sd_f": r1(statistics.pstdev(ens_members)) if len(ens_members) > 1 else None,
        "ensemble_members": len(ens_members),
        "nbm_min_f": None if nbm.get("stale") else nbm.get("min_f"),
        "nbm_sd_f": None if nbm.get("stale") else nbm.get("sd_f"),
        "gfs_mos_min_f": None if mos.get("stale") else mos.get("min_f"),
        "nws_low_f": city_data.get("nws", {}).get("overnight_low_f"),
    }


def low_forecast(city, day, nbm_url, nbm_text, errors, max_age_h=24):
    """Everything for one daily LOW market. Never raises."""
    c = ALL[city]
    cd = {"station": c["station"], "kind": "low"}
    try:
        cd["models"] = fetch_models(city, day, errors, agg=min)
        cd["ensembles"] = fetch_ensembles(city, day, errors, agg=min)
        st = c["station"][1:]
        if nbm_text:
            cd["nbm"] = bulletin_result(nbm_text, c["station"], day, nbm_url, max_age_h, kind="min")
        if not nbm_text or cd["nbm"].get("min_f") is None or cd["nbm"].get("stale"):
            u, t = fetch_iem_bulletin(f"NBS{st}", errors)
            alt = bulletin_result(t, c["station"], day, u, max_age_h, kind="min")
            if alt.get("min_f") is not None and not alt.get("stale"):
                cd["nbm"] = alt
            elif "nbm" not in cd:
                cd["nbm"] = alt
        u, t = fetch_iem_bulletin(f"MAV{st}", errors)
        cd["gfs_mos"] = bulletin_result(t, c["station"], day, u, max_age_h, kind="min")
        cd["nws"] = fetch_nws(city, day, errors, kind="min")
        cd["summary"] = summarize_low(cd)
    except Exception as e:
        errors.append(f"{city} low forecast failed: {e}")
        cd.setdefault("models", {}); cd.setdefault("ensembles", {})
        cd["summary"] = summarize_low(cd)
    return cd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="target date YYYY-MM-DD (default: tomorrow PT)")
    ap.add_argument("--out", default="data")
    args = ap.parse_args()
    day = dt.date.fromisoformat(args.date) if args.date else default_target()
    now = dt.datetime.now(UTC)
    errors = []

    nbm_url, nbm_text = fetch_nbm_file(errors)
    forecast = {"target_date": day.isoformat(), "generated_at_utc": now.isoformat(timespec="seconds"),
                "note": "Weather only. Daily highs and lows are for the NWS climate day (midnight to midnight local standard time). Entries named '<city> low' are daily LOW markets.",
                "cities": {}, "errors": errors}
    for city, c in CITIES.items():
        cd = {"station": c["station"]}
        cd["models"] = fetch_models(city, day, errors)
        cd["ensembles"] = fetch_ensembles(city, day, errors)
        st = c["station"][1:]
        if nbm_text:
            cd["nbm"] = bulletin_result(nbm_text, c["station"], day, nbm_url)
        if not nbm_text or cd["nbm"].get("max_f") is None or cd["nbm"].get("stale"):
            u, t = fetch_iem_bulletin(f"NBS{st}", errors)
            alt = bulletin_result(t, c["station"], day, u)
            if alt.get("max_f") is not None and not alt.get("stale"):
                cd["nbm"] = alt
            elif "nbm" not in cd:
                cd["nbm"] = alt
        u, t = fetch_iem_bulletin(f"MAV{st}", errors)
        cd["gfs_mos"] = bulletin_result(t, c["station"], day, u)
        cd["nam_mos"] = fetch_nam_mos(st, c["station"], day, errors)
        cd["nws"] = fetch_nws(city, day, errors)
        cd["summary"] = summarize(cd)
        forecast["cities"][city] = cd
    for city in LOWS:
        forecast["cities"][city] = low_forecast(city, day, nbm_url, nbm_text, errors)

    kalshi = {"target_date": day.isoformat(), "generated_at_utc": dt.datetime.now(UTC).isoformat(timespec="seconds"),
              "markets": {}, "recent_results": {}, "errors": []}
    for city, c in ALL.items():
        ev, mk = kalshi_markets(c["series"], day, kalshi["errors"])
        kalshi["markets"][city] = {"event_ticker": ev, "markets": mk}
        res = []
        for back in range(1, 5):
            d = day - dt.timedelta(days=back)
            ev2, mk2 = kalshi_markets(c["series"], d, kalshi["errors"])
            win = next((m for m in mk2 if m["result"] == "yes"), None)
            res.append({"date": d.isoformat(), "event_ticker": ev2,
                        "settled": win is not None,
                        "winning_range": win["range"] if win else None,
                        "low_edge": win["low_edge"] if win else None,
                        "high_edge": win["high_edge"] if win else None,
                        "official_high_f": win["expiration_value"] if win else None})
        kalshi["recent_results"][city] = res

    for folder in (os.path.join(args.out, "latest"), os.path.join(args.out, "archive", day.isoformat())):
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "forecast.json"), "w") as f:
            json.dump(forecast, f, indent=1)
        with open(os.path.join(folder, "kalshi.json"), "w") as f:
            json.dump(kalshi, f, indent=1)

    print(f"Target {day}:")
    for city, cd in forecast["cities"].items():
        print(f"  {city}: {json.dumps(cd['summary'])}")
    print(f"  weather errors: {len(errors)}, kalshi errors: {len(kalshi['errors'])}")
    for e in errors + kalshi["errors"]:
        print("   -", e)
    ok = all(forecast["cities"][c]["summary"]["models_count"] > 0 or forecast["cities"][c]["summary"].get("nbm_max_f") is not None
             for c in CITIES)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
