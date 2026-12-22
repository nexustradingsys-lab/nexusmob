# Mission 04 and 05 paper-worker operations

The workers are separate CLI processes with independent ledgers and leases.
Neither starts FastAPI or has a broker order interface. The Compose services
use `restart: unless-stopped`, so previously created services start in standby
when Docker starts, except when an operator has manually stopped them.

## Runtime requirements

- Set `MISSION04_DATABASE_PATH` explicitly. The Compose service stores the
  SQLite database at
  `/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3` on the
  existing persistent `analysis-runs` volume.
- Set `MISSION05_DATABASE_PATH` to a separate SQLite file. The Compose service
  uses `/var/lib/nexus-mobile/analysis/runs/mission05/mission05.sqlite3`.
  Mission 05 refuses an existing database without its own ledger identity.
- Both Compose workers use the same `MISSION_KITE_QUOTE_LIMITER_PATH` on the
  shared volume. Their REST quote requests are serialized and spaced; other
  applications using the same Kite account do not participate in this limit.
- Mount the operator-approved calendar artifact read-only. There is no
  automatic calendar-age expiry; the operator is responsible for reviewing and
  updating it when needed. Do not use an unapproved candidate.
  The 2027 operator-confirmed artifact is
  `deploy/calendars/mission04-2027-operator-confirmed.json`: it records the
  supplied holidays, weekday 09:15-15:30 IST hours, closed weekends, and no
  known special sessions. It is not independently NSE-verified. Its
  confirmation is dated 2026-12-20; never update its timestamp without an
  actual review. The deployment
  calendar mount and `MISSION04_CALENDAR_PATH` must be configured to use the
  reviewed artifact for 2027. The existing provisional file does not authorize
  worker trading. The worker loads its calendar at startup; after a manual
  calendar update, restart the worker through the approved deployment process.
- The indicator uses up to 16 calendar days of 15-minute spot history. Each
  historical session and all its completed candles must pass calendar and
  coverage checks; only today's consecutive completed pair may qualify an
  entry. When this range crosses a year boundary, set
  `MISSION04_PREVIOUS_CALENDAR_PATH` to the verified prior-year artifact in the
  read-only mount for both the app and worker. Missing or unverified historical
  calendars or candles block signals.
- Strategy version `dwma10-v3` confirms a long when the second completed HA
  candle's high is strictly above the first candle's high, or a short when its
  low is strictly below the first candle's low, after the corresponding
  first-candle DWMA crossover. Wicks count; the confirmation close need not
  cross the first candle's high or low.
  If a worker starts during an older-version session, it blocks new entries for
  that session; existing paper positions remain subject to normal monitoring.
  Deploy strategy changes between sessions to avoid interrupting entry scans.
- Mission 05 uses `mission05-dwma10-v1`. After a completed HA setup candle
  strictly crosses DWMA(10), a fresh NIFTY spot tick during the immediately
  following candle triggers LONG only above the setup HA high, or SHORT only
  below its HA low. The first fresh tick may already be beyond the level.
  The worker records live feed gaps and never reconstructs missed ticks.
  A stale tick or an opportunity that expires while quotes are fetched cannot
  create a late entry. Its independent one-lot futures paper trade, spot-based
  100-point target, regular-candle stop and 15:00 square-off use the same
  monitoring and recovery safeguards as Mission 04.
- Provide `MISSION04_CONTRACT_METADATA_PATH` with the reviewed
  `deploy/contracts/mission04-operator-contracts.json` in the existing
  read-only mount. The operator must verify the expiry, lot size, and tick
  size before updating `verified_at`. The operator has approved using the
  details until the selected contract expires, without periodic age checks,
  and is responsible for updating the file when exchange details change.
  Do not refresh its timestamp without verification. Invalid, future-dated or
  expired metadata blocks execution and can
  place an open trade in recovery. Write a complete reviewed replacement to
  a temporary file in the same directory and atomically rename it into place;
  never edit the live file in place.
- Configure the required quote freshness limit, clock-skew
  allowance, and regular-session source reference. Existing production
  approvals still apply.
- Futures selection uses the explicit IST-based allowlist in
  `app/mission04/futures_contract_schedule.py`. The exact selected symbol must
  match the operator-verified NFO futures record. Kite's targeted quote
  supplies the selected token; lot size and tick size come from the record.
  No full instrument catalogue is loaded by Mission 04. Only the December
  2026 through February 2027 contracts are approved; selection fails closed
  from 21 February 2027 until another contract is approved.
- Strategy candles, indicators, target/stop triggers, and spot identity use
  NIFTY 50 spot only. Futures quotes are used only for simulated fills and
  futures-based P&L. Source timestamps must be timezone-aware; internal
  strategy timestamps normalize to Asia/Kolkata. Kite REST quote `timestamp`
  values without an offset are interpreted as IST: on 2026-12-20, cached
  NIFTY 50 spot and NIFTY27JANFUT REST timestamps matched their UTC WebSocket
  exchange timestamps after this conversion. Quote freshness is still checked;
  other unverified naive timestamp fields are rejected.
- The Kite session volume is mounted read-only. Complete the normal operator
  authentication process separately; this worker does not refresh credentials.
- The worker receives only the Kite API key and secret Docker secrets. It does
  not receive Telegram secrets or attach a reminder delivery.
- Recovery-required events are persisted by the worker. The existing
  application reminder scheduler sends their sanitized operator alert under a
  separate durable lease; delivery failures are logged and recorded without
  exposing secret values. The worker itself never sends Telegram messages.
  Mission 05 recovery alerts are delivered separately from its own ledger;
  only the shared Mission 04 scheduler sends the login reminder.
- With no open trade, worker cycles wake at 09:10 IST, check every 15 minutes
  until the 09:45 scan start, then align to 15-minute boundaries through the
  14:30 entry cutoff. Open and recovery-required positions are checked every
  30 seconds; lease heartbeats continue during waits.
- After a futures monitoring gap, record and alert the recovery event. Resume
  only after a fresh validated futures quote, a fresh spot quote, and complete
  verified stop-loss candle coverage are available. Evaluate confirmed stops
  and the current spot target against the original entry; fill at the current
  futures quote. The gap remains flagged on the dashboard and in exit records:
  a target during the missing quote history cannot be ruled out or backfilled.

## Validated command shape

The process command inside the container is:

```powershell
python -m app.mission04 worker
```

After the active Compose files and overlays, image digest, required environment,
Kite metadata, calendar, database backup, and rollback plan have all been
reviewed and approved, start both workers:

```sh
docker compose \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission05.worker.override.yaml \
  up -d mission04-paper-worker mission05-paper-worker
```

Use the approved deployment's image overlays as well, and review the effective
Compose configuration before starting or recreating the worker.

Stop both services with the same Compose files:

```sh
docker compose \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission05.worker.override.yaml \
  stop mission04-paper-worker mission05-paper-worker
```

Each service allows up to five minutes for SIGTERM handling, cycle completion,
and durable lease release. Do not remove the persistent volume as part of a
stop or rollback.

The durable SQLite lease is exclusive, renews while the worker waits, and
retains a monotonically increasing fencing token after release. A restart
resumes only from verified persisted state; it must not fabricate fills, exits,
or missing market data.

The dashboard reports whether the worker lease is active and, when available,
the last recorded state for today's session. An active lease is not proof of an
ongoing scan and can remain active until expiry after an unexpected worker stop.
Activity is grouped by the IST date on which each event occurred. Expand a
date to see associated paper trades and events; older dates and events can be
loaded in pages. Closed-trade P&L is the gross futures-price difference times
quantity, before costs. The displayed target identifies its stored spot or
futures basis, and any unverified monitoring gap remains flagged.

See [the runtime configuration matrix](mission04-runtime-configuration-matrix.md)
for exact setting validation and approval status.
