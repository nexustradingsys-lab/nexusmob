# Mission 04 — Phase 9.8 Production Readiness Re-audit

**Audit snapshot:** 2026-12-17 13:04 IST
**Repository:** `nexustradingsys-lab/nexusmob`
**Branch / base commit:** `main` / `70bda936accc9803cdbe9db8fe9ba100bffd9789`
**Decision:** **NOT APPROVED FOR DEPLOYMENT**

This re-audit supersedes the earlier snapshot in
[mission04-phase-9.8-production-readiness-audit.md](mission04-phase-9.8-production-readiness-audit.md).
Local remediation code and tests are uncommitted. OCI checks were read-only. No
production configuration, container, database, or secret was changed; no
Mission 04 worker was started; no Kite API call, Telegram message, diagnostic
endpoint, or order action was invoked. Secret values were not read or reported.
The later same-day operational preparation, including Telegram and Mission 04
secret-file provisioning, is recorded in
[mission04-phase-9.9-operational-preparation.md](mission04-phase-9.9-operational-preparation.md).

## 1. Executive summary

The local 2026 reminder calendar defect is fixed and reproduced against the
current 2026-12-17 date: the 2026 calendar evaluates the date as `OPEN`, and
`is_trading_day()` now returns `True`. The worker now rejects provisional
calendar results before trading work. SQLite online backup and restore helpers
have focused tests. The full repository suite passes: **686 passed**.

Production is still not deployable. OCI continues to run the pre-Mission-04
image, with neither Mission 04 code nor either calendar installed. The running
container has no Mission 04 database or runtime settings. The current active
Compose render hash differs from the running container's Compose hash label.
Host-side source files referenced by the active Compose secrets are absent,
although read-only secret mounts remain present in the already-running
container. The persisted Kite session has no access token, so profile and
instrument-master behavior could not be verified. No production database
exists to back up or restore.

| Area | Status | Evidence / condition |
|---|---|---|
| OCI environment | **NOT READY** | Healthy old image; no Mission 04 package, calendars, database, or environment configuration. |
| Compose and secrets | **NOT READY** | Active/rendered configuration drift; current secret source files are absent; new overlay is not installed. |
| Calendars | **READY WITH CONDITIONS** | 2026 open-day gate now works; 2027 remains provisional and the worker fails closed on it. |
| Kite integration | **NOT VERIFIED** | Production access token is absent; no profile or instruments request could be made. |
| Paper engine | **READY WITH CONDITIONS** | Local strategy remains paper-only and provisional-calendar guarded; deployed image does not contain it. |
| Reminder scheduler / Telegram | **READY WITH CONDITIONS** | Local lifecycle, duplicate claim, and 2026 gate tests pass; production Telegram configuration is absent. |
| Database recovery | **NOT VERIFIED** | Backup/restore works in local tests; production database and production restore point are absent. |
| Dashboard / API | **NOT READY** | Local read-only UI/API exist, but the live image lacks Mission 04 routes. |
| Deployment / rollback | **NOT READY** | Image, Compose reconciliation, secret sources, Kite session, calendar policy, and production recovery remain unresolved. |

## 2. OCI environment — **NOT READY**

Read-only SSH was available and succeeded. Current observations:

- The single `nexus-mobile` container is `Up 11 days (healthy)`.
- Image tag: `nexus-mobile:candidate-20261205`; image ID:
  `sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`.
- Compose project/service: `nexus-mobile` / `nexus-mobile`. The active file is
  `/opt/nexus-mobile/compose.option-a.yaml`. Container user is `10001:10001`;
  restart policy is `unless-stopped`. One Uvicorn process was counted.
- The running container's Compose hash label is
  `31878e5d39d3f49853ec870ed1b980cd82dc2004ad87a98fed790ebdef945cbd`.
  A fresh read-only render reports
  `f0f8d4632ff377a14253fc547925af14d24398f57db05705448ca95ae99812c`.
  This confirms drift; its cause has not been established.
- The active service mounts the external volumes
  `nexus-mobile-stage1-archives`, `nexus-mobile-kite-auth`, and
  `nexus-mobile-analysis-runs` writable at their existing data paths. Existing
  Kite/OpenAI secret mounts are read-only and report mode `0440`; owner/group
  names are unavailable inside the container.
- `MISSION04_CALENDAR_PATH`, `MISSION04_DATABASE_PATH`,
  `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID` are unset in the container.
  The Mission 04 database file is absent. Import discovery confirms the
  `app.mission04` package is absent from the image. Neither the 2026 nor 2027
  calendar is installed in its expected Mission 04 data path.
- The Kite session JSON file exists, but its `access_token` field is absent.
  Its content was not displayed.
- The host reports 45 GiB disk total, 9.0 GiB used and 36 GiB available;
  memory is 952 MiB total with 641 MiB available.
- The active Compose file references host sources under
  `/opt/nexus-mobile/secrets/` for the Kite key, Kite secret, and OpenAI key.
  These source files are currently absent. Telegram and Mission 04 operator
  token source files are also absent and are not declared by the active file.
  Existing mounts in the running container do not prove a future recreation
  can resolve the missing source files.

The existing health check only tests `/mobile`; it does not establish Mission
04 readiness. No Mission 04 worker is present or running.

## 3. Compose and deployment configuration — **NOT READY**

The active production base and project are known, but cannot yet be safely
reconciled for deployment:

- Active file: `/opt/nexus-mobile/compose.option-a.yaml`.
- Service: `nexus-mobile`; project: `nexus-mobile`.
- The existing persistent `analysis-runs` volume is mounted at
  `/var/lib/nexus-mobile/analysis/runs`. The proposed database path beneath it
  is persistent and writable by the application user.
- The prepared local overlay is
  [compose.option-a.mission04.override.yaml](../deploy/compose.option-a.mission04.override.yaml).
  It adds required runtime policy variables, references Telegram and operator
  Docker secrets, and mounts the calendar directory read-only. It does not
  add a trading-worker service or command.
- The required non-secret values in [.env.example](../.env.example) are blank
  by design. Calendar freshness, instrument-master freshness, quote freshness,
  tick size, timestamp semantics, and regular-session source reference still
  need verified values.
- The overlay's YAML and Compose merge syntax passed validation against a
  minimal placeholder service. It was not rendered against the live active
  Compose file because the active file and local release configuration differ.
  The running-vs-rendered hash discrepancy remains unresolved.
- No production Compose file, environment file, secret, or container was
  changed.

The current host-side missing secret sources are a blocker even for a routine
Compose recreation, independent of Mission 04. Restore those sources securely
and revalidate the active configuration before any release.

## 4. Calendar readiness — **READY WITH CONDITIONS**

### 2026

The legacy artifact remains
`data/mission04/nse_equity_derivatives_calendar_2026.json`. The reminder gate
now falls back to this file when the annual `nse_trading_calendar_2026.json`
name is absent, passes the scheduler's checked timestamp, and fails closed on
stale or malformed data. On 2026-12-17 at 13:04 IST, the artifact's
`verified_at` was `2026-12-17T10:18:12+05:30`; runtime evaluation returned
`OPEN`, and `is_trading_day()` returned `True`.

Relevant implementation: [calendar.py](../app/mission04/calendar.py#L409) and
[reminder_scheduler.py](../app/mission04/reminder_scheduler.py#L50).

### 2027

`data/mission04/nse_trading_calendar_2027.json` remains an
operator-provided, provisional calendar, not officially verified NSE data. It
contains ten supplied provisional holiday dates: 2027-01-26, 2027-03-10,
2027-03-22, 2027-03-26, 2027-04-14, 2027-04-15, 2027-04-19, 2027-05-17,
2027-06-16, and 2027-10-29. No dates were added or changed during this
remediation.

`Mission04Worker` now rejects any calendar result marked provisional even if
the status is `OPEN`; an existing open trade moves to recovery-required
handling rather than being monitored under an untrusted calendar:
[worker.py](../app/mission04/worker.py#L297). The 2027 artifact is suitable
only for explicitly provisional calendar-aware functions; the trading worker
must remain stopped until an approved trusted calendar is installed.

Neither calendar is present in the production image/path. Provision and
validate the selected calendar before any deployment.

## 5. Kite integration — **NOT VERIFIED**

The current production session file exists but has no access token. The local
authentication path requires both configured API credentials and a session
token before it can create a client; with the current token state,
`create_kite_client(verify_profile=True)` fails before the profile call.
Therefore:

- No profile validation, instrument-master request, historical candle
  request, or quote request was made during this audit.
- NIFTY 50 spot token resolution, monthly futures metadata, expiry and actual
  lot/tick sizes remain unverified against the live Kite master.
- Production candle timestamp semantics and quote freshness remain
  unverified.
- No authentication refresh, order, modification, or cancellation was
  attempted.

Relevant code: [zerodha.py](../app/auth/zerodha.py#L297) and
[kite_market_data.py](../app/mission04/kite_market_data.py#L177). Obtain a
valid session through the normal operator login process, then run a separately
approved, read-only profile and instrument-master verification without
printing credentials or session data. Do not enable the worker until the
required metadata fields and timestamp semantics are confirmed.

## 6. Paper engine safety — **READY WITH CONDITIONS**

The local engine remains paper-only. The Mission 04 Kite wrapper exposes
market-data methods, not order placement/modification/cancellation. The
dashboard and reminder lifecycle do not start `Mission04Worker`. The worker's
provisional calendar rejection is now explicit and covered by regression
tests.

The current production container does not contain `app.mission04`, so these
source-level safeguards are not deployed. The worker was not started. A
production readiness claim requires deploying a reviewed image and then
verifying that the worker remains stopped and no broker order path exists in
the deployed code.

## 7. Reminder scheduler and Telegram — **READY WITH CONDITIONS**

The reminder scheduler remains independent of the trading worker. It uses
`Asia/Kolkata`, the 09:10 reminder time, a per-process evaluation lock,
`asyncio.to_thread` for synchronous evaluation, and persisted SQLite lease and
claim state. It is started/stopped through the FastAPI lifecycle. The calendar
gate now handles the legacy 2026 file.

The current scheduler still has operational limitations to resolve before
production:

- Catch-up checks only enforce a lower bound of 09:10; a very late first
  startup can still attempt the day's reminder.
- The scheduler's outer loop catches evaluation exceptions without logging
  their details.
- Cancelling its asyncio task cannot terminate work already executing in
  `asyncio.to_thread`.
- Production has no Telegram bot-token/chat-ID environment values or secret
  mounts in the active Compose configuration, so real delivery is not
  available.

No Telegram message was sent. The reminder scheduler does not start the
trading worker.

## 8. Database persistence and recovery — **NOT VERIFIED**

The intended path is
`/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3`, on the
existing writable external `analysis-runs` volume. The current production
database is absent; no production migration or backup was performed.

Local recovery support is implemented in
[database.py](../app/mission04/database.py#L356):

- `backup_existing(source, destination)` uses SQLite's online backup API,
  creates a self-contained DELETE-journal copy, validates integrity and
  foreign keys, and refuses to overwrite an existing destination.
- `restore_from(backup, destination)` also refuses to overwrite an existing
  destination, then opens the restored database through the supported
  migration/validation path.
- Focused synthetic-database backup/restore tests pass. They do not prove
  production volume permissions, production backup storage, off-host
  durability, or a production rollback.

A backup kept only in the same Docker volume is not sufficient disaster
recovery. Before enabling the service, choose a protected off-host backup
destination and perform a restore drill on an isolated copy. Keep the
existing database file and rollback copy until the restored database passes
integrity checks and the application health check succeeds.

## 9. Dashboard and API — **NOT READY**

Local Mission 04 dashboard/status code is read-only and does not start the
worker. The production container's `app.mission04` package and calendar files
are absent, so Mission 04 routes are not available in the deployed image.
The existing `/mobile` health check does not exercise the Mission 04 status
route. No diagnostic endpoint was invoked.

Do not treat local route tests as proof of production route authentication,
proxy/ACL behavior, or secret redaction until a reviewed image is deployed
under a separate approval.

## 10. Deployment prerequisites — **NOT READY**

All of the following must be resolved before approval:

1. Reconcile and explain the active Compose hash mismatch. Preserve the active
   `/opt/nexus-mobile/compose.option-a.yaml` and the existing volumes.
2. Restore the missing host-side secret source files securely; add the
   required Telegram and Mission 04 operator secret sources only after their
   provisioning is approved. Verify ownership/modes without printing values.
3. Confirm an immutable, reviewed image reference that contains the current
   Mission 04 code and passes the full suite.
4. Install the selected calendar read-only at the configured path. Keep the
   worker blocked while the 2027 calendar remains provisional.
5. Verify the production Kite session and live instrument-master fields
   through an approved read-only check. Do not refresh or print secrets during
   deployment preparation.
6. Approve explicit runtime policy values, especially candle timestamp
   semantics and source reference; do not promote `UNVERIFIED` to trusted.
7. Prove a production backup/restore drill and configure an off-host backup
   location. The current production database is absent, so there is no
   existing Mission 04 database snapshot to preserve.
8. Render the exact active base plus Mission 04 overlay with secrets
   redacted; confirm the current project/service, mounts, image digest, health
   check, and user permissions.
9. Keep the trading worker stopped during deployment and health verification.
   Verify reminder lifecycle separately with mocked delivery before any
   approved real-message test.

## 11. Proposed future commands (not executed)

The following are command shapes for a separately approved release. They are
**not ready to run** until the image, overlay path, secret sources, policy
values, and backup destination are approved. Angle-bracket placeholders are
intentionally unresolved. No command below was executed against OCI.

```sh
cd /opt/nexus-mobile

# Preserve the active configuration before a reviewed change.
sudo cp -a compose.option-a.yaml \
  "compose.option-a.yaml.before-mission04.$(date -u +%Y%m%dT%H%M%SZ)"

# After placing the reviewed overlay and setting approved non-secret values:
docker compose -p nexus-mobile \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  config --quiet

# For a future backup after Mission 04 has been deployed and the DB exists.
# The destination is on the persistent volume; copy it to the approved
# off-host backup destination before considering the backup complete.
docker exec nexus-mobile python -c \
  'from app.mission04.database import Mission04Database; Mission04Database.backup_existing("/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3", "/var/lib/nexus-mobile/analysis/runs/mission04-backups/mission04-<UTC_TIMESTAMP>.sqlite3")'

# Deployment is gated on an approved immutable image being in the base file
# and successful config validation. Do not add a worker command or service.
docker compose -p nexus-mobile \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  up -d --no-deps nexus-mobile

# Verify the existing service and health; this is not a trading-worker check.
docker compose -p nexus-mobile \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.option-a.mission04.override.yaml \
  ps nexus-mobile
docker inspect --format='{{.State.Health.Status}}' nexus-mobile
```

### Rollback outline

For an application rollback, retain the pre-change Compose file and previous
immutable image. After approval, restore the saved Compose file and recreate
only the existing `nexus-mobile` service with that previous configuration.
Do not remove or recreate the external volumes. Keep Mission 04 stopped.

For a database rollback, stop the application, preserve the current database
under a unique rollback filename (do not delete or overwrite it), restore the
validated backup to the original path using `Mission04Database.restore_from`,
run `integrity_check()`, then restore the previous Compose/image and verify
health. If the restore or health check fails, keep the application stopped and
preserve both database files for operator investigation. A production restore
command is intentionally not supplied as executable because there is no
production database, approved off-host backup path, or production-tested
restore environment.

## 12. Verification results and remaining risks

- Full repository tests: **686 passed**.
- `python -m compileall -q app tests`: passed.
- Focused database tests after the backup helper change: **14 passed**.
- Mission 04 Compose overlay merge against a minimal placeholder service:
  passed. It was not merged with the live active Compose configuration.
- Pylance signature compatibility for `backup_existing`: all 1 resolved call
  site compatible.
- The ordinary `git diff --check` reports CRLF line endings as trailing
  whitespace under this workspace's `core.whitespace=true` setting. The
  equivalent CRLF-aware check
  (`git -c core.whitespace=cr-at-eol,blank-at-eol,blank-at-eof,space-before-tab diff --check`)
  passes. No line-ending normalization was made because it would create
  unrelated churn.
- Worktree was already dirty with unrelated Mission 04/UI/deployment files and
  archives. They were preserved; no files were deleted, staged, committed, or
  pushed.

Outstanding highest-risk items are missing active Compose secret sources,
unresolved Compose drift, absent Mission 04 production artifacts, no usable
Kite access token or verified instrument master, and no production recovery
drill. Test success does not compensate for these deployment blockers.

## 13. Overall decision

# **NOT APPROVED FOR DEPLOYMENT**
