"""Same-day ("live") data for the Kalshi daily-high practice bot.

Runs on GitHub Actions next to fetch_forecasts.py (which it imports and does not change).
Weather only, never market prices.

  --mode am    pre-dawn run: a fresh full forecast for TODAY (same schema as
               forecast.json, plus LAMP) -> data/latest/forecast_am.json,
               and the live file below.
  --mode obs   observations so far today + the latest hourly model curves + LAMP
               -> data/latest/live.json

Daily highs are for the NWS climate day: midnight to midnight local STANDARD time.
"""
import argparse
import datetime as dt
import json
import os
import re
import time
import urllib.error
import urllib.parse

import fetch_forecasts as ff

UTC = dt.timezone.utc
CITIES = ff.CITIES
ALL = ff.ALL  # highs and the daily-low markets
# IEM network for each station (IEM ids drop the leading K)
IEM_NET = {"KBOS": "MA_ASOS", "KLAX": "CA_ASOS", "KSEA": "WA_ASOS", "KNYC": "NY_ASOS", "KMDW": "IL_ASOS",
           "KTTN": "NJ_ASOS", "KATL": "GA_ASOS", "KMIA": "FL_ASOS", "KPHX": "AZ_ASOS"}
# GFS first, so a model that turns out to be a copy of GFS is the one dropped.
CURVE_MODELS = {"gfs": ["ncep_gfs_seamless", "gfs_seamless"], "nbm": ["ncep_nbm_conus"],
                "hrrr": ["ncep_hrrr_conus", "gfs_hrrr"], "rrfs": ff.OPEN_METEO_MODELS["rrfs"]}


def c_to_f(c):
    return None if c is None else round(c * 9 / 5 + 32, 1)


def today_climate(city, now):
    """The climate day (local standard time) that `now` falls in."""
    off = dt.timezone(dt.timedelta(hours=ALL[city]["lst"]))
    return now.astimezone(off).date()


# ---------------------------------------------------------------- observations
def six_hour_max(raw, obs_time, group="1"):
    """6-hour max group '1snTTT' (or min group '2snTTT' with group="2") in METAR remarks
    (tenths of deg C). Returns (start, end, degF)."""
    if not raw or " RMK" not in raw:
        return None
    rmk = raw.split(" RMK", 1)[1]
    m = re.search(r"\s" + group + r"([01])(\d{3})(?=\s|$)", rmk)
    if not m:
        return None
    c = int(m.group(2)) / 10.0 * (-1 if m.group(1) == "1" else 1)
    return obs_time - dt.timedelta(hours=6), obs_time, c_to_f(c)


def fetch_obs(city, now, errors):
    c = ALL[city]
    st = c["station"]
    day = today_climate(city, now)
    start, end = ff.lst_window(city, day)
    out = {"climate_day": day.isoformat(), "climate_start_utc": start.isoformat(), "obs": []}
    # NWS API: every METAR/SPECI since the climate day began
    try:
        q = urllib.parse.urlencode({"start": start.isoformat().replace("+00:00", "Z"),
                                     "end": min(now, end).isoformat(timespec="seconds").replace("+00:00", "Z")})
        d = ff.get_json(f"https://api.weather.gov/stations/{st}/observations?{q}", accept="application/geo+json")
        six, six_min = [], []
        for f in d.get("features", []):
            p = f.get("properties", {})
            t = dt.datetime.fromisoformat(p["timestamp"]).astimezone(UTC)
            tf = c_to_f((p.get("temperature") or {}).get("value"))
            out["obs"].append([int(t.timestamp()), tf])
            sm = six_hour_max(p.get("rawMessage"), t)
            if sm and sm[0] >= start - dt.timedelta(minutes=15):
                six.append(sm[2])
            sn = six_hour_max(p.get("rawMessage"), t, group="2")
            if sn and sn[0] >= start - dt.timedelta(minutes=15):
                six_min.append(sn[2])
        out["obs"].sort()
        temps = [x[1] for x in out["obs"] if x[1] is not None]
        out["nws_max_f"] = max(temps) if temps else None
        out["six_hour_max_f"] = max(six) if six else None
        out["nws_min_f"] = min(temps) if temps else None
        out["six_hour_min_f"] = min(six_min) if six_min else None
        last = next((x for x in reversed(out["obs"]) if x[1] is not None), None)
        if last:
            out["current_f"], out["current_utc"] = last[1], dt.datetime.fromtimestamp(last[0], UTC).isoformat()
    except Exception as e:
        errors.append(f"{city} NWS obs: {e}")
    # IEM current conditions: its daily max so far (local calendar day = standard day in winter)
    try:
        d = ff.get_json(f"https://mesonet.agron.iastate.edu/api/1/currents.json?station={st[1:]}&network={IEM_NET[st]}")
        rows = d.get("data", [])
        if rows:
            r = rows[0]
            out["iem_max_f"] = r.get("max_tmpf")
            out["iem_min_f"] = r.get("min_tmpf")
            out["iem_local_valid"] = r.get("local_valid")
            out["iem_tmpf"] = r.get("tmpf")
            lv = (r.get("local_valid") or "")[:10]
            out["iem_same_day"] = lv == day.isoformat()
    except Exception as e:
        errors.append(f"{city} IEM currents: {e}")
    # IEM's running max/min has been wrong on its own (Dec 15: Miami max 83 when NWS obs, the 6-hour max
    # and the official high were all 79; NYC min 56 while NWS said 61). Only trust it when it is within
    # IEM_TOL_F of the NWS readings; if NWS has no readings, IEM is used as before.
    IEM_TOL_F = 1.0
    num = lambda x: isinstance(x, (int, float))
    nws_hi = [x for x in (out.get("nws_max_f"), out.get("six_hour_max_f")) if num(x)]
    nws_lo = [x for x in (out.get("nws_min_f"), out.get("six_hour_min_f")) if num(x)]
    iem_hi = out.get("iem_max_f") if out.get("iem_same_day") and num(out.get("iem_max_f")) else None
    iem_lo = out.get("iem_min_f") if out.get("iem_same_day") and num(out.get("iem_min_f")) else None
    if iem_hi is not None and nws_hi and iem_hi > max(nws_hi) + IEM_TOL_F:
        out["iem_max_rejected"] = True
        iem_hi = None
    if iem_lo is not None and nws_lo and iem_lo < min(nws_lo) - IEM_TOL_F:
        out["iem_min_rejected"] = True
        iem_lo = None
    cands = nws_hi + ([iem_hi] if iem_hi is not None else [])
    out["high_so_far_f"] = max(cands) if cands else None
    lows = nws_lo + ([iem_lo] if iem_lo is not None else [])
    out["low_so_far_f"] = min(lows) if lows else None
    return out


# ---------------------------------------------------------------- hourly curves
def fetch_curves(city, day, errors):
    start, end = ff.lst_window(city, day)
    s, e = start.timestamp(), end.timestamp()
    out = {}
    for name, ids in CURVE_MODELS.items():
        for mid in ids:
            if mid in ff.REJECTED_MODEL_IDS:
                continue
            try:
                d = ff.get_json(ff.open_meteo_url("https://api.open-meteo.com/v1/forecast", city, day, mid))
                h = d.get("hourly", {})
                key = "temperature_2m" if "temperature_2m" in h else f"temperature_2m_{mid}"
                pts = [[t, ff.r1(v)] for t, v in zip(h.get("time", []), h.get(key, [])) if v is not None and s <= t < e]
                if len(pts) >= 20:
                    out[name] = {"model_id": mid, "points": pts}
                    break
            except urllib.error.HTTPError as ex:
                if ex.code == 400:
                    ff.REJECTED_MODEL_IDS.add(mid)
                errors.append(f"{city} curve {mid}: {ex}")
            except Exception as ex:
                errors.append(f"{city} curve {mid}: {ex}")
            time.sleep(0.3)
    try:
        kept = ff.drop_duplicates({k: dict(map(tuple, v["points"])) for k, v in out.items()}, city, errors, label="curve")
        out = {k: v for k, v in out.items() if k in kept}
    except Exception as ex:
        errors.append(f"{city} curve duplicate check failed: {ex}")
    return out


# ---------------------------------------------------------------- LAMP
def fetch_lamp(city, day, errors):
    """GFS-LAMP hourly temperatures (station-specific, refreshed every hour) via the IEM MOS archive."""
    st = ALL[city]["station"]
    start, end = ff.lst_window(city, day)
    try:
        d = ff.get_json(f"https://mesonet.agron.iastate.edu/api/1/mos.json?station={st}&model=LAV")
        rows = d.get("data", [])
        pts, run = [], None
        for r in rows:
            ft = r.get("ftime")
            tmp = r.get("tmp")
            if ft is None or tmp is None:
                continue
            t = dt.datetime.fromisoformat(ft.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=UTC)
            run = run or r.get("runtime")
            if start <= t < end:
                pts.append([int(t.timestamp()), float(tmp)])
        pts.sort()
        res = {"source": "IEM mos.json model=LAV", "runtime": run, "points": pts,
               "hours": len(pts), "max_f": max(p[1] for p in pts) if pts else None,
               "min_f": min(p[1] for p in pts) if pts else None}
        # LAMP only reaches ~25 h ahead; a max over a partial day is not a full-day max
        res["covers_full_day"] = bool(pts) and pts[-1][0] >= end.timestamp() - 3 * 3600 and pts[0][0] <= max(start.timestamp(), time.time()) + 3600
        return res
    except Exception as e:
        errors.append(f"{city} LAMP: {e}")
        return {"error": str(e)}


# ---------------------------------------------------------------- main
def write(path_parts, obj):
    path = os.path.join(*path_parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=1)


def morning_forecast(day, out_dir, lamp):
    """Same steps as fetch_forecasts.main() for one day, weather only."""
    errors = []
    nbm_url, nbm_text = ff.fetch_nbm_file(errors)
    fc = {"target_date": day.isoformat(), "generated_at_utc": dt.datetime.now(UTC).isoformat(timespec="seconds"),
          "run": "pre-dawn", "note": "Weather only. Same-day re-forecast; highs and lows are for the NWS climate day. Entries named '<city> low' are daily LOW markets.",
          "cities": {}, "errors": errors}
    for city, c in CITIES.items():
        cd = {"station": c["station"]}
        cd["models"] = ff.fetch_models(city, day, errors)
        cd["ensembles"] = ff.fetch_ensembles(city, day, errors)
        st = c["station"][1:]
        if nbm_text:
            cd["nbm"] = ff.bulletin_result(nbm_text, c["station"], day, nbm_url, max_age_h=12)
        if not nbm_text or cd["nbm"].get("max_f") is None or cd["nbm"].get("stale"):
            u, t = ff.fetch_iem_bulletin(f"NBS{st}", errors)
            alt = ff.bulletin_result(t, c["station"], day, u, max_age_h=12)
            if alt.get("max_f") is not None and not alt.get("stale"):
                cd["nbm"] = alt
            elif "nbm" not in cd:
                cd["nbm"] = alt
        u, t = ff.fetch_iem_bulletin(f"MAV{st}", errors)
        cd["gfs_mos"] = ff.bulletin_result(t, c["station"], day, u, max_age_h=12)
        cd["nam_mos"] = ff.fetch_nam_mos(st, c["station"], day, errors, max_age_h=12)
        cd["nws"] = ff.fetch_nws(city, day, errors)
        cd["lamp"] = {k: v for k, v in lamp.get(city, {}).items() if k != "points"}
        cd["summary"] = ff.summarize(cd)
        lp = cd["lamp"]
        cd["summary"]["lamp_max_f"] = lp.get("max_f") if lp.get("covers_full_day") else None
        fc["cities"][city] = cd
    for city in ff.LOWS:
        cd = ff.low_forecast(city, day, nbm_url, nbm_text, errors, max_age_h=12)
        lp = {k: v for k, v in lamp.get(city, {}).items() if k != "points"}
        cd["lamp"] = lp
        cd["summary"]["lamp_min_f"] = lp.get("min_f") if lp.get("covers_full_day") else None
        fc["cities"][city] = cd
    write([out_dir, "latest", "forecast_am.json"], fc)
    write([out_dir, "archive", day.isoformat(), "forecast_am.json"], fc)
    return fc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["am", "obs"], default="obs")
    ap.add_argument("--out", default="data")
    args = ap.parse_args()
    now = dt.datetime.now(UTC)
    errors = []
    live = {"generated_at_utc": now.isoformat(timespec="seconds"), "mode": args.mode,
            "note": "Weather only. Observations since the start of each city's climate day (local standard time), latest hourly model curves and LAMP.",
            "cities": {}, "errors": errors}
    lamp_all = {}
    for city in ALL:
        day = today_climate(city, now)
        cd = {"station": ALL[city]["station"], "climate_day": day.isoformat()}
        cd["obs"] = fetch_obs(city, now, errors)
        cd["curves"] = fetch_curves(city, day, errors)
        cd["lamp"] = fetch_lamp(city, day, errors)
        lamp_all[city] = cd["lamp"]
        live["cities"][city] = cd
    write([args.out, "latest", "live.json"], live)
    print(f"live.json at {now:%H:%MZ}:")
    for city, cd in live["cities"].items():
        o = cd["obs"]
        print(f"  {city}: low so far {o.get('low_so_far_f')}, high so far {o.get('high_so_far_f')} (nws {o.get('nws_max_f')}, 6h {o.get('six_hour_max_f')}, iem {o.get('iem_max_f')}), "
              f"now {o.get('current_f')}, curves {sorted(cd['curves'])}, lamp max {cd['lamp'].get('max_f')} full={cd['lamp'].get('covers_full_day')}")
    if args.mode == "am":
        day = ff.dt.datetime.now(ff.PT).date()
        fc = morning_forecast(day, args.out, lamp_all)
        print(f"forecast_am.json for {day}:")
        for city, cd in fc["cities"].items():
            print(f"  {city}: {json.dumps(cd['summary'])}")
        errors += fc["errors"]
    print(f"errors: {len(errors)}")
    for e in errors:
        print("   -", e)


if __name__ == "__main__":
    main()
