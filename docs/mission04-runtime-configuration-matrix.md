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
| `MISSION04_PREVIOUS_CALENDAR_PATH` | Optional path to a readable, verified previous-year calendar artifact. | Required when the 16-calendar-day indicator lookback crosses into the previous year. If missing or invalid, history validation fails closed. |
| `MISSION04_CONTRACT_METADATA_PATH` | Path to a small, readable operator-supplied contract file. | Supply the reviewed file through the existing read-only calendar mount. Missing, malformed, future-dated, or expired selected contract data fails closed. |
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
| Futures identity and sizing | Validate the exact approved symbol, NFO exchange/segment, FUT type, expiry, lot size, and tick size from the small operator-supplied file. Per operator approval, entries remain valid until contract expiry without periodic age checks; the operator must update the file when exchange details change. A targeted Kite quote supplies and checks the token. No catalogue or symbol fallback is used. |
| Candle timestamp semantics | Adapter accepts the verified candle-open timestamp convention. API source timestamps retain their timezone information; internal timestamps normalize to aware Asia/Kolkata values. Naive source timestamps are rejected; there is no timezone fallback setting. |
| Indicator history | Only 15-minute spot candles are used. Fetch up to 16 calendar days of completed history, validate each session against its calendar and require complete session coverage. Validated previous sessions warm Heikin Ashi and DWMA(10); the entry pair must remain consecutive within today's session. Missing or unverified intervals fail closed. |
| Calendar role | The calendar validates trading days, holidays, special sessions, session boundaries, and the trading window. It does not select futures contracts. There is no calendar age limit; the operator reviews and updates the artifact manually. Missing, malformed, future-dated, out-of-range, or unclassified dates still fail closed. |

The removed `MISSION04_CALENDAR_MAX_AGE_SECONDS`, `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS`,
`MISSION04_PRICE_TICK`, `MISSION04_MAX_HISTORY_RANGE_SECONDS`, `MISSION04_MASTER_MAX_AGE_SECONDS`,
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

The diagnostic reads the small contract file and requests only the selected
futures quote and NIFTY 50 spot data. It does not depend on the shared scanner's
instrument catalogue. The 45-second deadline and per-stage timings remain.
Kite's full quote endpoint is required for source timestamps. Its naive REST
`timestamp` is interpreted as IST based on the spot and futures REST/WebSocket
comparison documented in the worker guide. Missing, stale, future-dated, and
other unverified naive timestamps remain rejected. This does not authorize
worker startup or replace production-scale deployment validation.
