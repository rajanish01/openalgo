# The shared backtest repository

## Layout

```
workspace/execution/data/
  bars/
    NSE/
      5m/RELIANCE.parquet
      D/RELIANCE.parquet
    manifest.json
  nse_options/
    OPTIDX/NIFTY/2026-01-27/24000CE.parquet
    OPTIDX/NIFTY/2026-01-27/24000CE.json
    manifest.json
  README.md
```

- `bars/<EXCHANGE>/<interval>/<SYMBOL>.parquet`: one file per series. The
  interval is part of the path, never mixed inside a file.
- `nse_options/...`: one file per contract, plus a JSON sidecar with the same
  name.
- Manifests are the index: rows, first and last timestamp, source and fetch time.

## Merge, never replace

Both the bar ingest and the NSE fetch follow the same rule:

1. Read what is already stored.
2. Combine it with the new rows.
3. On a duplicate timestamp or date, **keep the new row** (this is the "update").
4. Keep every stored row the new response does not cover.
5. Write atomically: temp file, then `os.replace`.

Consequences:

- A short response, a failed request or a narrower date range can never delete
  history.
- Re-running an import is safe: it reports `+0` new rows and updates the values of
  the rows it covers.
- A correction to a wrong value is an update to that date, not a new file.

`ingest_bars.py` prints `+new / updated / total` per series and supports
`--dry-run` for a rehearsal.

## No delete, by design

There is **no delete command** in `nse_data.py` or `ingest_bars.py`, and one is not
to be added. Removing a series, a contract or a whole source happens only when the
user explicitly asks for it, by hand, and the manifest entry is removed in the same
pass so the index never points at a missing file.

Do not "clean up" old data because a strategy no longer uses it. Another strategy
may, and a backtest must be reproducible.

## Manifests

`bars/manifest.json`:

```json
{
  "version": 1,
  "series": {
    "NSE:5m:RELIANCE": {
      "file": "NSE/5m/RELIANCE.parquet",
      "rows": 15166,
      "first": "2026-02-16T09:15:00+05:30",
      "last": "2026-12-11T15:25:00+05:30",
      "updated_at": "2026-12-15T10:00:00+05:30"
    }
  }
}
```

`nse_options/manifest.json`:

```json
{
  "version": 1,
  "contracts": {
    "OPTIDX:NIFTY:2026-01-27:24000:CE": {
      "file": "OPTIDX/NIFTY/2026-01-27/24000CE.parquet",
      "rows": 39,
      "first_date": "2025-12-01",
      "last_date": "2026-01-27",
      "requested_from": "2025-12-01",
      "requested_to": "2026-01-27",
      "fetched_at": "2026-12-15T09:00:00+05:30",
      "url": "..."
    }
  }
}
```

`requested_from`/`requested_to` is the coverage the tool has asked for, which can
be wider than the rows actually returned (a contract does not trade every day).

## Where the repository lives, and Docker

- The repository is on the **host** at `<repo>/workspace/execution/data/`. It is
  gitignored and survives container restarts and image rebuilds.
- The container's image excludes `workspace/`, so the container does **not** see
  this repository today. Backtests run on the host, so that is the normal path.
- If a container-side script needs the data, either:
  - set `OPENALGO_NSE_CACHE=/app/db/nse_options` for the NSE tool, which persists
    in the `openalgo_db` volume but is not visible to host backtests, or
  - ask for a bind mount, which is the only way host and container share one copy:

    ```yaml
    volumes:
      - ./workspace/execution/data:/app/workspace/execution/data
    ```

  A compose change is a framework change: get approval before editing it.

`nse_data.py` refuses to write to the container's writable layer, so a container
run that forgets the mount fails loudly instead of losing data on rebuild.

## Adding a new source

Follow the same shape: a script that fetches one series, merges into the existing
file, writes atomically, and updates a manifest. No replacement, no deletion, no
second cache with a different layout.
