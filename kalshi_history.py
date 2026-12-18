"""Download Kalshi's public history for backtesting the paper market-making strategies.

For each market date in [KH_START, KH_END] and each series below, saves data/kalshi_hist/<EVENT>.json.gz:
  {"event", "markets": [{ticker, strike_type, floor_strike, cap_strike, result, expiration_value,
                         quote: {bid, ask, source}  <- yes bid/ask (cents) at 10:45 PM PT the night before,
                         trades: [[unix_ts, yes_price_cents, "y"|"n" (taker bought yes / sold yes), count], ...]}]}
Trades cover 10:45 PM PT the night before the market date until the market closes.
Public read-only endpoints only (historical/markets, historical/trades, historical candlesticks). Never signs in.
Resumable: events already saved are skipped. Commits are made by the workflow.
"""
import datetime as dt
import gzip
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

API = "https://api.elections.kalshi.com/trade-api/v2"
PT = ZoneInfo("America/Los_Angeles")
OUT = pathlib.Path("data/kalshi_hist")
SERIES = ["KXHIGHTBOS", "KXHIGHLAX", "KXHIGHNY", "KXHIGHCHI", "KXHIGHMIA", "KXHIGHTPHX", "KXLOWTNYC", "KXLOWTATL"]
START = dt.date.fromisoformat(os.environ.get("KH_START", "2026-09-18"))
END = dt.date.fromisoformat(os.environ.get("KH_END", "2026-12-16"))
DEADLINE = time.time() + float(os.environ.get("KH_MAX_MIN", "320")) * 60
BATCH = int(os.environ.get("KH_BATCH", "25"))      # events per commit (the workflow commits when we exit 3)
MON = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def get(path):
    wait = 2
    for _ in range(12):
        try:
            req = urllib.request.Request(API + path, headers={"User-Agent": "kalshi-weather-research (read-only)"})
            with urllib.request.urlopen(req, timeout=45) as r:
                time.sleep(0.35)
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                ra = e.headers.get("Retry-After")
                time.sleep(float(ra) if ra and ra.isdigit() else wait)
                wait = min(wait * 2, 60)
                continue
            if e.code == 404:
                return {}
            time.sleep(wait)
        except Exception:
            time.sleep(wait)
    raise RuntimeError("gave up: " + path)


def cents(x):
    try:
        return round(float(x) * 100)
    except Exception:
        return None


def quote_at(series, ticker, t0):
    """yes bid/ask at t0 from 1-minute candles (last one at or before t0), else hourly candles."""
    for period, back in ((1, 1800), (60, 4 * 3600)):
        d = get(f"/historical/markets/{ticker}/candlesticks?start_ts={t0 - back}&end_ts={t0}&period_interval={period}")
        if not d.get("candlesticks"):
            d = get(f"/series/{series}/markets/{ticker}/candlesticks?start_ts={t0 - back}&end_ts={t0}&period_interval={period}")
        cs = [c for c in d.get("candlesticks", []) or [] if c.get("end_period_ts", 0) <= t0 + 60]
        for c in reversed(cs):
            b, a = cents((c.get("yes_bid") or {}).get("close")), cents((c.get("yes_ask") or {}).get("close"))
            if b is not None and a is not None:
                return {"bid": b, "ask": a, "source": f"candle{period}m@{c['end_period_ts']}"}
    return {"bid": None, "ask": None, "source": "none"}


def trades(ticker, t0):
    out = []
    for base in ("/historical/trades", "/markets/trades"):
        cur = ""
        while True:
            d = get(f"{base}?ticker={ticker}&limit=1000&min_ts={t0}" + (f"&cursor={cur}" if cur else ""))
            for t in d.get("trades", []) or []:
                ts = dt.datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp()
                out.append([int(ts), cents(t.get("yes_price_dollars")), "y" if t.get("taker_side") == "yes" else "n",
                            float(t.get("count_fp") or t.get("count") or 0)])
            cur = d.get("cursor") or ""
            if not cur or not d.get("trades"):
                break
        if out:
            break
    out.sort()
    return out


def event(series, day):
    ev = f"{series}-{day:%y}{MON[day.month - 1]}{day:%d}"
    mk = [m for m in (get(f"/historical/markets?event_ticker={ev}&limit=100").get("markets") or []) if m.get("event_ticker") == ev]
    if not mk:
        mk = [m for m in (get(f"/markets?event_ticker={ev}&limit=100").get("markets") or []) if m.get("event_ticker") == ev]
    t0 = int(dt.datetime.combine(day - dt.timedelta(days=1), dt.time(22, 45), PT).timestamp())
    res = {"event": ev, "date": day.isoformat(), "quote_ts": t0, "markets": []}
    for m in mk:
        res["markets"].append({k: m.get(k) for k in ("ticker", "strike_type", "floor_strike", "cap_strike", "result", "expiration_value", "yes_sub_title")}
                              | {"quote": quote_at(series, m["ticker"], t0), "trades": trades(m["ticker"], t0)})
    return ev, res


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    days = [START + dt.timedelta(days=i) for i in range((END - START).days + 1)]
    done_now = 0
    for day in reversed(days):                    # newest first
        for s in SERIES:
            ev = f"{s}-{day:%y}{MON[day.month - 1]}{day:%d}"
            f = OUT / f"{ev}.json.gz"
            if f.exists() or (OUT / f"{ev}.missing").exists():
                continue
            if time.time() > DEADLINE:
                print("time limit; run again to resume")
                sys.exit(3)
            try:
                ev, res = event(s, day)
            except Exception as e:
                print(ev, "ERROR", e, flush=True)
                continue
            if not res["markets"]:
                (OUT / f"{ev}.missing").write_text("no markets\n")
            else:
                with gzip.open(f, "wt") as fh:
                    json.dump(res, fh, separators=(",", ":"))
            done_now += 1
            print(ev, len(res["markets"]), "markets", sum(len(m["trades"]) for m in res["markets"]), "trades", flush=True)
            if done_now % BATCH == 0:
                sys.exit(3)                       # let the workflow commit, then it calls us again
    left = sum(1 for d in days for s in SERIES
               if not (OUT / f"{s}-{d:%y}{MON[d.month - 1]}{d:%d}.json.gz").exists()
               and not (OUT / f"{s}-{d:%y}{MON[d.month - 1]}{d:%d}.missing").exists())
    (OUT / "status.json").write_text(json.dumps({"start": START.isoformat(), "end": END.isoformat(), "left": left,
                                                 "complete": left == 0,
                                                 "at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}))
    print("complete" if left == 0 else f"{left} events left (errors); run again")


if __name__ == "__main__":
    main()
