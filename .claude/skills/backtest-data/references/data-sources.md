# Data sources

Tested 2026-12-15 on the host, with the running `openalgo-web` container for broker
history.

## 1. Broker history (first choice)

`scripts/fetch_broker_bars.py` runs **inside** the container because the broker
session and its keys live there. It reads the unrevoked session from
`/app/db/openalgo.db`, publishes that broker's keys for its own process, and calls
`services.history_service.get_history_with_auth`.

Known limits, measured on the Shoonya session:

| | |
|---|---|
| 5-minute history | starts 2026-02-16 (about 10 months, 15,166 bars per symbol) |
| Daily history | about 726 bars |
| Symbols | whatever the broker master holds; TATAMOTORS had no NSE row |
| Intervals | `5m`, `15m`, `1h`, `D` (the fetcher rejects others) |

A broker failure is reported per symbol and interval; the files that succeeded are
still ingestable. An empty response is a failure, not an empty series.

## 2. NSE option premiums (fallback)

The broker drops expired contracts from its master (`SymToken.query.delete()` and a
wholesale re-import), so it cannot serve their premium history. NSE can.

```
GET https://www.nseindia.in/api/historicalOR/foCPV
    ?from=01-12-2025&to=27-01-2026
    &instrumentType=OPTIDX|OPTSTK
    &symbol=NIFTY
    &year=2026
    &expiryDate=27-JAN-2026
    &optionType=CE|PE
    &strikePrice=24000
```

- `www.nseindia.in` answers; `www.nseindia.com` redirects to it.
- Headers: `accept: */*`, a browser `user-agent`, and the report page as
  `referer`. No cookies were needed in testing; the script warms cookies and
  retries if a host refuses.
- One row per trading day per contract, for **expired** contracts included.
- Daily only. There is no intraday premium history for an expired contract.

Fields used (NSE `FH_*` to repository column):

| NSE | Repository |
|---|---|
| `FH_TIMESTAMP` | `date` |
| `FH_OPENING_PRICE` | `open` |
| `FH_TRADE_HIGH_PRICE` | `high` |
| `FH_TRADE_LOW_PRICE` | `low` |
| `FH_CLOSING_PRICE` | `close` |
| `FH_LAST_TRADED_PRICE` | `last` |
| `FH_PREV_CLS` | `prev_close` |
| `FH_TOT_TRADED_QTY` | `volume` |
| `FH_TOT_TRADED_VAL` | `traded_value` (as reported) |
| `FH_OPEN_INT` | `oi` |
| `FH_CHANGE_IN_OI` | `oi_change` |
| `FH_MARKET_LOT` | `lot` |
| `FH_UNDERLYING_VALUE` | `underlying` |

`FH_SETTLE_PRICE` is **not** used: in the tested replies it repeated the
underlying value rather than the contract's settlement price.

Verified examples (39 rows each, 2025-12-01 to 2026-01-27):

- `OPTIDX` NIFTY 24000 CE, expiry 27-JAN-2026
- `OPTIDX` BANKNIFTY 58000 CE, expiry 27-JAN-2026
- `OPTSTK` RELIANCE 1400 CE, expiry 27-JAN-2026

The API answers `{"data": []}` both for a contract that never traded and for a
throttled request, so an empty answer is never cached; run the fetch again later.

## 3. NSE equity and index daily bars (not available)

Tried on 2026-12-15 and rejected for now:

| Endpoint | Answer |
|---|---|
| `api/historical/cm/equity?symbol=RELIANCE&series=["EQ"]` | 503 Service Unavailable |
| `api/historicalOR/equity?...` | redirect to `/not-found` |
| `api/historicalOR/indices?...` | redirect to `/not-found` |
| `api/historical/cm/indices?...` | 503 Service Unavailable |

So underlying daily bars remain a broker fetch. If these endpoints start working,
add them behind the same merge/manifest policy rather than writing a second cache.

## 4. What this does not give

- Intraday option premiums for expired contracts. An intraday option backtest must
  price the premium from the underlying's path, with implied volatility calibrated
  from the daily closes, or forward-collect it.
- A strike grid. NSE needs an exact strike; probe candidates and cache what exists.
- Settlement prices. Do not read `FH_SETTLE_PRICE`.
