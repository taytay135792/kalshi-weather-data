"""One-time backfill of PAST forecasts from Open-Meteo's Previous Runs API, for backtesting quoting
around our own forecast instead of the market's price.

For every city in fetch_forecasts.ALL (highs and lows) and every model in fetch_forecasts.OPEN_METEO_MODELS
(plus Open-Meteo's "best_match"), fetch hourly 2 m temperature as it was forecast:
    lead 0  temperature_2m_previous_day0  the run current at that hour (same day)
    lead 1  temperature_2m_previous_day1  forecast made ~24 h before the hour
    lead 2  temperature_2m_previous_day2  forecast made ~48 h before the hour
Then compute each climate day's (midnight to midnight local standard time) forecast high and low per lead.

Outputs (data/backfill/):
    hourly/<city>_<model>.csv     utc, lead0, lead1, lead2 (deg F)
    daily_forecasts.csv           city, series, date, model, model_id, lead_days, fcst_high, fcst_low, hours
    status.json                   what was fetched, which model ids worked, errors

Free Open-Meteo API (non-commercial); this run makes roughly 100-150 calls, far under the daily limit.
Run by .github/workflows/backfill.yml (manual or on push of this file). Read-only; no trading.
"""
import csv
import datetime as dt
import json
import os
import pathlib
import time
import urllib.parse
import urllib.request

from fetch_forecasts import ALL, OPEN_METEO_MODELS

BASE = "https://previous-runs-api.open-meteo.com/v1/forecast"
START = dt.date.fromisoformat(os.environ.get("BACKFILL_START", "2026-09-01"))
END = dt.date.fromisoformat(os.environ.get("BACKFILL_END", (dt.date.today() - dt.timedelta(days=1)).isoformat()))
LEADS = (0, 1, 2)
OUT = pathlib.Path("data/backfill")
UA = "kalshi-weather-backfill (personal research)"
MODELS = {"best_match": ["best_match"], **OPEN_METEO_MODELS}


def get_json(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")[:200]
            if e.code == 429:
                time.sleep(30 * (i + 1))
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}")
        except urllib.error.URLError:
            time.sleep(5 * (i + 1))
    raise RuntimeError("gave up after retries")


def url_for(city, model_id):
    c = ALL[city]
    q = {"latitude": c["lat"], "longitude": c["lon"],
         "hourly": ",".join(f"temperature_2m_previous_day{k}" for k in LEADS),
         "temperature_unit": "fahrenheit", "timezone": "GMT", "timeformat": "unixtime",
         # one day either side so every local-standard-time climate day is complete
         "start_date": (START - dt.timedelta(days=1)).isoformat(), "end_date": (END + dt.timedelta(days=1)).isoformat()}
    if model_id != "best_match":
        q["models"] = model_id
    return f"{BASE}?{urllib.parse.urlencode(q)}"


def parse(d):
    """-> list of (unix_time, {lead: temp})"""
    h = d.get("hourly") or {}
    times = h.get("time") or []
    cols = {k: h.get(f"temperature_2m_previous_day{k}") or [None] * len(times) for k in LEADS}
    return [(t, {k: cols[k][i] for k in LEADS}) for i, t in enumerate(times)]


def daily(rows, lst):
    """climate-day high/low per lead: {(date, lead): (high, low, hours)}"""
    acc = {}
    for t, vals in rows:
        local = dt.datetime.fromtimestamp(t, dt.timezone.utc) + dt.timedelta(hours=lst)
        day = local.date()
        if not (START <= day <= END):
            continue
        for k, v in vals.items():
            if v is None:
                continue
            a = acc.setdefault((day, k), [])
            a.append(v)
    return {key: (max(v), min(v), len(v)) for key, v in acc.items()}


def main():
    (OUT / "hourly").mkdir(parents=True, exist_ok=True)
    status = {"generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "start": START.isoformat(), "end": END.isoformat(), "fetched": {}, "errors": []}
    out_rows = []
    calls = 0
    for city, c in ALL.items():
        for name, ids in MODELS.items():
            got = None
            for mid in ids:
                try:
                    d = get_json(url_for(city, mid)); calls += 1
                    rows = parse(d)
                    n1 = sum(1 for _, v in rows if v[1] is not None)
                    if n1 < 24:                         # model id not served / no day-ahead history
                        status["errors"].append(f"{city} {name} {mid}: only {n1} lead-1 hours")
                        continue
                    got = (mid, rows)
                    break
                except Exception as e:
                    calls += 1
                    status["errors"].append(f"{city} {name} {mid}: {str(e)[:160]}")
                finally:
                    time.sleep(1.0)                     # be polite: ~1 call per second
            if not got:
                continue
            mid, rows = got
            fn = OUT / "hourly" / f"{city.replace(' ', '_')}_{name}.csv"
            with fn.open("w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["utc"] + [f"lead{k}" for k in LEADS])
                for t, vals in rows:
                    w.writerow([dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()] + [vals[k] for k in LEADS])
            dd = daily(rows, c["lst"])
            for (day, k), (hi, lo, n) in sorted(dd.items()):
                out_rows.append(dict(city=city, series=c["series"], date=day.isoformat(), model=name, model_id=mid,
                                     lead_days=k, fcst_high=round(hi, 2), fcst_low=round(lo, 2), hours=n))
            status["fetched"][f"{city}|{name}"] = {"model_id": mid, "days": len({d for d, _ in dd})}
    with (OUT / "daily_forecasts.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["city", "series", "date", "model", "model_id", "lead_days",
                                           "fcst_high", "fcst_low", "hours"])
        w.writeheader()
        w.writerows(out_rows)
    status["calls"] = calls
    status["daily_rows"] = len(out_rows)
    (OUT / "status.json").write_text(json.dumps(status, indent=1))
    print(json.dumps({k: status[k] for k in ("start", "end", "calls", "daily_rows")}, indent=1),
          f"\n{len(status['fetched'])} city/model series, {len(status['errors'])} errors")


if __name__ == "__main__":
    main()
