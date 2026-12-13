# kalshi-weather-data

Weather forecasts and observations for Kalshi's daily temperature markets (highs: Boston, Los Angeles, New York,
Chicago, Miami, Phoenix; lows: New York, Atlanta). Read-only: free weather data and public Kalshi market data.
Never signs in, never trades.

## Jobs (GitHub Actions)

| Workflow | When (UTC) | Script | Writes |
| --- | --- | --- | --- |
| Nightly forecast data (`nightly.yml`) | 04:35 / 05:35 | `fetch_forecasts.py` | `data/latest/forecast.json`, `kalshi.json`, `data/archive/<date>/` |
| Overnight forecast updates (`overnight.yml`) | about hourly, 00:15-08:45 | `fetch_forecasts.py` | `data/overnight/<date>/`, `data/latest/forecast_overnight.json` |
| Live same-day data (`live.yml`) | 08:30-02:00, every 10 min | `fetch_live.py` | `data/latest/forecast_am.json`, `live.json` (observations + latest model curves) |
| Backfill past forecasts (`backfill.yml`) | manual | `backfill_forecasts.py` | `data/backfill/daily_forecasts.csv` (Sep-Dec 2026, Open-Meteo previous runs) |

Forecasts come from 11 Open-Meteo models plus ensembles (free API, personal research use). Daily highs follow
the NWS climate day: midnight to midnight local standard time.

## Research status (Dec 2026)

- Quoting both sides around the market price lost money on all 47 test days.
- Quoting around our own blended forecast lost 3-6c per contract: the market beat the forecast in every time window.
- The collectors still run and the data stays useful for research, but no weather strategy is being paper traded.
