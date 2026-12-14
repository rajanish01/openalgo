# ruff: noqa: T201 (CLI tool: its output is the interface)
"""Fetch broker OHLC bars inside the OpenAlgo container for the shared repository.

The broker session and its keys live in the running container, so this script
runs there. It writes one parquet per symbol and interval to ``--out`` and never
touches the repository, Historify or any database table. Bring the files back to
the host and merge them with ``ingest_bars.py``, which enforces add/update only.

    docker cp .claude/skills/backtest-data/scripts/fetch_broker_bars.py \
        openalgo-web:/app/tmp/fetch_broker_bars.py
    docker exec openalgo-web python /app/tmp/fetch_broker_bars.py \
        --symbols RELIANCE INFY --intervals 5m D \
        --start 2026-01-01 --end 2026-12-15 --out /app/tmp/bars
    docker cp openalgo-web:/app/tmp/bars /tmp/bars
    uv run python .claude/skills/backtest-data/scripts/ingest_bars.py --source /tmp/bars

The broker is read from the stored session, so the script follows whichever
broker is logged in. It publishes that broker's keys for its own process only.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

import pandas as pd

sys.path.insert(0, "/app")

from database.auth_db import decrypt_token  # noqa: E402
from services.history_service import get_history_with_auth  # noqa: E402
from utils.broker_keys import use_broker_keys  # noqa: E402
from utils.logging import get_logger  # noqa: E402

logger = get_logger(__name__)

INTERVALS = ("5m", "15m", "1h", "D")
COLUMNS = ("timestamp", "open", "high", "low", "close", "volume", "oi")


def load_session(db_path: str = "/app/db/openalgo.db") -> tuple[str, str, str | None]:
    """The stored, unrevoked broker session, with that broker's keys published."""
    connection = sqlite3.connect(db_path)
    row = connection.execute(
        "select broker, auth, feed_token from auth where is_revoked=0"
    ).fetchone()
    if row is None:
        raise SystemExit("no unrevoked broker session in the database")
    broker = row[0]
    use_broker_keys(broker)
    token = decrypt_token(row[1])
    feed = decrypt_token(row[2]) if row[2] else None
    return broker, token, feed


def fetch(  # noqa: PLR0913 (one series is six values; callers pass them explicitly)
    broker: str,
    token: str,
    feed: str | None,
    symbol: str,
    exchange: str,
    interval: str,
    start: str,
    end: str,
) -> pd.DataFrame:
    ok, response, code = get_history_with_auth(
        token, feed, broker, symbol, exchange, interval, start, end
    )
    if not ok or code != 200:
        raise RuntimeError(f"{symbol} {interval} {start}..{end}: {response}")
    rows = (response or {}).get("data") or []
    if not rows:
        raise RuntimeError(f"{symbol} {interval} {start}..{end}: broker returned no rows")
    frame = pd.DataFrame(rows)
    frame = frame.sort_values("timestamp").reset_index(drop=True)
    for column in COLUMNS:
        if column not in frame.columns:
            frame[column] = 0.0 if column in {"volume", "oi"} else pd.NA
    frame["symbol"] = symbol
    frame["exchange"] = exchange
    frame["interval"] = interval
    return frame


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--exchange", default="NSE")
    parser.add_argument("--intervals", nargs="+", default=["5m", "D"])
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--out", default="/app/tmp/bars")
    parser.add_argument("--db", default="/app/db/openalgo.db")
    parser.add_argument("--sleep", type=float, default=0.3)
    args = parser.parse_args()

    invalid = [interval for interval in args.intervals if interval not in INTERVALS]
    if invalid:
        raise SystemExit(f"unknown interval(s): {invalid}; use {list(INTERVALS)}")

    broker, token, feed = load_session(args.db)
    print(f"broker {broker}; {len(args.symbols)} symbol(s) x {len(args.intervals)} interval(s)")

    os.makedirs(args.out, exist_ok=True)
    failures: list[str] = []
    for symbol in args.symbols:
        for interval in args.intervals:
            try:
                frame = fetch(
                    broker,
                    token,
                    feed,
                    symbol,
                    args.exchange,
                    interval,
                    args.start,
                    args.end,
                )
            except Exception as error:  # one failed series must not stop the rest
                logger.exception("broker history failed for %s %s", symbol, interval)
                failures.append(str(error))
                print(f"FAILED {symbol} {interval}: {error}")
                continue
            path = os.path.join(args.out, f"{symbol}_{interval}.parquet")
            frame.to_parquet(path, index=False)
            print(f"{symbol:<16} {interval:<4} {len(frame):>6} rows  {path}")
            time.sleep(args.sleep)

    if failures:
        print(f"\n{len(failures)} fetch(es) failed; the files that succeeded are still usable")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
