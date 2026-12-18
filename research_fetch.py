"""One-time research download for recalibrating the forecast blend (#1) and testing NBM probabilities (#2).

Writes data/research/ (no trading, no Kalshi, public weather data only):
  forecasts_daily.csv   city, date, model, model_id, fcst_high, fcst_low, hours
                        Day-ahead forecasts (Open-Meteo Previous Runs API, "previous_day1": the run from
                        about 24 h earlier) turned into climate-day highs and lows (local standard time).
  actuals.csv           city, station, date, high, low     official NWS daily climate report values (IEM)
  guidance_daily.csv    city, date, product, run_utc, value_max, sd_max, value_min, sd_min, extra
                        NBM (NBS) and GFS MOS (MAV) station bulletins as the bot would have seen them at
                        about 10 PM PT the night before (NBS 01Z run, MAV 00Z run of the target date),
                        plus NBM probabilistic (NBP) percentiles if IEM archives that product.
  status.json           progress, errors, and samples of the NBP bulletin (for #2)

Resumable: each piece is skipped if already done for the same date range. Open-Meteo calls are spaced out
to stay well inside the free limits (long date ranges count as several calls).
Run by .github/workflows/research.yml.
"""
import csv
import datetime as dt
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import fetch_forecasts as ff

OUT = pathlib.Path("data/research")
START = dt.date.fromisoformat(os.environ.get("RESEARCH_START", "2024-01-01"))
END = dt.date.fromisoformat(os.environ.get("RESEARCH_END", (dt.date.today() - dt.timedelta(days=1)).isoformat()))
OM_SLEEP = float(os.environ.get("OM_SLEEP", "75"))     # seconds between Open-Meteo calls
DEADLINE = time.time() + float(os.environ.get("MAX_MIN", "320")) * 60
UA = "kalshi-weather-research (personal, non-commercial)"
BASE = "https://previous-runs-api.open-meteo.com/v1/forecast"
CITIES = ff.ALL
SHORT = {c: v["station"][1:] for c, v in CITIES.items()}       # BOS, LAX, NYC, MDW, MIA, PHX, ATL, ...
MODELS = {"best_match": ["best_match"], **ff.OPEN_METEO_MODELS}


def get(url, tries=3, timeout=90, raw=False):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                b = r.read()
                return b if raw else json.loads(b)
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:200]}"
            if e.code == 429:
                time.sleep(120 * (i + 1))
                continue
            if e.code in (400, 404):
                break
            time.sleep(10)
        except Exception as e:
            last = str(e)
            time.sleep(10)
    raise RuntimeError(last)


def load_status():
    f = OUT / "status.json"
    st = json.loads(f.read_text()) if f.exists() else {}
    if st.get("start") != START.isoformat() or st.get("end") != END.isoformat():
        st = {"start": START.isoformat(), "end": END.isoformat(), "done": {}, "errors": []}
    return st


def save_status(st):
    st["saved_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    (OUT / "status.json").write_text(json.dumps(st, indent=1))


def append_rows(name, fields, rows):
    f = OUT / name
    new = not f.exists()
    with f.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerows(rows)


# ------------------------------------------------------------------ actuals (NWS climate reports)
def fetch_actuals(st):
    for city, c in CITIES.items():
        for year in range(START.year, END.year + 1):
            key = f"cli|{city}|{year}"
            if key in st["done"]:
                continue
            try:
                d = get(f"https://mesonet.agron.iastate.edu/json/cli.py?station={c['station']}&year={year}")
                rows = []
                for r in d.get("results", []):
                    day = r.get("valid")
                    if not day or not (START.isoformat() <= day <= END.isoformat()):
                        continue
                    hi, lo = r.get("high"), r.get("low")
                    rows.append({"city": city, "station": c["station"], "date": day,
                                 "high": hi if isinstance(hi, (int, float)) else "",
                                 "low": lo if isinstance(lo, (int, float)) else ""})
                append_rows("actuals.csv", ["city", "station", "date", "high", "low"], rows)
                st["done"][key] = len(rows)
            except Exception as e:
                st["errors"].append(f"{key}: {e}")
            save_status(st)
            time.sleep(1)


# ------------------------------------------------------------------ NBM / MOS / NBP station bulletins (IEM AFOS archive)
HEAD = re.compile(r"(\d\d)/(\d\d)/(\d{4})\s+(\d\d)(\d\d)\s+UTC")


def split_blocks(text, station):
    blocks, cur = [], None
    for line in text.splitlines():
        if line.strip().startswith(station) and ("GUIDANCE" in line or "NBM" in line) and HEAD.search(line):
            if cur:
                blocks.append("\n".join(cur))
            cur = [line]
        elif cur is not None:
            if line.startswith("\x03") or line.startswith("\x01") or line.strip() == "$$":
                blocks.append("\n".join(cur))
                cur = None
            else:
                cur.append(line)
    if cur:
        blocks.append("\n".join(cur))
    return blocks


def values_at(block, day, kind):
    """Every element row's value under the column ff.parse_bulletin uses for `day` (max: 00Z of day+1; min: 12Z of day)."""
    lines = block.splitlines()
    m = HEAD.search(lines[0])
    run = dt.datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)), int(m.group(4)), tzinfo=dt.timezone.utc)
    hour_line = next((l for l in lines if re.match(r"^\s*(UTC|HR)\s", l)), None)
    if not hour_line:
        return run, {}
    label_end = re.match(r"^\s*(UTC|HR)", hour_line).end()
    cols = [(label_end + t.end(), int(t.group())) for t in re.finditer(r"\d+", hour_line[label_end:])]
    dates, cur, prev = [], run.date(), None
    for i, (_, hr) in enumerate(cols):
        if i == 0:
            if hr < run.hour:
                cur += dt.timedelta(days=1)
        elif hr < prev:
            cur += dt.timedelta(days=1)
        dates.append(cur)
        prev = hr
    target = next((cols[i][0] for i, (_, hr) in enumerate(cols)
                   if (kind == "max" and hr == 0 and dates[i] == day + dt.timedelta(days=1))
                   or (kind == "min" and hr == 12 and dates[i] == day)), None)
    if target is None:
        return run, {}
    out = {}
    for l in lines[1:]:
        mm = re.match(r"^\s*([A-Z][A-Z0-9/]{1,6})\s", l)
        if not mm or mm.group(1) in ("UTC", "HR", "DT", "FHR"):
            continue
        for t in re.finditer(r"-?\d+", l[mm.end():]):
            if abs(mm.end() + t.end() - target) <= 1:
                out[mm.group(1)] = float(t.group())
                break
    return run, out


def month_starts():
    d = dt.date(START.year, START.month, 1)
    while d <= END:
        yield d
        d = dt.date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def fetch_bulletins(st, product, run_hour):
    """product NBS (run 01Z of target date), MAV (00Z), NBP (01Z). One IEM call per station per month."""
    probe_calls, probe_blocks = 0, 0
    for city, c in CITIES.items():
        pil = f"{product}{SHORT[city]}"
        for m0 in month_starts():
            if product == "NBP" and probe_calls >= 3 and probe_blocks == 0:
                st["nbp_archived"] = False
                st["done"][f"{product}|skipped"] = "IEM returned no NBP bulletins in the first 3 months tried"
                save_status(st)
                return True
            key = f"{product}|{city}|{m0:%Y-%m}"
            if key in st["done"]:
                continue
            if time.time() > DEADLINE:
                return False
            m1 = dt.date(m0.year + (m0.month == 12), m0.month % 12 + 1, 1)
            url = ("https://mesonet.agron.iastate.edu/cgi-bin/afos/retrieve.py?"
                   + urllib.parse.urlencode({"pil": pil, "fmt": "text", "limit": 9999,
                                             "sdate": m0.isoformat(), "edate": m1.isoformat()}))
            try:
                text = get(url, raw=True, timeout=180).decode("latin-1")
                blocks = split_blocks(text, c["station"])
                probe_calls += 1
                probe_blocks += len(blocks)
                if product == "NBP" and blocks and "nbp_sample" not in st:
                    st["nbp_sample"] = blocks[0][:3000]
                rows = []
                for b in blocks:
                    hm = HEAD.search(b.splitlines()[0])
                    run = dt.datetime(int(hm.group(3)), int(hm.group(1)), int(hm.group(2)), int(hm.group(4)), tzinfo=dt.timezone.utc)
                    if run.hour != run_hour:
                        continue
                    day = run.date()          # bulletin of 00/01Z on date T = the bot's 10 PM PT view of day T
                    if not (START <= day <= END):
                        continue
                    _, vmax = values_at(b, day, "max")
                    _, vmin = values_at(b, day, "min")
                    mx = vmax.get("TXN", vmax.get("N/X", vmax.get("X/N")))
                    mn = vmin.get("TXN", vmin.get("N/X", vmin.get("X/N")))
                    extra = {k: v for k, v in vmax.items() if k.startswith(("TX", "XN", "TN"))}
                    extra.update({"min_" + k: v for k, v in vmin.items() if k.startswith(("TX", "XN", "TN"))})
                    rows.append({"city": city, "date": day.isoformat(), "product": product, "run_utc": run.isoformat(),
                                 "value_max": "" if mx is None else mx, "sd_max": vmax.get("XND", ""),
                                 "value_min": "" if mn is None else mn, "sd_min": vmin.get("XND", ""),
                                 "extra": json.dumps(extra)})
                append_rows("guidance_daily.csv", ["city", "date", "product", "run_utc", "value_max", "sd_max",
                                                   "value_min", "sd_min", "extra"], rows)
                st["done"][key] = {"bulletins": len(blocks), "rows": len(rows)}
            except Exception as e:
                st["errors"].append(f"{key}: {e}")
                st["done"][key] = {"error": str(e)[:200]}
            save_status(st)
            time.sleep(1.5)
    return True


# ------------------------------------------------------------------ Open-Meteo day-ahead model forecasts
def fetch_models(st):
    for city, c in CITIES.items():
        for name, ids in MODELS.items():
            key = f"om|{city}|{name}"
            if key in st["done"]:
                continue
            if time.time() > DEADLINE:
                return False
            for mid in ids:
                q = {"latitude": c["lat"], "longitude": c["lon"], "hourly": "temperature_2m_previous_day1",
                     "temperature_unit": "fahrenheit", "timezone": "GMT", "timeformat": "unixtime",
                     "start_date": (START - dt.timedelta(days=1)).isoformat(),
                     "end_date": (END + dt.timedelta(days=1)).isoformat()}
                if mid != "best_match":
                    q["models"] = mid
                try:
                    d = get(f"{BASE}?{urllib.parse.urlencode(q)}", timeout=180)
                except Exception as e:
                    st["errors"].append(f"{key} {mid}: {e}")
                    time.sleep(OM_SLEEP)
                    continue
                h = d.get("hourly") or {}
                acc = {}
                for t, v in zip(h.get("time") or [], h.get("temperature_2m_previous_day1") or []):
                    if v is None:
                        continue
                    day = (dt.datetime.fromtimestamp(t, dt.timezone.utc) + dt.timedelta(hours=c["lst"])).date()
                    if START <= day <= END:
                        acc.setdefault(day, []).append(v)
                rows = [{"city": city, "date": day.isoformat(), "model": name, "model_id": mid,
                         "fcst_high": round(max(v), 2), "fcst_low": round(min(v), 2), "hours": len(v)}
                        for day, v in sorted(acc.items()) if len(v) >= 20]
                time.sleep(OM_SLEEP)
                if len(rows) < 30:
                    st["errors"].append(f"{key} {mid}: only {len(rows)} full days")
                    continue
                append_rows("forecasts_daily.csv", ["city", "date", "model", "model_id", "fcst_high", "fcst_low", "hours"], rows)
                st["done"][key] = {"model_id": mid, "days": len(rows), "first": rows[0]["date"]}
                break
            else:
                st["done"][key] = {"error": "no usable model id"}
            save_status(st)
            print(key, st["done"][key], flush=True)
    return True


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    st = load_status()
    if not (OUT / "status.json").exists() or st.get("done") == {}:
        for f in ("forecasts_daily.csv", "actuals.csv", "guidance_daily.csv"):    # fresh range: start clean
            (OUT / f).unlink(missing_ok=True)
    save_status(st)
    fetch_actuals(st)
    ok = all([fetch_bulletins(st, "NBS", 1), fetch_bulletins(st, "MAV", 0), fetch_bulletins(st, "NBP", 1)])
    ok = fetch_models(st) and ok
    st["complete"] = ok
    save_status(st)
    print("complete" if ok else "time limit reached; run again to resume", len(st["errors"]), "errors")


if __name__ == "__main__":
    main()
