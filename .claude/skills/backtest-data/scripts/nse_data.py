# ruff: noqa: T201 (CLI tool: its output is the interface)
"""NSE historical F&O option prices for the shared backtest repository.

The broker drops expired contracts from its master, so option premium history for
a trade that has already expired cannot be fetched through OpenAlgo. NSE's own
report API serves it: one row per trading day per contract, for expired OPTIDX
and OPTSTK contracts.

This module fetches one contract at a time and caches it under
``workspace/execution/data/nse_options/``, keyed by instrument, symbol, expiry,
strike and option type, with a JSON sidecar and a manifest. A request for a range
the cache already covers is served from disk without a network call.

The repository only grows. A fetch **merges** into what is already stored: rows
for dates in the new response are updated in place, rows for dates the response
does not cover are kept, and no file or contract is ever deleted. There is no
delete command; cleanup happens only when the user explicitly asks for it.

Persistence
-----------
The cache is inside the repository's ``workspace/``, which is gitignored and lives
on the host disk. The OpenAlgo app runs in Docker and its image excludes
``workspace/``, so the container cannot see this cache. If a script inside the
container needs the data, point ``OPENALGO_NSE_CACHE`` at a mounted directory
(for example ``/app/db/nse_options``) or bind-mount the host cache. The module
refuses to write to the container's writable layer, because that copy disappears
when the container is rebuilt.

Data shape
----------
Daily bars only. NSE does not serve intraday premium history for expired
contracts, so an intraday option backtest has to price the premium from the
underlying's path (delta/IV) rather than read it bar by bar.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from http.cookiejar import CookieJar
from pathlib import Path

import pandas as pd


def _repo_root() -> Path:
    """The OpenAlgo repository root, found by walking up to ``pyproject.toml``."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    raise RuntimeError("could not find the repository root (pyproject.toml)")


REPO_ROOT = _repo_root()
DEFAULT_CACHE = REPO_ROOT / "workspace" / "execution" / "data" / "nse_options"

REPORT_PAGE = "https://www.nseindia.in/report-detail/fo_eq_security"
API_HOSTS = (
    "https://www.nseindia.in/api/historicalOR/foCPV",
    "https://www.nseindia.com/api/historicalOR/foCPV",
)
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
HEADERS = {
    "accept": "*/*",
    "accept-language": "en-GB,en;q=0.8",
    "referer": REPORT_PAGE,
    "user-agent": USER_AGENT,
}

_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

_COLUMNS = {
    "FH_TIMESTAMP": "date",
    "FH_OPENING_PRICE": "open",
    "FH_TRADE_HIGH_PRICE": "high",
    "FH_TRADE_LOW_PRICE": "low",
    "FH_CLOSING_PRICE": "close",
    "FH_LAST_TRADED_PRICE": "last",
    "FH_PREV_CLS": "prev_close",
    "FH_TOT_TRADED_QTY": "volume",
    "FH_TOT_TRADED_VAL": "traded_value",
    "FH_OPEN_INT": "oi",
    "FH_CHANGE_IN_OI": "oi_change",
    "FH_MARKET_LOT": "lot",
    "FH_UNDERLYING_VALUE": "underlying",
}

_FRAME_COLUMNS = [
    "date",
    "open",
    "high",
    "low",
    "close",
    "last",
    "prev_close",
    "volume",
    "traded_value",
    "oi",
    "oi_change",
    "lot",
    "underlying",
    "instrument",
    "symbol",
    "expiry",
    "strike",
    "option_type",
]


def parse_date(value: str) -> date:
    """Read ``2025-12-01``, ``01-12-2025`` or ``27-JAN-2026``."""
    text = value.strip()
    parts = text.replace("/", "-").split("-")
    if len(parts) == 3 and parts[1][:3].upper() in _MONTHS:
        day, month, year = parts
        return date(int(year), _MONTHS[month[:3].upper()], int(day))
    for pattern in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date {value!r}; use 2025-12-01 or 01-DEC-2025")


def _api_date(value: date) -> str:
    return value.strftime("%d-%m-%Y")


def _api_expiry(value: date) -> str:
    return value.strftime("%d-%b-%Y").upper()


def contract_key(
    instrument: str, symbol: str, expiry: date, strike: float, option_type: str
) -> str:
    return (
        f"{instrument.upper()}:{symbol.upper()}:{expiry.isoformat()}:"
        f"{strike:g}:{option_type.upper()}"
    )


def cache_root() -> Path:
    """The cache directory, creating it and refusing an ephemeral container path."""
    override = os.environ.get("OPENALGO_NSE_CACHE")
    root = Path(override).expanduser() if override else DEFAULT_CACHE
    root.mkdir(parents=True, exist_ok=True)
    refuse_ephemeral(root)
    return root


def refuse_ephemeral(root: Path, in_container: bool | None = None) -> None:
    """Inside Docker, a path on the image's writable layer dies with the container."""
    if in_container is None:
        in_container = Path("/.dockerenv").exists()
    if not in_container:
        return
    if root.stat().st_dev == Path("/").stat().st_dev:
        raise SystemExit(
            f"refusing to cache under {root}: inside the container this is the "
            "image's writable layer and is lost when the container is rebuilt. "
            "Set OPENALGO_NSE_CACHE to a mounted directory (for example "
            "/app/db/nse_options) or bind-mount the host workspace."
        )


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def _read_json(opener: urllib.request.OpenerDirector, url: str) -> dict:
    request = urllib.request.Request(url, headers=HEADERS)
    with opener.open(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _fetch_payload(query: dict) -> dict:
    """Try each NSE host, retrying with a cookie warm-up before giving up."""
    opener = _opener()
    last_error: Exception | None = None
    for host in API_HOSTS:
        url = f"{host}?{urllib.parse.urlencode(query)}"
        for attempt in range(3):
            try:
                payload = _read_json(opener, url)
                if "data" not in payload:
                    raise RuntimeError(f"NSE answered without a data key: {url}")
                return payload
            except (
                urllib.error.HTTPError,
                urllib.error.URLError,
                TimeoutError,
                json.JSONDecodeError,
                RuntimeError,
            ) as error:
                last_error = error
                time.sleep(1 + attempt)
                try:
                    opener.open(
                        urllib.request.Request(REPORT_PAGE, headers=HEADERS),
                        timeout=30,
                    ).read()
                except (urllib.error.URLError, OSError):
                    # The page warm-up is best effort; the API attempt is what matters.
                    pass
    raise RuntimeError(f"NSE request failed: {last_error}")


def _frame(
    payload: dict,
    instrument: str,
    symbol: str,
    expiry: date,
    strike: float,
    option_type: str,
) -> pd.DataFrame:
    rows = payload.get("data") or []
    if not rows:
        return pd.DataFrame(columns=_FRAME_COLUMNS)
    frame = pd.DataFrame(rows).rename(columns=_COLUMNS)
    frame = frame[[column for column in _COLUMNS.values() if column in frame.columns]].copy()
    frame["date"] = pd.to_datetime(frame["date"], format="%d-%b-%Y")
    for column in _COLUMNS.values():
        if column != "date" and column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["instrument"] = instrument.upper()
    frame["symbol"] = symbol.upper()
    frame["expiry"] = pd.Timestamp(expiry)
    frame["strike"] = float(strike)
    frame["option_type"] = option_type.upper()
    frame = frame.sort_values("date").reset_index(drop=True)
    return frame[_FRAME_COLUMNS]


def _merge(existing: pd.DataFrame | None, incoming: pd.DataFrame) -> pd.DataFrame:
    """Add new dates and update overlapping ones; never drop a stored date."""
    if existing is None or existing.empty:
        return incoming
    if incoming.empty:
        return existing
    combined = pd.concat([existing, incoming], ignore_index=True)
    combined = combined.drop_duplicates(subset=["date"], keep="last")
    return combined.sort_values("date").reset_index(drop=True)


def _write_frame(path: Path, frame: pd.DataFrame) -> None:
    temporary = path.with_suffix(".parquet.tmp")
    frame.to_parquet(temporary, index=False)
    os.replace(temporary, path)


def _write_json(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _read_json_file(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _update_manifest(root: Path, key: str, entry: dict) -> None:
    manifest_path = root / "manifest.json"
    manifest = _read_json_file(manifest_path)
    manifest.setdefault("version", 1)
    manifest.setdefault("contracts", {})[key] = entry
    _write_json(manifest_path, manifest)


def _slice(frame: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    if frame.empty:
        return frame
    days = frame["date"].dt.date
    return frame[(days >= start) & (days <= end)].reset_index(drop=True)


def fetch(  # noqa: PLR0913 (a contract is five values; callers pass them explicitly)
    instrument: str,
    symbol: str,
    expiry: str | date,
    strike: float,
    option_type: str,
    start: str | date | None = None,
    end: str | date | None = None,
    refresh: bool = False,
) -> tuple[pd.DataFrame, bool]:
    """Daily premium bars for one contract, from the cache when it covers the range.

    Returns the frame and whether it came from the cache. A fetch merges into the
    stored file, so a short or failed response can never shrink it. An empty answer
    is never cached: NSE reports a throttled request and a contract that never
    traded the same way, so an empty result is retried rather than trusted.
    """
    instrument = instrument.upper()
    symbol = symbol.upper()
    option_type = option_type.upper()
    if instrument not in {"OPTIDX", "OPTSTK"}:
        raise ValueError(f"instrument is OPTIDX or OPTSTK, got {instrument!r}")
    if option_type not in {"CE", "PE"}:
        raise ValueError(f"option type is CE or PE, got {option_type!r}")
    if strike <= 0:
        raise ValueError(f"strike must be positive, got {strike}")

    expiry_day = expiry if isinstance(expiry, date) else parse_date(expiry)
    start_day = (
        start
        if isinstance(start, date)
        else parse_date(start)
        if start
        else expiry_day.replace(day=1)
    )
    end_day = end if isinstance(end, date) else parse_date(end) if end else expiry_day
    if start_day > end_day:
        raise ValueError(f"start {start_day} is after end {end_day}")

    root = cache_root()
    key = contract_key(instrument, symbol, expiry_day, strike, option_type)
    directory = root / instrument / symbol / expiry_day.isoformat()
    directory.mkdir(parents=True, exist_ok=True)
    data_path = directory / f"{strike:g}{option_type}.parquet"
    meta_path = data_path.with_suffix(".json")

    existing = None
    old_from = None
    old_to = None
    if data_path.exists():
        meta = _read_json_file(meta_path) if meta_path.exists() else {}
        try:
            old_from = parse_date(meta["requested_from"])
            old_to = parse_date(meta["requested_to"])
        except (KeyError, ValueError):
            old_from = old_to = None
        if not refresh and old_from and old_to and old_from <= start_day and old_to >= end_day:
            frame = pd.read_parquet(data_path)
            return _slice(frame, start_day, end_day), True
        existing = pd.read_parquet(data_path)

    fetch_from = min(start_day, old_from) if old_from else start_day
    fetch_to = min(max(end_day, old_to) if old_to else end_day, expiry_day)
    query = {
        "from": _api_date(fetch_from),
        "to": _api_date(fetch_to),
        "instrumentType": instrument,
        "symbol": symbol,
        "year": expiry_day.year,
        "expiryDate": _api_expiry(expiry_day),
        "optionType": option_type,
        "strikePrice": f"{strike:g}",
    }
    payload = _fetch_payload(query)
    incoming = _frame(payload, instrument, symbol, expiry_day, strike, option_type)
    if incoming.empty:
        return incoming, False

    frame = _merge(existing, incoming)
    coverage_from = min(fetch_from, old_from) if old_from else fetch_from
    coverage_to = max(fetch_to, old_to) if old_to else fetch_to
    _write_frame(data_path, frame)
    entry = {
        "key": key,
        "file": str(data_path.relative_to(root)),
        "rows": len(frame),
        "first_date": frame["date"].min().date().isoformat(),
        "last_date": frame["date"].max().date().isoformat(),
        "requested_from": coverage_from.isoformat(),
        "requested_to": coverage_to.isoformat(),
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "url": f"{API_HOSTS[0]}?{urllib.parse.urlencode(query)}",
    }
    _write_json(meta_path, entry)
    _update_manifest(root, key, entry)
    return _slice(frame, start_day, end_day), False


def _print_manifest(root: Path) -> None:
    manifest = _read_json_file(root / "manifest.json")
    contracts = manifest.get("contracts", {})
    if not contracts:
        print(f"no contracts cached under {root}")
        return
    print(f"{'contract':<44} {'rows':>5} {'first':>12} {'last':>12}  fetched")
    for key, entry in sorted(contracts.items()):
        print(
            f"{key:<44} {entry.get('rows', 0):>5} {entry.get('first_date', ''):>12} "
            f"{entry.get('last_date', ''):>12}  {entry.get('fetched_at', '')}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_parser = subparsers.add_parser("fetch", help="fetch one contract into the cache")
    fetch_parser.add_argument("--instrument", required=True, choices=["OPTIDX", "OPTSTK"])
    fetch_parser.add_argument("--symbol", required=True)
    fetch_parser.add_argument("--expiry", required=True, help="27-JAN-2026")
    fetch_parser.add_argument("--strike", required=True, type=float)
    fetch_parser.add_argument("--option-type", required=True, choices=["CE", "PE"])
    fetch_parser.add_argument("--from", dest="start", default=None, help="2025-12-01")
    fetch_parser.add_argument("--to", dest="end", default=None, help="2026-01-27")
    fetch_parser.add_argument("--refresh", action="store_true")

    subparsers.add_parser("list", help="list cached contracts")

    args = parser.parse_args(argv)
    if args.command == "list":
        _print_manifest(cache_root())
        return 0

    frame, from_cache = fetch(
        args.instrument,
        args.symbol,
        args.expiry,
        args.strike,
        args.option_type,
        args.start,
        args.end,
        refresh=args.refresh,
    )
    status = "cache hit" if from_cache else "fetched"
    if frame.empty:
        print(f"{status}: no rows (not cached)")
        return 1
    root = cache_root()
    key = contract_key(
        args.instrument, args.symbol, parse_date(args.expiry), args.strike, args.option_type
    )
    print(
        f"{status}: {key}  rows {len(frame)}  "
        f"{frame['date'].min().date()} to {frame['date'].max().date()}  "
        f"({root / args.instrument.upper() / args.symbol.upper() / parse_date(args.expiry).isoformat()})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
