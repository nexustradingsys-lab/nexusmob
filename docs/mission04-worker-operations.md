# Mission 04 paper-worker operations

The worker is an independent CLI process. It does not start FastAPI or the
reminder scheduler, and it has no broker order interface. Its Compose service
is opt-in through the `mission04-worker` profile and uses `restart: "no"`.
Normal Compose startup therefore leaves it stopped.

## Runtime requirements

- Set `MISSION04_DATABASE_PATH` explicitly. The Compose service stores the
  SQLite database at
  `/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3` on the
  existing persistent `analysis-runs` volume.
- Mount the calendar directory read-only and keep calendar freshness at or
  below seven days. The provisional 2027 calendar cannot authorize trading.
- Approve and supply all runtime policy values required by
  `compose.option-a.mission04.override.yaml`; do not use synthetic test values.
- Set `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` only after confirming the deployed
  Kite timestamp convention.
- The read-only market-data adapter requires explicit `underlying` and
  `contract_cycle` metadata for futures. It deliberately does not infer these
  fields from symbols. Until an approved metadata source supplies them, the
  worker fails closed and cannot select a futures contract.
- The Kite session volume is mounted read-only. Complete the normal operator
  authentication process separately; this worker does not refresh credentials.
- The worker receives only the Kite API key and secret Docker secrets. It does
  not receive Telegram secrets or attach a reminder delivery.
- Recovery-required events are persisted by the worker. The existing
  application reminder scheduler sends their sanitized operator alert under a
  separate durable lease; delivery failures are logged and recorded without
  exposing secret values. The worker itself never sends Telegram messages.
- With no open trade, worker cycles wake at 09:10 IST, check every 15 minutes
  until the 09:45 scan start, then align to 15-minute boundaries through the
  14:30 entry cutoff. Open and recovery-required positions are checked every
  30 seconds; lease heartbeats continue during waits.

## Validated command shape

The process command inside the container is:

```powershell
python -m app.mission04 worker
```

After the active Compose file and overlays, image digest, required environment,
Kite metadata, calendar, database backup, and rollback plan have all been
reviewed and approved, the explicit profile command is:

```sh
docker compose \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml \
  --profile mission04-worker \
  up -d mission04-paper-worker
```

This command is provided for a future approved deployment; it has not been run.
The current Compose-baseline mismatch and unresolved production prerequisites
must be closed before invoking it.

Stop the service with the same Compose files and profile:

```sh
docker compose \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml \
  --profile mission04-worker \
  stop mission04-paper-worker
```

The service allows up to five minutes for SIGTERM handling, cycle completion,
and durable lease release. Do not remove the persistent volume as part of a
stop or rollback.

The durable SQLite lease is exclusive, renews while the worker waits, and
retains a monotonically increasing fencing token after release. A restart
resumes only from verified persisted state; it must not fabricate fills, exits,
or missing market data.
