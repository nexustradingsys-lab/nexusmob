# Mission 04 runtime configuration matrix

This matrix describes the current local implementation after the approved
spot/futures separation and explicit futures-symbol schedule. It supersedes
older deployment-readiness tables where their variable names or identity
requirements differ. It does not approve production values, a calendar
artifact, deployment, or worker startup.

## Mandatory worker/runtime settings

| Setting | Required validation | Value source / approval status |
|---|---|---|
| `MISSION04_DATABASE_PATH` | Non-empty database path. The parent directory must exist and be writable by the worker; use the persistent analysis volume. | The existing deployment layout specifies `/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3`. Confirm the mounted path and access rights as part of a separately approved deployment. |
| `MISSION04_CALENDAR_PATH` | Non-empty path to a readable, valid calendar artifact. | Operator must select an approved NSE calendar artifact and read-only mount. A candidate remains unapproved and must not replace the existing approved artifact without recorded approval. |
| `MISSION04_CALENDAR_MAX_AGE_SECONDS` | Positive integer, maximum `604800` seconds (7 days). | Seven days is the code-enforced ceiling, not an approved freshness choice. Operator must approve the actual value and amendment-review process. |
| `MISSION04_MASTER_MAX_AGE_SECONDS` | Positive integer seconds. Used for instrument-master freshness checks. | Kite instrument-master refresh guidance supports a daily refresh process but does not establish a numeric expiry. Operator must approve a value consistent with the production refresh schedule. |
| `MISSION04_QUOTE_MAX_AGE_SECONDS` | Positive integer seconds. Applied to spot and futures quotes. Stale and future-dated quotes are rejected using the clock-skew allowance. | The worker checks futures CMP every 30 seconds, which is an architectural cadence, not proof that a 30-second source-age threshold is safe. Validate observed Kite timestamps and approve the value. |
| `MISSION04_QUOTE_CLOCK_SKEW_SECONDS` | Non-negative integer seconds. | Must be approved against host time-synchronization evidence and observed API timestamps. No production value is currently approved. |
| `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE` | Non-empty, traceable source reference for regular NSE session boundaries. | Supply the approved official NSE source/circular reference and record operator approval. |
| `REQUEST_TIMEOUT_SECONDS` | Integer from 1 through 15 seconds for bounded Kite requests. | Existing application default is `10`; retain it unless a separately approved latency policy requires otherwise. |

`MISSION04_DATABASE_PATH` is consumed by the worker CLI. The remaining
`MISSION04_*` policy values are loaded by the shared runtime configuration.
All blank example values intentionally fail closed; this matrix is not a
production `.env` patch.

## Fixed or data-derived policy (not environment settings)

| Policy | Current behavior |
|---|---|
| Spot identity | Fixed to NSE / `NIFTY 50` / token `256265`; any mismatch fails validation. |
| Futures selection | IST calendar day 1–20 selects the current month; day 21 onward selects the next month, using only the approved mapping in `app/mission04/futures_contract_schedule.py`. Dates outside that mapping fail closed. |
| Futures identity and sizing | Resolve the exact mapped symbol. Validate exact symbol, NFO exchange/segment, FUT type, mapped expiry month, unexpired status, token, positive lot size, and positive tick size. Lot/tick values come from the matching Kite master record; no symbol fallback or configured tick override is used. |
| Candle timestamp semantics | Adapter accepts the verified candle-open timestamp convention. API source timestamps retain their timezone information; internal timestamps normalize to aware Asia/Kolkata values. Naive source timestamps are rejected; there is no timezone fallback setting. |
| Indicator history | Only 15-minute spot candles are used. Warm-up is bounded by the current trading session and requires the completed source candles needed for DWMA(10); no broad maximum-history environment setting remains. Missing intervals are not bridged. |
| Calendar role | The calendar validates trading days, holidays, special sessions, session boundaries, and the trading window. It does not select futures contracts. |

The removed `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS`,
`MISSION04_PRICE_TICK`, `MISSION04_MAX_HISTORY_RANGE_SECONDS`,
`MISSION04_CANDLE_TIMESTAMP_SEMANTICS`, and
`MISSION04_NAIVE_TIMESTAMP_TIMEZONE` variables must not be reintroduced to
configure the new architecture. Kite `underlying` and `contract_cycle` master
fields are not required for contract selection.

## Separate diagnostic authorization

The HTTP market-data diagnostic still requires its operator authorization
secret and private-network access. This diagnostic-only credential is not a
worker strategy setting. Kite credentials and session state continue to use
the existing secret/session mechanisms; this document contains no credential
values.

The shared Kite provider prepares an immutable Mission 04 master during each
instrument refresh. Diagnostic requests reuse that snapshot and its indexes;
missing, failed, future-dated, and stale snapshots fail closed without a Kite
master download. Refresh preparation is synchronous and may increase startup
or refresh latency. The diagnostic retains its 45-second deadline and reports
per-stage timings, including snapshot acquisition. This does not authorize
worker startup or replace production-scale deployment validation.
