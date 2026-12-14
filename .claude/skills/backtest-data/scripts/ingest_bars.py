# ruff: noqa: T201 (CLI tool: its output is the interface)
"""Merge fetched OHLC bar files into the shared backtest repository.

The repository is common to every strategy and only grows: a merge adds timestamps
it has not seen and updates the values of timestamps it has, and it never removes a
row, a series or a file. There is no delete option. Cleanup happens only when the
user explicitly asks for it.

    uv run python .claude/skills/backtest-data/scripts/ingest_bars.py --source /tmp/bars

Files are named ``<SYMBOL>_<interval>.parquet`` (``RELIANCE_5m.parquet``) or carry
``symbol`` and ``interval`` columns. The repository layout is::

    workspace/execution/data/bars/<EXCHANGE>/<interval>/<SYMBOL>.parquet
    workspace/execution/data/bars/manifest.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

FILENAME = re.compile(r"^(?P<symbol>.+)_(?P<interval>1m|3m|5m|10m|15m|30m|1h|D)\.parquet$")
REQUIRED = ("timestamp", "open", "high", "low", "close")
BASE_COLUMNS = [
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "oi",
    "symbol",
    "exchange",
    "interval",
]


def repo_root() -> Path:
    """The OpenAlgo repository root, found by walking up to ``pyproject.toml``."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    raise RuntimeError("could not find the repository root (pyproject.toml)")


def _epoch_seconds(series: pd.Series) -> pd.Series:
    """Timestamps as epoch seconds, whatever shape the broker delivered."""
    if pd.api.types.is_numeric_dtype(series):
        return series.astype("int64")
    stamps = pd.to_datetime(series)
    if stamps.dt.tz is None:
        stamps = stamps.dt.tz_localize("Asia/Kolkata")
    return (stamps.astype("int64") // 1_000_000_000).astype("int64")


def _read(path: Path, exchange: str, interval_override: str | None) -> pd.DataFrame:
    frame = pd.read_parquet(path).copy()
    missing = [column for column in REQUIRED if column not in frame.columns]
    if missing:
        raise ValueError(f"missing column(s): {missing}")

    match = FILENAME.match(path.name)
    if "symbol" not in frame.columns or frame["symbol"].isna().all():
        if match is None:
            raise ValueError("no symbol column and the filename does not name one")
        frame["symbol"] = match.group("symbol")
    frame["symbol"] = frame["symbol"].astype(str)

    if "interval" not in frame.columns or frame["interval"].isna().all():
        interval = interval_override or (match.group("interval") if match else None)
        if interval is None:
            raise ValueError("no interval column and the filename does not name one")
        frame["interval"] = interval
    frame["interval"] = frame["interval"].astype(str)

    if "exchange" not in frame.columns or frame["exchange"].isna().all():
        frame["exchange"] = exchange
    frame["exchange"] = frame["exchange"].astype(str)

    if "volume" not in frame.columns:
        frame["volume"] = 0.0
    if "oi" not in frame.columns:
        frame["oi"] = 0.0

    frame["timestamp"] = _epoch_seconds(frame["timestamp"])
    frame = frame[BASE_COLUMNS].sort_values("timestamp").reset_index(drop=True)
    return frame


def _merge(existing: pd.DataFrame | None, incoming: pd.DataFrame) -> tuple[pd.DataFrame, int, int]:
    """Add unseen timestamps, update seen ones, drop nothing."""
    incoming = incoming.sort_values("timestamp").reset_index(drop=True)
    if existing is None or existing.empty:
        return incoming, len(incoming), 0
    known = set(existing["timestamp"].tolist())
    new_rows = int((~incoming["timestamp"].isin(known)).sum())
    updated_rows = len(incoming) - new_rows
    combined = pd.concat([existing, incoming], ignore_index=True)
    combined = combined.drop_duplicates(subset=["timestamp"], keep="last")
    combined = combined.sort_values("timestamp").reset_index(drop=True)
    return combined, new_rows, updated_rows


def _write_frame(path: Path, frame: pd.DataFrame) -> None:
    temporary = path.with_suffix(".parquet.tmp")
    frame.to_parquet(temporary, index=False)
    temporary.replace(path)


def _write_json(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _ist(value: int) -> str:
    stamp = pd.to_datetime(value, unit="s", utc=True).tz_convert("Asia/Kolkata")
    return stamp.isoformat(timespec="seconds")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="directory of parquet files")
    parser.add_argument("--exchange", default="NSE")
    parser.add_argument("--interval", default=None, help="interval for files without one")
    parser.add_argument(
        "--repo",
        default=None,
        help="repository root (default: workspace/execution/data/bars)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    source = Path(args.source)
    if not source.is_dir():
        raise SystemExit(f"source is not a directory: {source}")
    repo = (
        Path(args.repo) if args.repo else repo_root() / "workspace" / "execution" / "data" / "bars"
    )
    repo.mkdir(parents=True, exist_ok=True)

    files = sorted(source.glob("*.parquet"))
    if not files:
        raise SystemExit(f"no parquet files under {source}")

    manifest_path = repo / "manifest.json"
    manifest = _read_json(manifest_path)
    manifest.setdefault("version", 1)
    manifest.setdefault("series", {})

    failures: list[str] = []
    for path in files:
        try:
            incoming = _read(path, args.exchange, args.interval)
        except (ValueError, OSError) as error:
            failures.append(f"{path.name}: {error}")
            print(f"FAILED {path.name}: {error}")
            continue

        symbol = incoming["symbol"].iloc[0]
        interval = incoming["interval"].iloc[0]
        exchange = incoming["exchange"].iloc[0]
        target = repo / exchange / interval / f"{symbol}.parquet"

        existing = pd.read_parquet(target) if target.exists() else None
        merged, new_rows, updated_rows = _merge(existing, incoming)
        key = f"{exchange}:{interval}:{symbol}"
        print(f"{key:<28} +{new_rows:<6} updated {updated_rows:<6} total {len(merged):<7} {target}")
        if args.dry_run:
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        _write_frame(target, merged)
        manifest["series"][key] = {
            "file": str(target.relative_to(repo)),
            "rows": len(merged),
            "first": _ist(int(merged["timestamp"].min())),
            "last": _ist(int(merged["timestamp"].max())),
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    if not args.dry_run:
        _write_json(manifest_path, manifest)

    if failures:
        print(f"\n{len(failures)} file(s) failed; the rest were merged")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
