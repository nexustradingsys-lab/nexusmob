# Mission 04 — Phase 9.8 Production Readiness Audit

**Audit scope:** read-only local source/configuration review and read-only inspection of the existing OCI host.

**Repository:** `nexustradingsys-lab/nexusmob`

**Audited local revision:** `70bda936accc9803cdbe9db8fe9ba100bffd9789` (`main`)

**Decision:** **NOT APPROVED FOR DEPLOYMENT**

No production configuration, container, database, or secret was changed. No Kite API request, Telegram message, diagnostic endpoint, or Mission 04 worker was invoked. The report is the only file created for this audit. The worktree contained unrelated/pre-existing uncommitted changes; they were preserved.

## 1. Executive summary

Mission 04 is **not ready for production deployment**. The production container is healthy for the existing `/mobile` page, but it runs `nexus-mobile:candidate-20261205` and its filesystem does not contain `app/mission04` or either Mission 04 calendar. The active Compose file has no Mission 04 calendar mount, Telegram secrets, or required Mission 04 diagnostic policy. The running container's Compose config-hash label (`31878e5d39d3f49853ec870ed1b980cd82dc2004ad87a98fed790ebdef945cbd`) differs from the hash rendered from the current host Compose configuration (`f0f8d4632ff377a14253fc547925af14d24398f57db05705448ca95ae99812c`); reconcile the difference before any change, without assuming its cause.

There is also a confirmed local 2026 reminder defect: on `2026-12-17`, the 2026 calendar loader evaluates the date as `OPEN`, but the reminder's preliminary `is_trading_day()` check returns `False` because it looks only for `nse_trading_calendar_2026.json`. The subsequent 2026 legacy-file fallback is therefore never reached. The worker also does not reject a calendar result marked `provisional`, although another session-window helper does.

The fresh local regression suite passes (`680 passed`), and Python compilation passes. These results do not resolve missing production artifacts/configuration, the 2026 reminder defect, or the unverified live Kite/Telegram/deployment assumptions.

| Area | Status | Decision evidence |
|---|---|---|
| OCI environment | **NOT READY** | Running image predates the local Mission 04 implementation; no Mission 04 package/calendars in container. |
| Compose and secrets | **NOT READY** | Active Compose lacks Mission 04 settings/calendar/Telegram secrets; configuration-hash mismatch remains unexplained. |
| Calendars | **NOT READY** | 2026 reminder gate fails for an open day; 2027 calendar remains provisional; no calendar is installed on OCI. |
| Kite integration | **NOT READY** | Production policy absent; timestamp semantics default to unverified; futures metadata resolver is not wired in the diagnostic adapter; live session deliberately unverified. |
| Paper engine | **NOT READY** | Source contains paper-only safeguards, but is absent on OCI and the worker accepts provisional `OPEN` calendar results. |
| Reminder scheduler/Telegram | **NOT READY** | 2026 defect and absent production configuration; late catch-up is not time-bounded; background exceptions are swallowed. |
| Database/persistence | **READY WITH CONDITIONS** | Expected path is on a persistent writable volume, but no Mission 04 database exists; first startup performs migrations. |
| Dashboard/API | **NOT READY** | Local status path is read-only and gated, but the live image lacks Mission 04 routes; host identity/ACL behavior was not verified. |
| Deployment and rollback | **NOT READY** | No approved release image, installed calendar, active M04 Compose overlay, or verified backup/rollback set. |

## 2. OCI environment audit — **NOT READY**

Read-only SSH access using the already configured key succeeded. No credential, access token, session content, or secret value was read or reported.

- One container is running: `nexus-mobile`, project/service `nexus-mobile`, status `Up 11 days (healthy)`.
- Image tag: `nexus-mobile:candidate-20261205`. Image ID and repository digest observed: `sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`.
- The container filesystem inspection found no `app/mission04` package and no 2026/2027 Mission 04 calendar JSON files.
- Active Compose path: `/opt/nexus-mobile/compose.option-a.yaml`. The container's Compose hash label is `31878e5d39d3f49853ec870ed1b980cd82dc2004ad87a98fed790ebdef945cbd`; the current rendered hash is `f0f8d4632ff377a14253fc547925af14d24398f57db05705448ca95ae99812c`. The mismatch is evidence of drift, not evidence of its cause.
- The Compose project and service are both named `nexus-mobile`. The service uses restart policy `unless-stopped`, container user `10001:10001`, a read-only root filesystem, a 32 MiB `/tmp` tmpfs, dropped capabilities, and `no-new-privileges`.
- The container starts with `python -m app`; `app/__main__.py` calls `uvicorn.run` without setting `workers`, so the current launcher uses Uvicorn's default worker count. One application Python process was observed.
- The service binds `100.77.238.66:8000`. Its health check only requests `/mobile`; health does not prove Mission 04 package, calendar, database, Telegram, or worker readiness.
- The host reported 45 GiB total disk with about 36 GiB free; memory was 952 MiB total with about 632 MiB available and about 413 MiB of swap in use. The container has no configured Docker memory limit (`HostConfig.Memory=0`).
- Persistent external volumes are `nexus-mobile-stage1-archives`, `nexus-mobile-kite-auth`, and `nexus-mobile-analysis-runs`. The analysis volume is mounted writable at `/var/lib/nexus-mobile/analysis/runs`, owned for the container application UID. The expected Mission 04 subdirectory/database was absent. Host-side volume size could not be read as the SSH user because Docker's volume data path returned `Permission denied`.
- `/opt/nexus-mobile/.env` metadata was mode `0600`, owner `ubuntu:ubuntu`; its values were not displayed. The host secrets directory was previously observed as root-owned mode `0700`. Existing Kite API-key/secret and OpenAI secret files are configured; Telegram bot-token, Telegram chat-ID, and Mission 04 operator-token secret files are absent.
- No production process count beyond the single observed application process and no active Mission 04 worker were observed.

**Evidence:** active remote `/opt/nexus-mobile/compose.option-a.yaml` lines 1–66; local launcher [app/__main__.py](../app/__main__.py#L7); active image/container metadata collected read-only.

## 3. Compose configuration review — **NOT READY**

The active OCI file is not the same as the local deployment configuration. Remote `/opt/nexus-mobile/compose.option-a.yaml` uses the old candidate image and mounts only the three existing persistent volumes. It declares Kite and OpenAI secret files, but no Telegram secrets. It has no Mission 04 calendar mount or Mission 04 runtime policy variables. The file's current host configuration hash does not match the running container label.

The local [deploy/compose.production.yaml](../deploy/compose.production.yaml#L1) is not installed as the active OCI file. The local [deploy/compose.mission04-diagnostic.override.yaml](../deploy/compose.mission04-diagnostic.override.yaml#L1) adds references for Telegram and operator secret files, but that overlay is not installed on OCI and does not by itself provide the calendar or required diagnostic policy. No changes were made to either file.

The local app can read supported secret files from `/run/secrets` through [app/config.py](../app/config.py#L10). Production still lacks the Telegram/operator files and the active Compose file does not mount them. The diagnostic runtime additionally requires a calendar path, freshness limits, price tick, history limit, session source reference, and timestamp semantics; these values were absent in the active container environment. `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` defaults to `UNVERIFIED`.

The local [Dockerfile](../Dockerfile#L12) copies `app`, not `data`; [.dockerignore](../.dockerignore#L8) excludes `data/**`. Accordingly, the calendar cannot be assumed to arrive in the production image. A future release needs an explicit, reviewed calendar packaging or read-only mount plan.

The existing Compose security posture (non-root app user, read-only root filesystem, external persistent volumes, restricted capabilities, health check, and restart policy) is useful prior art, but not proof that the Mission 04 paths, secret readability, or policy are configured correctly.

## 4. Calendar readiness — **NOT READY**

The local artifacts are readable and parse with the current loader:

- `data/mission04/nse_equity_derivatives_calendar_2026.json`: SHA-256 `6225AC4C5629A0C5BA13E5A5AC6D3B140683A15116AA1A88F4CC45445E0C6670`. Its metadata identifies the 2026 NSE equity-derivatives calendar and contains source-reference/verification fields. The audit verified local schema/loader behavior, not the underlying official source independently.
- `data/mission04/nse_trading_calendar_2027.json`: SHA-256 `722A9DD5DB70BB53F1E5C7619E7F7A6E91069320E9798B36DBB3A9D8CC5F9B88`. It is explicitly `PROVISIONAL_OPERATOR_PROVIDED`, timezone `Asia/Kolkata`, weekday rule Monday–Friday, with ten supplied holiday dates: Jan 26, Mar 10, Mar 22, Mar 26, Apr 14, Apr 15, Apr 19, May 17, Jun 16, and Oct 29, 2027. These dates are not represented here as officially verified NSE holidays.

`TradingCalendar` handles timezone, year, stale/malformed/missing artifact, explicit open/closed dates, and weekends; unverified/missing official artifacts do not yield an `OPEN` result. The simple 2027 operator calendar distinguishes its provisional status in its result. The `is_trading_day` helper uses `Asia/Kolkata`, rejects weekends and supplied holidays, and fails closed on a missing/malformed annual file. The test suite contains a case for each of the ten supplied 2027 holidays.

**Confirmed defect:** `is_trading_day()` constructs `nse_trading_calendar_{year}.json` at [calendar.py](../app/mission04/calendar.py#L409). The 2026 artifact instead has the legacy filename `nse_equity_derivatives_calendar_2026.json`. The reminder scheduler calls `is_trading_day()` before its `_calendar_for()` fallback at [reminder_scheduler.py](../app/mission04/reminder_scheduler.py#L81) and [reminder_scheduler.py](../app/mission04/reminder_scheduler.py#L113). Offline reproduction for 2026-12-17 returned calendar status `OPEN`, while the reminder gate returned `False`. As a result, the 2026 reminder is skipped.

**Provisional-calendar safety gap:** `Mission04Worker.run_cycle()` checks `calendar_result.status is CalendarStatus.OPEN` at [worker.py](../app/mission04/worker.py#L297), then builds a session window; it does not reject `calendar_result.provisional`. The separate `session_window_from_calendar()` helper rejects provisional status, but the worker's direct construction bypasses that helper. Production must not treat a provisional weekday as verified trading eligibility without an explicit policy decision.

No calendar file was found in the active OCI image or under the expected remote Mission 04 data path. Missing future-year artifacts fail closed in the current helper/loader; they must still be mounted at a configured path.

## 5. Kite integration readiness — **NOT READY**

No Kite API call or authentication refresh was made. The actual live session validity, profile response, current instrument master, quote freshness, and candle timestamp semantics therefore remain unverified.

The Mission 04 Kite wrapper exposes only `instruments`, `historical_data`, and `ltp` through `_KiteReadOnlyClientView` at [kite_market_data.py](../app/mission04/kite_market_data.py#L62); a source search found no order placement, modification, or cancellation method in `app/mission04`. The historical-candle path refuses strategy use unless candle timestamps are explicitly configured as `CANDLE_OPEN` ([kite_market_data.py](../app/mission04/kite_market_data.py#L235)); the diagnostic settings default to `UNVERIFIED` ([mission04_diagnostic.py](../app/routes/mission04_diagnostic.py#L232)).

Spot identity and monthly futures validation are implemented in [instrument_registry.py](../app/mission04/instrument_registry.py#L90): the registry checks freshness, exact spot identity, expiry, contract cycle, positive lot size, and monthly contract selection. Lot size is taken from instrument metadata rather than hardcoded. However:

- Production Mission 04 policy settings are absent.
- The diagnostic route constructs `KiteReadOnlyMarketDataAdapter` without `futures_metadata_resolver` ([mission04_diagnostic.py](../app/routes/mission04_diagnostic.py#L126)). The adapter rejects futures rows unless they contain explicit `underlying` and `contract_cycle` metadata and a valid tick size ([kite_market_data.py](../app/mission04/kite_market_data.py#L486)). Whether the actual production Kite master supplies all required metadata is unverified.
- The required timestamp interpretation, tick policy, quote/master freshness policy, session-source reference, and max history range are not configured in OCI.
- Authentication/session validity and the active Kite integration were not checked against Kite. Existing secret-file presence does not establish that the session is valid.

The application startup currently initializes its existing Kite session and may refresh the instrument master when credentials are configured ([main.py](../app/main.py#L44)). This audit did not restart the application or invoke that path.

## 6. Paper engine safety — **NOT READY**

The FastAPI lifespan imports/starts `Mission04ReminderScheduler` only; it does not construct or start `Mission04Worker` ([main.py](../app/main.py#L67), [main.py](../app/main.py#L95)). The dashboard status route is a `GET` and has no trading controls. Opening the dashboard or starting the reminder scheduler does not start the trading worker.

The reviewed source is paper-only:

- No live order method was found in `app/mission04`; Kite interaction is limited to the read-only adapter described above.
- `paper_trades.trading_date` is unique, quantity must equal actual `lot_size`, and persisted trade/events use uniqueness/idempotency controls ([database.py](../app/mission04/database.py#L103), [database.py](../app/mission04/database.py#L117)).
- Paper entry validates persisted signal/session, post-authentication opportunity time and entry cutoff before writing the trade ([paper_execution.py](../app/mission04/paper_execution.py#L248)).
- Monitoring validates contract/quote freshness and records recovery-required state for unverifiable conditions ([trade_monitor.py](../app/mission04/trade_monitor.py#L260)).
- Stop-loss evaluation uses completed regular spot candles at/after entry ([trade_monitor.py](../app/mission04/trade_monitor.py#L91)); target, stop, and square-off priorities are represented as square-off first, stop second, target third ([trade_monitor.py](../app/mission04/trade_monitor.py#L54)).
- Daily uniqueness prevents a second paper trade for the same date; restart tests cover open-position recovery in the local suite.

These are source-level safeguards, not production behavior: the deployed image lacks the implementation. The worker's provisional-calendar acceptance gap in section 4 must also be resolved before enabling it. The worker was not started.

## 7. Reminder scheduler and Telegram — **NOT READY**

The local reminder scheduler uses explicit `Asia/Kolkata` and 09:10, checks every 30 seconds, serializes evaluations with an `asyncio.Lock`, moves synchronous evaluation off the event loop with `asyncio.to_thread`, and acquires a five-minute SQLite worker lease. It evaluates on application startup with catch-up, then polls; app shutdown calls `stop()` ([reminder_scheduler.py](../app/mission04/reminder_scheduler.py#L15), [reminder_scheduler.py](../app/mission04/reminder_scheduler.py#L48), [main.py](../app/main.py#L105)).

Persisted task claims are keyed by trading date/task name, and a lease/fencing token protects completion ([scheduler.py](../app/mission04/scheduler.py#L60), [repository.py](../app/mission04/repository.py#L385), [repository.py](../app/mission04/repository.py#L1325)). The full suite includes restart, duplicate-claim, catch-up, weekend/holiday, non-overlap, and “does not create trading worker” tests. It also includes delivery-selection/failure tests. There is no equivalent 2026 legacy-calendar gate test, which is why the confirmed defect is not caught by the passing suite.

The delivery builder selects Telegram only when both credentials are present; otherwise it uses the console fallback ([telegram.py](../app/mission04/telegram.py#L43)). Telegram delivery uses an HTTPS POST with a ten-second timeout and validates HTTP status and the response's `ok` value. The reminder catches delivery errors; it records them as `SKIPPED` rather than `SUCCEEDED`, so a failed Telegram send is not represented as delivered ([reminder.py](../app/mission04/reminder.py#L68), [scheduler.py](../app/mission04/scheduler.py#L83)). `SKIPPED` is terminal for later claims, and the per-process catch-up-date set also suppresses repeated 30-second retries. This ensures at most one attempt for that date but means a transient failure is not retried that day.

Remaining reliability concerns:

- The catch-up check only rejects times before 09:10. It does not impose an upper cutoff, so a first startup late in the evening can still attempt that day's reminder.
- `_run()` catches and discards exceptions without logging ([reminder_scheduler.py](../app/mission04/reminder_scheduler.py#L128)), reducing visibility into failures.
- `stop()` cancels the asyncio task; an already-running synchronous function in `asyncio.to_thread` cannot be forcibly cancelled and may continue in its worker thread.
- The in-memory lock is per process. Persisted claims/leases are intended to coordinate processes sharing the same SQLite database, but simultaneous application instances and filesystem-level SQLite locking were not stress-tested on OCI. OCI currently runs one container/process.
- No Telegram secrets are present in the active OCI configuration, and no reminder was sent during the audit.
- The 2026 annual filename mismatch prevents 2026 reminders before the scheduler reaches the legacy fallback.

## 8. Database and persistence — **READY WITH CONDITIONS**

At runtime, [main.py](../app/main.py#L60) defaults Mission 04 to `ANALYSIS_RUNS_PATH/mission04/mission04.sqlite3`; OCI sets `ANALYSIS_RUNS_PATH=/var/lib/nexus-mobile/analysis/runs`, mounted from the persistent external `nexus-mobile-analysis-runs` volume. The volume is writable by container UID 10001, and `Mission04Database` creates the parent directory before migration ([database.py](../app/mission04/database.py#L276)).

The database uses SQLite WAL, `synchronous=FULL`, a 5,000 ms busy timeout, and `BEGIN IMMEDIATE` for writes. Current schema version is 4; migrations run automatically during database construction ([database.py](../app/mission04/database.py#L9), [database.py](../app/mission04/database.py#L310), [database.py](../app/mission04/database.py#L357)). No Mission 04 database was present, opened, migrated, or modified during this audit.

No standalone production migration is known to be required; first application startup with the Mission 04 code will create the database and apply its migrations. This is a production write and needs an approved pre-deployment backup and rollback plan. Backups must be SQLite-consistent and account for WAL state; do not copy only the main database file while it is active. The size of the underlying Docker volume could not be read from the available SSH account.

## 9. Dashboard and API security — **NOT READY**

The local `GET /api/mission04/status` route depends on `private_auth_client` and reads dashboard/repository/calendar state ([mission04_ui.py](../app/routes/mission04_ui.py#L36)). It reports unavailable values when the repository/data is unavailable and distinguishes no scan from a recorded zero. The response is a read-only status representation; it does not call the trading worker.

The private-client gate authorizes loopback/private/link-local addresses and configured proxy addresses ([private_client.py](../app/auth/private_client.py#L7)); it is network/IP gating, not end-user authentication. Tailscale identity/ACL behavior and proxy configuration were not independently verified. The diagnostic `POST /api/mission04/market-data/diagnostic` is separate and requires both private-client and operator-bearer dependencies; it was not invoked. No diagnostic token value is included in this report.

The live image lacks the Mission 04 route/package. Its health check only verifies `/mobile`, so existing health status does not establish M04 route availability. No protected diagnostic endpoint was called.

## 10. Deployment prerequisites — **NOT READY**

Do not deploy until all of the following are satisfied and independently approved:

1. Reconcile the running-container Compose hash against the exact active file and environment; preserve the current Compose and image for rollback.
2. Produce and approve an immutable release image containing the reviewed Mission 04 code; record its digest and verify the image contents. The currently running image is pre-Mission-04.
3. Decide and verify the production calendar installation path. Install the exact reviewed 2026 artifact and clearly labeled provisional 2027 artifact; do not label 2027 officially verified. Ensure the active image/mount actually includes them.
4. Fix and test 2026 reminder gating. Decide explicitly whether the provisional 2027 calendar may authorize worker execution; current worker behavior does not enforce the provisional flag.
5. Approve all Mission 04 runtime policy values, including timestamp semantics, allowed freshness, explicit tick, history bound, session source reference, and futures metadata resolution. Confirm the production instrument master supports the resolver contract without guessing.
6. Provision Telegram token, chat ID, and diagnostic operator token through approved secret files; verify ownership, mode, container readability, and Compose mount paths without exposing values. Kite session validity remains a separate operational check.
7. Verify persistent volume ownership and free space with sufficient host privileges; create and test a consistent backup/restore procedure before first startup migration.
8. Reconcile the production status/API auth network boundary with actual Tailscale ACLs and trusted proxy configuration.
9. Treat application startup as potentially Kite-active: its existing lifecycle initializes Kite and may refresh instruments. Obtain explicit authorization for that external behavior before a future restart.
10. Keep the Mission 04 trading worker stopped. Independently verify that the approved release and startup path still start only the reminder scheduler.

## 11. Rollback plan — **NOT VERIFIED**

Before any approved deployment, capture a restorable copy of the exact active Compose file and `.env` metadata/configuration, preserve the current image by immutable digest, and take SQLite-consistent backups of all affected persistent data. Verify that the backup can be restored. Do not delete the Mission 04 database on rollback; a newer schema may not be readable by the previous image. Decide whether to restore the previous image/configuration while preserving the database, or to perform a separately approved database restore from a known-good backup.

The active remote file references the existing `nexus-mobile:candidate-20261205` image, but the current rendered configuration hash differs from the running container label. The actual rollback Compose/configuration pair and backup artifacts have not been reconciled or restore-tested. Consequently no production rollback command can be certified safe from this audit.

## 12. Outstanding risks

- Confirmed 2026 reminder false-negative due to calendar filename mismatch.
- Provisional 2027 calendar can be treated as `OPEN` by the worker because it checks status but not `provisional`.
- OCI lacks the Mission 04 package, calendars, Telegram credentials, operator secret, and required M04 policy configuration.
- Futures contract identity/cycle enrichment is not wired to the diagnostic adapter; actual production master compatibility is unknown.
- Candle timestamp semantics are unverified and block historical strategy use by design.
- Compose hash mismatch must be resolved; its cause is unknown.
- Read-only status authorization relies on private IP/proxy checks; external ACL identity has not been verified.
- Catch-up currently has no end-of-day cutoff; scheduler loop exceptions are silent; a running `to_thread` call may outlive task cancellation.
- Actual Kite session, broker metadata, market quote freshness, OCI volume free space, and database restore procedure were not verified.

## 13. Exact commands proposed for a future approved deployment

These commands were **not run**. Only the read-only preflight commands below are currently grounded in the observed OCI project/service/path. They reveal no secret values:

```sh
cd /opt/nexus-mobile
docker compose --project-name nexus-mobile \
  --file /opt/nexus-mobile/compose.option-a.yaml config --quiet
docker compose --project-name nexus-mobile \
  --file /opt/nexus-mobile/compose.option-a.yaml ps
docker inspect --format '{{.Id}} {{.Image}} {{.State.Health.Status}}' nexus-mobile
docker image inspect --format '{{.Id}} {{json .RepoDigests}}' nexus-mobile:candidate-20261205
```

The first command validates only the currently installed base file; it does not make the deployment ready. No exact write/deploy or rollback command is proposed because the approved Mission 04 Compose overlay/path, release image digest, calendar mount, secret files, policy values, and verified backup/restore destination do not exist on OCI or have not been approved. Supplying an `up`, `restart`, secret-copy, or restore command now would invent deployment operands and could change the running production service. After the prerequisites above are closed, prepare and review an exact command sequence against the then-current Compose project `nexus-mobile`, service `nexus-mobile`, and active file `/opt/nexus-mobile/compose.option-a.yaml`; do not infer that the local `deploy/` files are installed remotely.

## Verification performed

- `python -m pytest -q tests` — **680 passed**.
- `python -m compileall -q app tests` — **passed**.
- Offline calendar reproduction — `TradingCalendar` reports `OPEN` for 2026-12-17; `is_trading_day()` reports `False`.
- Both local calendar JSON files parsed; 2027 provisional schema and ten holiday entries confirmed.
- Read-only source search found no Kite order-placement/modification/cancellation methods under `app/mission04`.
- Production health, running image, Compose metadata, mount names, non-secret environment settings, and filesystem metadata were inspected without changing production.
- `git diff --no-index --check -- NUL docs\mission04-phase-9.8-production-readiness-audit.md` — passed; the report is untracked, so the no-index form was used.

## Overall decision: **NOT APPROVED FOR DEPLOYMENT**

The local test suite passes, but production is running a pre-Mission-04 image with missing deployment artifacts/configuration; the 2026 reminder path is defective; worker use of provisional calendar status is not gated; and critical Kite, secrets, backup/rollback, and authorization assumptions remain unresolved. No deployment, production restart, Kite request, Telegram delivery, diagnostic request, database migration, or worker startup was performed.
