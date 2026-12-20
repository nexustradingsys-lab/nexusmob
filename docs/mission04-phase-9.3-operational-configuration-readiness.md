# Mission 04 Phase 9.3 — Operational Configuration Readiness

**Historical record:** its instrument-master and runtime-setting requirements
are superseded by the [current runtime matrix](mission04-runtime-configuration-matrix.md).

## Scope and verdict

This is a documentation-only readiness review. No live Kite request, OCI/SSH/Docker operation, diagnostic request, paper execution, or worker startup was performed.

**Verdict: NOT READY for trading execution.** The timestamp convention is now verified and a 2026 authoritative-derived calendar artifact exists locally, but production calendar mounting, approved policy values, and the operator secret still require provisioning. The trading worker is dependency-injected and is not wired to the diagnostic route's environment configuration or started by the API lifecycle.

## Phase 9.5 verification update

Timestamp and calendar evidence have changed since the original review:

- The NIFTY 50 timestamp gate is now verified as `CANDLE_OPEN`; the real 15-minute Kite response and the Mission 04 adapter completion boundary were validated by the Phase 9.4B tests.
- A local 2026 calendar artifact is now derived from the official NSE F&O holiday-master API and official NSE circular records:
  - `data/mission04/nse_equity_derivatives_calendar_2026.json`
- The artifact has `schema_version=1`, `calendar_year=2026`, `market_segment=NSE_EQUITY_DERIVATIVES`, and a timezone-aware verification timestamp.
- It contains 245 explicitly listed open weekdays, 19 closed-date entries, and two special sessions.
- The Union Budget live session on 2026-02-01 was validated as 09:15–15:30 IST and covers Mission 04’s fixed 09:45–15:00 operating window, so the calendar evaluates it `OPEN`.
- The Diwali Muhurat session on 2026-11-08 was validated as 14:20–15:40 IST and does not cover the fixed window, so Mission 04 evaluates it `CLOSED`.
- The artifact must be rechecked against later NSE amendments, and a 2027 artifact must be acquired before the calendar year changes.

The remaining verdict is still **NOT READY**: production policy values and the diagnostic operator secret remain human-approved inputs, the actual container calendar mount is not established, and no Mission 04 worker deployment is authorized.

The existing diagnostic endpoint remains read-only and fail-closed. Its environment configuration must not be treated as proof that a separately constructed `Mission04Worker` is configured or safe to start.

## 1. NIFTY trading calendar

### Authoritative sources

Use the official NSE sources:

- [NSE Exchange Communication — Holidays](https://www.nseindia.com/resources/exchange-communication-holidays): obtain the target year's holiday notice for the **Equity Derivatives / Futures & Options** segment.
- [NSE Exchange Communication — Circulars](https://www.nseindia.com/resources/exchange-communication-circulars): check for subsequent amendments and separately announced special or exceptional sessions.
- [NSE Market Timings](https://www.nseindia.com/market-data/market-timings): use the applicable official session-time reference.

The NSE pages could not be retrieved by the documentation fetcher during this review (requests timed out). No holiday list or calendar dates were copied or inferred. An operator must open the official NSE pages and verify the current notices directly before creating an artifact.

Do not substitute a third-party calendar, an equity-only calendar, or the synthetic fixtures in `tests/mission04/test_calendar.py`.

### Required artifact schema

`TradingCalendar` accepts a JSON object with these required keys:

| Key | Required shape and validation |
|---|---|
| `schema_version` | Integer exactly `1`. |
| `calendar_version` | Non-empty string identifying the reviewed artifact/version. |
| `calendar_year` | Positive integer; must equal the year of the date being evaluated. |
| `market_segment` | Non-empty string; must be exactly `NSE_EQUITY_DERIVATIVES`. |
| `source_description` | Non-empty description of the official NSE notice(s) used. |
| `source_reference` | Non-empty reference to the official annual notice/circular; amendments should also be traceable. |
| `verified_at` | ISO-8601 timestamp with timezone/UTC offset. It must not be in the future and must be no older than the configured maximum age. Record the actual time the reviewer verified the artifact, not an invented or backdated time. |
| `effective_from`, `effective_to` | ISO `YYYY-MM-DD` dates in `calendar_year`; `effective_from` must not follow `effective_to`. Use a range covering the intended operating dates. |
| `open_dates` | List of unique ISO dates within the year and effective range. Open dates cannot be weekends. |
| `closed_dates` | List of unique ISO dates within the year and effective range. A date cannot also be explicitly open or a special session. |
| `special_sessions` | List of objects described below. A date cannot also appear in `open_dates` or `closed_dates`. |

Each `special_sessions` object requires:

| Key | Required shape and validation |
|---|---|
| `date` | Unique ISO date within `calendar_year` and the effective range. |
| `open_time`, `close_time` | Local `HH:MM` wall-clock times; opening must precede closing. |
| `timezone` | Must be `Asia/Kolkata`. |
| `description`, `source_reference` | Non-empty description and a reference to the official NSE notice/circular authorizing that session. |

The parser rejects duplicate or out-of-year dates, conflicting classifications, special-session dates classified as ordinary open/closed dates, and ordinary weekend `open_dates`. A weekday not explicitly classified as open, closed, or special evaluates to `UNVERIFIED`, not open. A weekend is closed unless an explicit special session is listed.

Mission 04's operating window is fixed at 09:45–15:00 IST. A special session that does not cover that entire window is treated as `CLOSED` by Mission 04, even if NSE permits trading during some other hours.

### Acquisition and validation procedure

1. Determine the calendar year needed for the planned operating date. If NSE has not published the applicable annual notice, stop; do not fill the gap with a prior year or estimated dates.
2. Download the NSE annual notice applicable to Equity Derivatives/Futures & Options from the official holidays page. Record its exact title, circular/notice identifier, publication date, and official URL in the artifact's source metadata.
3. Review the official circular archive for later amendments, extraordinary trading holidays, weekend sessions, and special sessions. Record each applicable notice in the source references.
4. Reconcile all applicable dates against the official notices. Every weekday in the artifact's effective range must be explicitly classified as open, closed, or special. An omitted weekday remains `UNVERIFIED` at runtime.
5. Transcribe the reviewed dates into the schema above. Do not use an empty or partial list to imply a full-year open calendar.
6. Set `verified_at` to the real, timezone-aware time of the completed source review. Re-review and update the artifact/version and verification time after any relevant amended or special-session circular.
7. Check the JSON syntax and run the existing calendar suite:

   ```powershell
   python -m pytest tests/mission04/test_calendar.py -q
   ```

   This suite uses synthetic fixtures; it validates code behavior, **not** the authenticity or completeness of an operational calendar. Before installation, independently validate the actual artifact against its cited circulars and exercise `TradingCalendar.from_file`/`evaluate` for dates across its effective range using an explicit timezone-aware check time and the proposed max-age policy.
8. Install the artifact through an approved read-only file/mount process at the selected container path. `MISSION04_CALENDAR_PATH` must point to a readable artifact inside the container. Neither the additive diagnostic override nor the local candidate Compose file currently declares a calendar-file mount; the active production base is not available locally to verify whether it already has one.

**Current state:** a derived 2026 local artifact exists at `data/mission04/nse_equity_derivatives_calendar_2026.json`. It is not yet mounted or configured for production. Its completeness and freshness require a recheck against later NSE amendments before deployment.

## 2. Mission 04 policy configuration

The ranges below are those enforced by the diagnostic configuration loader in `app/routes/mission04_diagnostic.py`. Except where a recommendation is explicitly supported, values require an operator decision; test fixture values are not production recommendations.

| Environment variable | Required / default | Allowed range or validation | Purpose | Human approval / supported guidance |
|---|---|---|---|---|
| `MISSION04_CALENDAR_PATH` | Required; no default | Non-empty path; must resolve to a file readable by the application | Selects the verified calendar artifact | **Required.** Choose the container path and provide a read-only mount. No artifact/path is currently available. |
| `MISSION04_CALENDAR_MAX_AGE_SECONDS` | Required; no default | Positive integer seconds; no code-defined upper bound | Maximum age of `verified_at` | **Required.** No official source specifies an acceptable freshness duration. Choose and approve a limit that triggers timely review of amendments. |
| `MISSION04_MASTER_MAX_AGE_SECONDS` | Required; no default | Positive integer seconds; no code-defined upper bound | Maximum age for the Kite instrument-master snapshot | **Required.** Kite documents that the instrument dump is generated daily and recommends requesting it once daily, ideally around 08:30. That supports a daily refresh process, but does not define a safe numeric expiry. Approve a limit consistent with the refresh schedule. |
| `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS` | Required; no default | Positive integer seconds; no code-defined upper bound | Maximum permitted age of a futures quote's source timestamp | **Required.** Select an age budget and verify it against measured exchange/Kite timestamps and host clock quality; Kite documentation does not prescribe a safe threshold. |
| `MISSION04_PRICE_TICK` | Required; no default | Positive, finite decimal | Validates paper-entry quote alignment to the configured tick | **Required.** Confirm against `tick_size` in the current selected NIFTY monthly futures record in the Kite instrument master. Reconfirm when the selected contract/master changes; do not copy the synthetic `0.05` test value. |
| `MISSION04_QUOTE_CLOCK_SKEW_SECONDS` | Required; no default | Non-negative integer seconds | Permitted source timestamp skew relative to the local reference clock | **Required.** No authoritative value is established. Approve against monitored host time synchronization and observed quote timestamps; zero is supported but may reject data if clocks disagree. |
| `MISSION04_MAX_HISTORY_RANGE_SECONDS` | Required; no default | Positive integer; maximum `22500` seconds (6h15m) | Caps requested historical candle range | **Required.** `22500` is the code-enforced maximum corresponding to one regular session; choose the smallest range sufficient for the diagnostic. |
| `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE` | Required; no default | Non-empty string; no URL/schema validation | Records the source for regular-session policy | **Required.** Supply a traceable official NSE market-timings reference/circular and obtain operational approval. A non-empty string alone does not prove the source is authoritative. |
| `REQUEST_TIMEOUT_SECONDS` | Optional; default `10` in `Settings.from_env` | The diagnostic route requires an integer from `1` through `15` | Bounds individual Kite requests | Existing default `10` is supported by the implementation. Keep it unless an approved latency policy requires otherwise. A zero, negative, or value above `15` blocks the diagnostic. |
| `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` | Optional; defaults to `UNVERIFIED` | Exactly `UNVERIFIED` or `CANDLE_OPEN` (case-normalized) | Declares whether a Kite historical candle timestamp labels its opening time | **Verified as `CANDLE_OPEN`** by Phase 9.4B observed 15-minute and 1-minute NIFTY 50 data. Leave as `CANDLE_OPEN` in the local configuration. |
| `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` | Optional; no default | Must be a recognized `zoneinfo` timezone when supplied | Interprets a naive timestamp before UTC normalization | Leave unset unless actual Kite output is observed to be naive and its timezone is independently established. The adapter rejects naive timestamps when unset. |

The diagnostic route requires these environment settings; they are not all read from a shared Mission 04 worker configuration. `Mission04Worker` receives a `TradingCalendar`, market-data providers, `PaperExecutionPolicy`, and `MasterFreshnessPolicy` through its constructor. The repository has no production worker bootstrap that maps the variables above into those dependencies. The API entry point does not start the worker. Therefore, setting the diagnostic variables does **not** configure or authorize trading execution.

The example values in `tests/mission04/test_diagnostic_route.py` (including calendar/master/quote ages, tick, skew, and history range) are synthetic test inputs only.

### Phase 9.5 production-value status

| Variable | Exact status |
|---|---|
| `MISSION04_CALENDAR_PATH` | **Human input required.** The verified local artifact is `data/mission04/nse_equity_derivatives_calendar_2026.json`; production needs an approved in-container path and read-only mount. |
| `MISSION04_CALENDAR_MAX_AGE_SECONDS` | **No production value approved.** A 7-day age (`604800`) is a conservative local-test recommendation only; the operator must approve it and the amendment-review cadence. |
| `MISSION04_MASTER_MAX_AGE_SECONDS` | **No production value approved.** A daily refresh around 08:30 supports a 24-hour age (`86400`) as a candidate, but this exact value requires operator approval. |
| `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS` | **No production value approved.** The implementation's 30-second paper-monitoring budget supports a candidate of `30`, but measured exchange/Kite timestamp behavior and host clock quality must approve it. |
| `MISSION04_PRICE_TICK` | **No production value approved.** It must come from the live selected NIFTY monthly futures `tick_size`; do not assume `0.05`. |
| `MISSION04_QUOTE_CLOCK_SKEW_SECONDS` | **No production value approved.** A 1-second candidate matches existing tests but has no measured host-clock evidence. |
| `MISSION04_MAX_HISTORY_RANGE_SECONDS` | **Candidate `22500` supported as the code maximum.** It is a local/diagnostic ceiling for one regular session, not an operator-approved worker value. |
| `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE` | **Human input required.** A traceable approved reference is `https://www.nseindia.com/market-data/market-timings`; the exact reference text and approval record must be recorded. |
| `REQUEST_TIMEOUT_SECONDS` | **Existing implementation default `10` is supported.** It remains valid only in the range `1`–`15`. |
| `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` | **Approved local setting: `CANDLE_OPEN`.** It must remain `UNVERIFIED` until a verified configuration is intentionally approved for use. |
| `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` | **Leave unset.** Observed Kite timestamps were timezone-aware `+05:30`; no naive fallback is needed. |

## 3. Kite candle timestamp semantics

### Evidence inspected

- The read-only adapter in `app/mission04/kite_market_data.py` refuses strategy candle retrieval unless `CandleTimestampSemantics.CANDLE_OPEN` is explicitly selected.
- The adapter parses an aware timestamp and normalizes it to UTC. A naive timestamp is rejected unless a timezone is explicitly supplied.
- `candle_engine.normalize_spot_candles` treats the incoming timestamp as `candle_open_at`, derives close time by adding the 15-minute interval, and admits the candle only when its close time is no later than the explicit reference time.
- Tests assert that behavior with synthetic timestamps. They are implementation-contract tests, not observations of the Kite service.
- The [official Kite Connect historical-data documentation](https://kite.trade/docs/connect/v3/historical/) describes candle records and shows timestamps with a `+0530` offset. Its example request covers 09:15–09:20 and its sample minute records are labelled 09:15 through 09:20. The documentation does not explicitly define whether an interval timestamp is its opening boundary or closing boundary.

### Verification verdict

**Verified by observed Kite historical data.** NIFTY 50 15-minute timestamps are aware `+05:30` opening labels. Six 15-minute bars matched 15 one-minute bars beginning at the same timestamp; the preceding-bucket interpretation matched no eligible bar. Mission 04 normalizes the aware timestamp to UTC and derives close time as open plus 15 minutes.

Set `MISSION04_CANDLE_TIMESTAMP_SEMANTICS=CANDLE_OPEN`. Leave `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` unset because the observed 15-minute and 1-minute response timestamps were timezone-aware. This setting removes the timestamp gate but does not remove the separate calendar, policy, secret, or deployment blockers.

### Safe read-only verification procedure

After separate authorization and without starting Mission 04:

1. Use the existing approved `KiteAuthSession` and the fixed NIFTY 50 spot identity resolved from the Kite instrument master. Do not accept caller-supplied tokens or arbitrary instruments.
2. After market close, request a bounded historical sample containing multiple completed 15-minute NIFTY 50 candles and the corresponding 1-minute candles for the same period. Record the raw returned timestamp values and whether each has an offset; do not record credentials, tokens, or authorization headers.
3. For each completed 15-minute candle, compare its timestamp and OHLC with aggregates of the corresponding 1-minute candles and with an independent, authoritative NSE index-data reference for the same date and interval. Specifically establish whether a bar labelled 09:15 covers 09:15–09:30 or a different window. Repeat across multiple completed intervals and at least two trading dates.
4. Have a second operator independently review the raw timestamps, offset handling, request range, and OHLC alignment. Preserve a redacted evidence record with dates, intervals, timezone offsets, and comparison results.
5. Set `CANDLE_OPEN` only after the evidence unambiguously establishes opening-time labels and an authorized operator approves the result. If observations conflict, are ambiguous, or return naive timestamps without established timezone, leave semantics `UNVERIFIED` and block trading. Set `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` only if a naive value is actually observed and its timezone is independently proven.

No live order, paper worker startup, or diagnostic endpoint request is part of this verification.

## 4. Diagnostic operator secret

| Item | Requirement |
|---|---|
| Secret name | `mission04_diagnostic_operator_token` |
| Environment fallback | `MISSION04_DIAGNOSTIC_OPERATOR_TOKEN` |
| Default file path | `/run/secrets/mission04_diagnostic_operator_token`; `SECRETS_DIR` can change the directory |
| Minimum enforced size | At least 32 UTF-8 bytes. This is a length check, not an entropy assessment. Provision a high-entropy random token of at least that size through the approved secret manager. |
| Current Compose source | `/opt/nexus-mobile/secrets/mission04_diagnostic_operator_token.txt` in the local candidate/override; the active production base and its exact secret declaration must still be verified before use. |
| Application identity in the local candidate | UID/GID `10001:10001`. Confirm the actual active image identity and file-backed secret mount behavior before selecting host ownership/mode. |
| Failure behavior | Missing, unreadable, or shorter-than-required configured token makes operator authorization fail closed with HTTP 503. A missing or incorrect bearer credential is rejected with HTTP 401. |

### Provisioning and rotation procedure

1. Have the designated owner create a dedicated token in the approved secret manager; do not reuse Kite, application, or user credentials. Do not put the value in Git, `.env`, shell arguments/history, logs, tickets, or chat.
2. Materialize it only via the approved secret-delivery mechanism at the declared host path. Restrict the containing directory and file to trusted administrators and the application identity. For the local candidate's numeric UID/GID, a root-owned file readable by GID `10001` (for example `root:10001`, mode `0440`) is a least-privilege target **only if** the host/container identity mapping and file-backed Compose secret semantics are confirmed. Do not assume a Compose `mode` setting changes permissions for a file-backed secret. Never make the secret world-readable or writable.
3. Verify presence, owner, mode, and byte count only; never `cat`, hash, print, or otherwise read the token for evidence collection. Ensure the application UID can read the mounted file without returning its contents.
4. Confirm the secret is mounted read-only at `/run/secrets/mission04_diagnostic_operator_token` (or the explicitly configured `SECRETS_DIR`) and that the application reads it at startup. The setting is loaded into process configuration; changing the file alone is not a rotation.
5. For rotation, provision a new value through the same secret manager, atomically replace the source file with the same least-privilege access, then—only after separate deployment approval—recreate the API container so the mount and startup-loaded setting refresh. Update the authorized operator's secret-store reference and retire the old token. Do not expose either value during the change.

The Compose override declares only the diagnostic operator secret. Its presence does not supply the calendar artifact or the other policy settings.

## 5. Deployment configuration preparation

### Compose identity and exact future invocation

The verified production base is `/opt/nexus-mobile/compose.option-a.yaml`, with `/opt/nexus-mobile/.env` and service `nexus-mobile`. The additive local override is `deploy/compose.mission04-diagnostic.override.yaml`; when separately approved and placed on the host its intended path is `/opt/nexus-mobile/compose.mission04-diagnostic.override.yaml`. It adds the `mission04_diagnostic_operator_token` secret to that service.

The local `deploy/compose.production.yaml` is a candidate, not the verified active base; do not substitute it. The active production YAML is not in this workspace, so an exact merge against it has not been validated. The local override also does not add a calendar mount or configure a worker.

The following are **future commands only**; they were not run. Use the same verified Compose project name and interpolation inputs as the active deployment. `VERIFIED_ACTIVE_COMPOSE_PROJECT` is a placeholder that must be populated from approved host evidence, not guessed. The explicit `--env-file` identifies the known `.env` file but does not reproduce shell/environment interpolation overrides by itself. **Stop** if the original Compose file identity, project name, or interpolation inputs cannot be established.

Validation-only command, after the reviewed override and all required files/settings are present:

```sh
docker compose \
  --project-directory /opt/nexus-mobile \
  --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml \
  config --quiet
```

Apply command, only after separate deployment approval and successful validation:

```sh
docker compose \
  --project-directory /opt/nexus-mobile \
  --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml \
  up -d nexus-mobile
```

Do not print or share full rendered Compose configuration or the `.env` file. Validate only named, non-secret settings through the approved redacted evidence procedure.

### Required configuration and pre-deployment checks

- [ ] Recheck the target year's official NSE Equity Derivatives holiday notice and every later amendment/special-session circular; update and validate the calendar artifact. Do not deploy with a missing, stale, partial, or unverified calendar.
- [ ] Choose a container path and add a separately reviewed read-only artifact mount to the verified active Compose base (or a reviewed additive fragment). Confirm the application UID can read the artifact. The current diagnostic override does not do this.
- [ ] Approve the required ages, quote skew, price tick, history range, and official regular-session source reference in the matrix above. Record their rationale and source; do not copy test values.
- [ ] Preserve `MISSION04_CANDLE_TIMESTAMP_SEMANTICS=CANDLE_OPEN` for the verified open-time interpretation. Keep `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` unset for observed timezone-aware Kite timestamps.
- [ ] Provision the operator token via the approved secret process; verify metadata and read access only. If the route is enabled without an available token, authorization must fail closed.
- [ ] Verify `REQUEST_TIMEOUT_SECONDS` is 1–15 for the diagnostic (default 10 if unset), and verify all required settings are present using a non-secret allowlist.
- [ ] Reconfirm the exact base YAML identity, Compose project name, interpolation inputs, service, one-replica/one-worker constraint, existing volume mappings, proxy settings, image digest, and rollback image/configuration. Do not infer the original effective configuration from a reconstructed render unless all interpolation inputs are verified.
- [ ] Keep the existing API lifecycle unchanged: no Mission 04 worker service/process is declared by this additive diagnostic override, and no worker may be started as part of this diagnostic configuration.
- [ ] Run the appropriate local tests against the reviewed source artifact; the calendar tests do not attest to real-world calendar data. On the host, use only the separately approved validation command above before considering any apply command.

### Rollback prerequisites

Previously reported production evidence identified:

- Running image: `nexus-mobile:candidate-20261205`, image ID `sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`.
- Rollback image: `nexus-mobile:rollback-pre-candidate-20261205`, image ID `sha256:4f8e4fa5fee029c3dcd8a0852c83547aa467110256a2e349522a3042252c4d27`.
- Persistent volumes to preserve: `/var/lib/nexus-mobile/analysis/runs`, `/var/lib/nexus-mobile/stage1/runs`, and `/var/lib/nexus-mobile/auth`.

These are previously supplied facts, not revalidated in Phase 9.3. Before any future deployment, re-confirm the rollback image exists by immutable digest, retain the exact prior approved Compose artifact and project identity, and verify the pre-deployment image/configuration can be restored. Do not remove volumes, secrets, images, archives, or backups. A safe rollback command cannot be specified from this workspace because the prior Compose artifact and exact image-selection mechanism are not available here; use the approved prior artifact or a separately reviewed rollback configuration. Never use `docker compose down` as a rollback shortcut.

## 6. Remaining blockers and readiness checklist

| Gate | Current evidence | Status |
|---|---|---|
| Authoritative annual NSE Equity Derivatives calendar | No local artifact; official pages timed out in this review; no dates fabricated | **BLOCKED** |
| Complete classifications and special-session coverage | Must be transcribed and cross-checked against official circulars | **BLOCKED** |
| Calendar max age and container mount | No approved value/path/mount established | **BLOCKED** |
| Kite candle boundary semantics | Official documentation examples are not explicit; tests are synthetic; no independent observation | **BLOCKED — keep `UNVERIFIED`** |
| Naive timestamp timezone | No evidence that Kite returns naive timestamps or that a timezone should be assigned | **UNSET** |
| Master/quote freshness, tick and skew policies | Validators/ranges known, production choices not approved; tick must be matched to the selected contract | **BLOCKED** |
| Regular-session source reference | Must cite an applicable official NSE source | **BLOCKED** |
| Diagnostic operator secret | Name/path/minimum length/fail-closed behavior known; no real token provisioned or inspected | **BLOCKED until approved provisioning** |
| Active Compose merge | Active base is not local; override merge and original interpolation inputs are not independently validated here | **BLOCKED until approved evidence/validation** |
| Worker configuration/lifecycle | Worker is constructor-injected; no production environment-to-worker bootstrap is present; API does not start it | **Not configured; do not start** |
| Rollback | Prior tag/digests were previously reported; not revalidated in this phase; matching old Compose artifact must be retained | **Reverify before deployment** |

Deployment readiness requires all blockers to be closed by authorized operators. This review does not authorize enabling the diagnostic route, starting the Mission 04 worker, or deploying any configuration.
