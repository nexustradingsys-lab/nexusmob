# Mission 04 — Final Deployment Readiness Package

**Historical record:** its instrument-master and runtime-setting requirements
are superseded by the [current runtime matrix](mission04-runtime-configuration-matrix.md).

**Decision: BLOCKED — DO NOT DEPLOY OR START THE PAPER WORKER.**
The local source and tests are ready for a release build, but current production
credential, runtime-policy, calendar, and recovery gates remain unmet. A
read-only production inspection was performed on 2026-12-19 UTC; no production
configuration or service was changed, and no worker, Kite request, Telegram
message, or broker order was executed.

## Release source and image

- Repository branch: `feature/mission04-production`
- Release source commit: `1e8d34671a9d471482fd89bd0bdb42821a4a2c58`
- The 42-file Mission 04 release commit is pushed to `origin` and the remote
  branch SHA was verified. Unrelated root documentation and three untracked
  tar archives remain untouched and were not committed.
- Fresh local AMD64 image:
  - Tag: `nexus-mobile:mission04-release-1e8d3467`
  - Image ID: `sha256:f7bed4c908ae074c92a6d52c675b800f786280322b787919a5a89cffec8fe1c2`
  - Build digest: `sha256:f7bed4c908ae074c92a6d52c675b800f786280322b787919a5a89cffec8fe1c2`
  - Platform: `linux/amd64`
  - OCI revision label: `1e8d34671a9d471482fd89bd0bdb42821a4a2c58`
  - Sanitized build-context SHA-256: `8b79a52c61e8627294c3eb168c9162266bbc1267e9f3394835feddbdd9e00d95`
  - Build context contained 94 allowlisted files. Build used
    `docker buildx build --platform linux/amd64 --pull --no-cache --load`.
- The image is local only; it was not pushed to a registry or transferred to
  OCI. The existing production container remains unchanged.
- The external `kite_scanner` build input is not a Git submodule or tracked
  repository in this checkout. Only its allowlisted package files were copied
  into the sanitized build context and hashed. The raw sibling directory,
  `.env`, session files, caches, tests, and tar archives are excluded.
- Registry publication and OCI transfer have not been performed. A local
  image digest does not prove production availability.

## Validation evidence

- Full project test result after the schedule-alignment and recovery-alert
  retry fixes: **744 passed, 1 skipped**. The skip is the POSIX
  permission test on Windows; the same database directory/file modes were
  verified inside the Linux image.
- `python -m compileall -q app\mission04 tests\mission04`: passed.
- `git diff --check` and `git diff --cached --check`: passed before commit.
- Offline image CLI help, required module imports, schema version 6, and the
  image health check passed. `/mobile` returned HTTP 200 in an isolated
  `--network none` container with temporary storage; no credentials were
  mounted, no external API calls could be made, and no paper worker was
  started.
- Local Compose 5.8.1 rendered the production-template-plus-overlays using
  placeholders only. Structural checks passed for the app runtime/security
  fields, worker profile, restart behavior, Kite-only worker secrets, calendar
  mount, and database path. SHA-256 of that synthetic rendered JSON:
  `dcdb4886599f1065749d636b2986065a9806d5caeceb4d602ca8412e66b01fc2`.
  This is not a live Compose hash and cannot certify OCI's Compose v2.40.3
  baseline.
- Local YAML and Compose rendering are not equivalent to OCI validation:
  the active Option A file and its interpolation environment are not present
  locally. Do not treat a placeholder render as production evidence.
- The Mission 04 worker remains profile-gated as `mission04-worker`, uses
  `restart: "no"`, and is excluded from normal application startup.
- Worker idle cycles are aligned to the 09:10/09:45 IST schedule, 15-minute
  candle boundaries, and the 14:30 entry cutoff; open trades remain polled
  every 30 seconds. Focused orchestration tests cover the alignment.
- The Mission 04 worker and adapter contain no broker order-placement,
  modification, or cancellation calls. The worker Compose overlay has no
  Telegram secrets. Recovery alerts are persisted by the worker and delivered
  by the application scheduler under a separate durable lease. Failed
  deliveries retain retry state and use a persisted exponential backoff capped
  at 30 minutes until delivery succeeds.

## Files and destination paths for an approved deployment

Do not replace `/opt/nexus-mobile/compose.option-a.yaml`. Obtain and hash the
actual active file and its interpolation inputs before producing the final
merged model. The intended additive files are:

| Local file | Proposed host path | Use |
|---|---|---|
| `deploy/compose.option-a.mission04.override.yaml` | `/opt/nexus-mobile/compose.option-a.mission04.override.yaml` | App image, Mission 04 policy variables, Telegram/operator secrets, read-only calendar bind |
| `deploy/compose.option-a.mission04.worker.override.yaml` | `/opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml` | Explicit opt-in worker profile; must remain stopped |
| `data/mission04/nse_equity_derivatives_calendar_2026.json` | `/opt/nexus-mobile/calendars/nse_equity_derivatives_calendar_2026.json` | Approved 2026 calendar |
| `data/mission04/nse_trading_calendar_2027.json` | `/opt/nexus-mobile/calendars/nse_trading_calendar_2027.json` | Provisional 2027 calendar; cannot authorize worker startup |

Expected calendar SHA-256 values:

- 2026: `393727cdf0c366edc68e570959eea931cfb9e472a2c6203a94f12d80b9f41c41`
  (`2026-12-21` OPEN, `2026-12-25` CLOSED; seven-day freshness maximum remains).
- 2027: `722a9dd5db70bb53f1e5c7619e7f7a6e91069320e9798b36dbb3a9d8cc5f9b88`
  (provisional; must not authorize worker startup).

The proposed final Compose order, only after the actual active base is
reconciled, is:

1. `/opt/nexus-mobile/compose.option-a.yaml` (existing, verified base)
2. `/opt/nexus-mobile/compose.option-a.mission04.override.yaml`
3. `/opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml`

The local `compose.option-a.live-baseline-candidate.yaml` is a review artifact,
not a certified replacement or proof that the live config-hash drift is
resolved.

### Current production inspection

The current healthy production service is retained as the operational
baseline. Per the operator instruction, the historical container-creation
Compose-hash discrepancy was not reopened as a deployment gate. A read-only
inspection at 2026-12-19 18:35 UTC confirmed the existing `nexus-mobile`
container was healthy, had zero restarts, and used image
`nexus-mobile:candidate-20261205` with ID
`sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`.
The existing user, working directory, command, restart policy, read-only root,
external volumes, network, port, dropped capabilities, and security option
were recorded without exposing environment values. The active Compose file
passes `docker compose config --quiet`.

The inspection also found current hard blockers:

- Host secret source files for Kite API key/secret, OpenAI, Telegram bot/chat,
  and the Mission 04 diagnostic operator token are all absent. The running
  container's existing mounts do not guarantee a future container can be
  recreated.
- The persisted Kite session file exists but has no access token. No profile
  or instrument-master request was attempted.
- Mission 04 runtime variables, package, database, and expected calendar path
  are absent from the running container. No Mission 04 worker container exists.
- The host's 2026 calendar has SHA-256
  `5c0354b79f7dd02065e7c11a8def807ed8994cd472b61d193237d8f9a8d146d7`, which
  differs from the currently approved local file's expected digest
  `393727cdf0c366edc68e570959eea931cfb9e472a2c6203a94f12d80b9f41c41`. The
  host's 2027 calendar matches its recorded digest but remains provisional.
- The prior encrypted backup's isolated restore test passed, but that backup
  predates the Mission 04 database and overlays and cannot provide a Mission 04
  rollback point.

No production changes were made. The missing secret sources, authentication,
policy approvals, approved calendar installation, and a fresh release-specific
recovery point prevent a safe application deployment or worker start.

## Environment and secrets

Approve and supply these non-secret values through the existing protected
configuration process; do not copy synthetic test values:

- `MISSION04_IMAGE` set to the approved immutable release reference.
- `MISSION04_DATABASE_PATH=/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3`
- `MISSION04_CALENDAR_PATH=/opt/nexus-mobile/data/mission04/nse_equity_derivatives_calendar_2026.json`
- `MISSION04_CALENDAR_MAX_AGE_SECONDS`
- `MISSION04_MASTER_MAX_AGE_SECONDS`
- `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS`
- `MISSION04_PRICE_TICK` from the selected contract's verified instrument-master
  record; no approved production value is available in this package.
- `MISSION04_QUOTE_CLOCK_SKEW_SECONDS`
- `MISSION04_MAX_HISTORY_RANGE_SECONDS` (must not exceed `22500`)
- `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE`
- `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` only after production timestamp
  semantics are verified.
- `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` remains unset unless required by verified
  source data.
- `REQUEST_TIMEOUT_SECONDS` within the diagnostic's supported `1`-to-`15`
  range.

Secret source filenames and container mounts; values must never be displayed:

- `kite_api_key.txt` -> `/run/secrets/kite_api_key`
- `kite_api_secret.txt` -> `/run/secrets/kite_api_secret`
- `openai_api_key.txt` -> `/run/secrets/openai_api_key` (application service)
- `mission04_diagnostic_operator_token.txt` ->
  `/run/secrets/mission04_diagnostic_operator_token`
- `telegram_bot_token.txt` -> `/run/secrets/telegram_bot_token`
- `telegram_chat_id.txt` -> `/run/secrets/telegram_chat_id`
- The worker receives only the Kite API key/secret and a read-only mount of the
  existing Kite-auth volume at `/var/lib/nexus-mobile/auth`.

Verify secret presence, ownership, permissions, and mount names without
printing contents. Prior evidence records exposed Kite credential material in
local archives; rotate the affected credentials before enabling any Kite
authentication. The archives remain untouched and must not be used as secret
sources.

## Persistence, backup, rollback

- Persistent database:
  `/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3` on the
  existing external `nexus-mobile-analysis-runs` volume.
- POSIX database initialization enforces mode `0700` on its dedicated
  directory and `0600` on the database and SQLite sidecars.
- Schema migrations 1–6 run transactionally at initialization. Migration 6
  adds durable recovery-alert attempt/backoff state. A database
  newer than the supported schema is rejected. No production Mission 04
  database exists yet.
- Existing encrypted backup:
  `D:\NexusBackups\Mission04\incoming\mission04-20261219T141347Z`.
  Both encrypted archive hashes matched `SHA256SUMS`, and an isolated local
  restore into three temporary Docker volumes passed content, path, ownership,
  and mode comparisons. The test did not find a Mission 04 database or
  Mission 04 Compose overlays. The backup's 2026 calendar digest differs from
  the currently approved local artifact; do not use that archived calendar for
  deployment. The original backup and age identity remain untouched.
- Rollback image/Compose pairing is not certified. Historical image IDs and a
  healthy prior container do not prove that the saved rollback YAML matches
  the runtime. Preserve all external volumes and do not roll back secrets or
  authentication material blindly.

## Conditional operator command sequence

These are prepared commands, **not executed**. Use only after obtaining the
exact active Compose base, project name, interpolation environment, approved
image distribution, backup/restore acceptance, and deployment approval.

Render only after replacing the project variable with verified OCI evidence:

```sh
docker compose --project-directory /opt/nexus-mobile \
  --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml \
  config --quiet
```

After review, deploy only the web application service (never the worker):

```sh
docker compose --project-directory /opt/nexus-mobile \
  --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.worker.override.yaml \
  up -d --no-deps nexus-mobile
```

Verify service health and the private `/mobile` health endpoint using the
approved private access path. Confirm the application image ID, exact mount
names and read-only flags, calendar hashes, database ownership/modes, and that
no worker process/container is running. Do not invoke the metadata diagnostic
as part of deployment health checks.

## Remaining blockers

1. **Credentials and authentication:** securely provision rotated Kite API
   credentials and the other required production secret sources, then complete
   the authorized interactive Kite login and verify profile/session status.
   Never reuse secret material from the encrypted backup.
2. **Market-data readiness:** run the acknowledged read-only futures metadata
   diagnostic only after credentials/session are valid; verify explicit
   underlying, contract cycle, expiry, lot size, tick size, and production
   candle timestamp semantics.
3. **Runtime-policy approval:** fill every required Mission 04 runtime value
   from approved evidence; do not substitute the documented candidate values.
4. **Calendar:** install the approved 2026 artifact read-only and verify its
   digest/freshness. Keep the provisional 2027 artifact from authorizing the
   worker.
5. **Recovery:** provision a new encrypted recovery point for the release
   configuration and, after initialization, the Mission 04 database. The
   existing restore-tested backup does not contain that database or overlays.
6. **Deployment baseline:** use the current healthy service and active
   production Compose invocation without reopening the historical container
   creation hash discrepancy. Verify required secret sources and rendered
   Mission 04 service before any recreation.
7. **Worker start:** keep the worker stopped until all preceding gates pass
   and operator runtime-policy approvals are complete.

Until blockers 1–7 are closed, Mission 04 is not ready for deployment or
paper-worker startup.

## Estimated completion sequence

1. **30–60 minutes:** obtain the actual active Compose file and non-secret
   interpolation context through an approved read-only process; compare the
   full normalized model and resolve the hash mismatch.
2. **1–3 hours, operator-dependent:** rotate previously exposed Kite
   credentials; complete the approved interactive authentication and verify
   contract metadata and runtime policy values. These steps may require an
   authorized market-data session.
3. **30–60 minutes:** complete an isolated decrypt/restore drill from the
   preserved encrypted backup and confirm ownership, modes, and volume
   structure.
4. **30–60 minutes after approvals:** distribute the pinned image through the
   approved channel, place the reviewed overlays and calendars, render the
   exact Compose files with the production Compose version, then deploy the
   web application only.
5. **15–30 minutes:** verify image ID, health, private API response, mounts,
   calendar checksums, database modes, and that no worker is running.
6. **Separate controlled operation:** the paper worker requires a distinct
   startup approval and closure of every market-data, authentication, calendar,
   persistence, and alert-delivery preflight. The timings above do not imply
   approval to start it.
