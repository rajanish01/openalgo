---
name: backtest-data
description: Download and reuse market data for strategy backtests from one shared local repository. Use when fetching OHLC bars or option premiums for a strategy, when broker history is unavailable, too short, or expired and NSE must be used instead, or when adding data to the common backtest repository. Enforces add/update only and never deletes data unless the user explicitly asks.
---

# Backtest data

One repository, `workspace/execution/data/`, shared by every strategy. Strategies
read from it; they do not keep private copies of market data. The repository only
grows: **add or update, never delete**. There is no delete command in any tool
here, and none is to be added. Cleanup happens only when the user explicitly asks
for it.

## What lives where

```
workspace/execution/data/
  bars/<EXCHANGE>/<interval>/<SYMBOL>.parquet
  bars/manifest.json
  nse_options/<INSTRUMENT>/<SYMBOL>/<expiry>/<strike><CE|PE>.parquet
  nse_options/manifest.json
  README.md
```

Every series has a manifest entry with its rows, first and last timestamp, source
and fetch time. Writes are atomic (temp file, then rename). A re-fetch **merges**
by timestamp or date: the new value wins on a duplicate, and every row the new
response does not cover is kept. A short or failed response can never shrink a
file.

## Source order

1. **Broker history first** (`fetch_broker_bars.py`). It is the only source of
   intraday bars, and the only one that knows the symbols the app actually trades.
2. **NSE second, when the broker fails or the contract has expired**
   (`nse_data.py`). The verified NSE fallback is the F&O contract price-volume API:
   daily premium OHLC for expired OPTIDX and OPTSTK contracts. NSE's equity and
   index daily endpoints answered 503 / not-found on 2026-12-15 and are not relied
   on. NSE has no intraday premium history for expired contracts.

## Commands

### Broker bars (intraday or daily)

```bash
docker cp .claude/skills/backtest-data/scripts/fetch_broker_bars.py \
    openalgo-web:/app/tmp/fetch_broker_bars.py
docker exec openalgo-web python /app/tmp/fetch_broker_bars.py \
    --symbols RELIANCE INFY --intervals 5m D \
    --start 2026-01-01 --end 2026-12-15 --out /app/tmp/bars
docker cp openalgo-web:/app/tmp/bars /tmp/bars
uv run python .claude/skills/backtest-data/scripts/ingest_bars.py --source /tmp/bars
```

`ingest_bars.py` prints `+new / updated / total` per series. `--dry-run` shows the
same without writing. It never removes a row or a file.

### NSE option premiums (daily, expired contracts)

```bash
uv run python .claude/skills/backtest-data/scripts/nse_data.py fetch \
    --instrument OPTIDX --symbol NIFTY --expiry 27-JAN-2026 \
    --strike 24000 --option-type CE --from 2025-12-01 --to 2026-01-27
uv run python .claude/skills/backtest-data/scripts/nse_data.py list
```

A second request over a range the cache covers prints `cache hit` and makes no
network call. `--refresh` re-fetches but still merges; it never replaces.

## Reading data in a strategy

```python
DATA = Path(__file__).resolve().parents[1] / "data"
frames = {
    symbol: pd.read_parquet(DATA / "bars" / "NSE" / "5m" / f"{symbol}.parquet")
    for symbol in symbols
}
```

Point the strategy at the repository, never at a private `backtest/bars/` copy.
To bring an existing private copy in, run `ingest_bars.py --source <that folder>`
and then read the repository path. The old copy is not deleted automatically.

## Rules

- Add or update only. Never delete a row, a series, a contract or a file.
- Never replace a file with a shorter range; merge.
- An empty or failed response is not stored. A failure is reported, not treated as
  an empty series.
- Record provenance: source, request range and fetch time in the manifest.
- Keep intraday and daily separate. Option premiums are daily only.
- Inside Docker, the cache must sit on a mounted path. `nse_data.py` refuses the
  container's writable layer, because that copy disappears on rebuild. Backtests
  run on the host and use the host repository.

## Verify

- `nse_data.py list` shows the contract and its row count.
- A repeat fetch says `cache hit`.
- `ingest_bars.py --dry-run` on an already-ingested file reports `+0`.
- The strategy's backtest loads the same row counts it did before the move.

## References

- `references/data-sources.md`: broker limits, NSE endpoints, field meanings and
  what was tested when.
- `references/repository.md`: layout, manifest schema, merge algorithm, no-delete
  policy and the container paths.
