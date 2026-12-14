# Shared backtest data

One market-data repository for every strategy under `workspace/execution/`.
Strategies read from here; they do not keep private copies.

```
bars/<EXCHANGE>/<interval>/<SYMBOL>.parquet     broker OHLC bars
nse_options/...                                 NSE daily option premiums
*/manifest.json                                 rows, coverage, source, fetch time
```

The repository only grows: **add or update, never delete**. Cleanup happens only
when the user explicitly asks for it.

Tools and the full procedure: `.claude/skills/backtest-data/`.

- Broker bars: `fetch_broker_bars.py` in the container, then `ingest_bars.py` on
  the host.
- Expired option premiums: `nse_data.py` (NSE `historicalOR/foCPV`).
- NSE equity/index daily endpoints were unavailable on 2026-12-15; use the broker
  for underlying bars.
