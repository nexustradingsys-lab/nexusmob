# Mission 04 Phase 9.2A — Deployment Readiness

**Historical record:** its instrument-master requirements are superseded by
the [current runtime matrix](mission04-runtime-configuration-matrix.md).

This checklist is for a future, explicitly approved deployment. It does not authorize deployment or a live diagnostic request.

## Before deployment

- [ ] Obtain explicit deployment approval and use the existing production secret-management process.
- [ ] Preserve the verified production Compose base (`/opt/nexus-mobile/compose.option-a.yaml`). The local `deploy/compose.mission04-diagnostic.override.yaml` is an additive fragment that only adds the diagnostic operator secret; review it with the active base rather than replacing that base with `deploy/compose.production.yaml`.
- [ ] After separately placing the reviewed override at `/opt/nexus-mobile/compose.mission04-diagnostic.override.yaml`, combine it with the active base using the same verified Compose project name. Validation-only invocation:
  ```sh
  docker compose --project-directory /opt/nexus-mobile \
    --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
    -f /opt/nexus-mobile/compose.option-a.yaml \
    -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml \
    config --quiet
  ```
  Future apply invocation, only after separate approval:
  ```sh
  docker compose --project-directory /opt/nexus-mobile \
    --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
    -f /opt/nexus-mobile/compose.option-a.yaml \
    -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml \
    up -d nexus-mobile
  ```
  Do not guess the project name or use this override with the local candidate as a replacement.
- [ ] Supply required `MISSION04_*` policy values through the existing production `.env` file. Do not copy sample values or invent calendar data/timestamp semantics; leave timestamp semantics `UNVERIFIED` until independently established.
- [ ] Provision a dedicated `mission04_diagnostic_operator_token` secret with at least 32 bytes of entropy. Do not reuse Kite credentials, generate it in this repository, or expose it in command arguments, shell history, chat, logs, or deployment output.
- [ ] Confirm the secret is available to the container through the declared Docker secret at `/run/secrets/mission04_diagnostic_operator_token`; the application also supports `MISSION04_DIAGNOSTIC_OPERATOR_TOKEN` if the approved configuration process uses environment injection.
- [ ] Confirm the Mission 04 calendar artifact and every required diagnostic policy setting are present:
  - `REQUEST_TIMEOUT_SECONDS` (between 1 and 15 for this diagnostic)
  - The route-wide diagnostic deadline is fixed at 45 seconds; it is not a secret or deployment override.
  - `MISSION04_CALENDAR_PATH`
  - `MISSION04_CALENDAR_MAX_AGE_SECONDS`
  - `MISSION04_MASTER_MAX_AGE_SECONDS`
  - `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS`
  - `MISSION04_PRICE_TICK`
  - `MISSION04_QUOTE_CLOCK_SKEW_SECONDS`
  - `MISSION04_MAX_HISTORY_RANGE_SECONDS` (no more than 22500 seconds)
  - `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE`
- [ ] Leave `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` unset or `UNVERIFIED` unless its meaning has been independently established. In that mode, raw candles may be inspected but are not treated as completed or passed to strategy evaluation.
- [ ] Confirm the deployment keeps the existing non-root UID, read-only root filesystem, temporary filesystem, Kite secret mounts, and persistent Kite authentication volume unchanged.
- [ ] Confirm the application is reachable only through the intended private-network path. `TAILSCALE_SERVE_PROXY_IPS`, if needed, must contain only the exact trusted proxy peer addresses; do not rely on or trust caller-supplied forwarding headers.
- [ ] Before enabling/invoking the route, verify exactly one production `nexus-mobile` container/replica serves it and that it runs exactly one `python -m app` / Uvicorn worker process. After the reviewed override is in place and the existing Compose project name is confirmed, inspect `docker compose --project-directory /opt/nexus-mobile --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" -f /opt/nexus-mobile/compose.option-a.yaml -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml ps -q nexus-mobile` and `docker top <that-container-id> -eo comm,args`; require one container ID and one app process, with no `--workers` setting. Also confirm no external deployment controller or proxy upstream fans requests out to another app replica. Do not copy secret values into commands or output.

## Expected endpoint behavior

- Route: `POST /api/mission04/market-data/diagnostic`
- Requires both the existing private-network authorization and a valid `Authorization: Bearer …` operator token.
- The route is explicit and is not invoked at startup. It accepts no query parameters or request body; other methods are rejected.
- Only one diagnostic is allowed at a time, and accepted invocations are limited to one per 60 seconds in the application process. These controls are process-local: deployment must explicitly verify exactly one application worker and one replica serve the route. Do not scale horizontally or add workers without shared rate/concurrency coordination.
- Kite requests use the existing configured request timeout; the endpoint refuses diagnostic execution when `REQUEST_TIMEOUT_SECONDS` is outside 1–15 seconds. It profile-verifies the existing Kite session and reuses the timestamped instrument-master snapshot loaded by the shared application provider; it fails closed if that snapshot is unavailable or stale rather than downloading a second full master. When the NSE calendar is open, it then requests bounded historical spot candles and a futures quote.
- The entire diagnostic wait has a fixed 45-second deadline. On timeout, the endpoint responds `504 Gateway Timeout`; the in-flight lock remains held until the current synchronous operation exits, and the adapter checks the deadline before/after each market-data call so no subsequent Kite request starts after expiry. Each operation is additionally bounded by `REQUEST_TIMEOUT_SECONDS`.
- Responses include elapsed milliseconds for authentication, instrument-master validation, registry resolution, calendar evaluation, spot candle/strategy evaluation, and futures quote stages. The application logs the same stage durations and reports whether the master came from the shared cache; no secret values are included.
- A missing/too-short configured operator secret disables the endpoint with a service-unavailable response. Missing or incorrect caller credentials are rejected.
- The request has no caller-controlled instrument, URL, date range, or market-data parameters. The diagnostic uses the fixed NIFTY 50 spot and the selected monthly NIFTY future through the restricted data adapter.
- Responses use `Cache-Control: no-store`; credentials are not part of the report.

## Post-deployment checks

1. Check the existing `/mobile` health endpoint through the approved private path. Confirm HTTP success without requesting or displaying environment variables, secret contents, or authentication tokens.
2. Verify service status and Compose configuration using the normal operations tooling. Inspect secret names and mount presence only, never values.
3. Confirm no Mission 04 worker service/process was started and no Mission 04 database or trade state was written.
4. Confirm unauthenticated access is rejected and the route is not reachable through a public network path. Do not put an operator token in a URL or command-line argument.
5. Only after separate explicit authorization, invoke the diagnostic once through an approved internal HTTPS client that obtains the operator token directly from the approved secret store, attaches it as the Authorization header without displaying or logging it, and sends an empty POST with no query string. Do not automate or repeat the request.
6. Review only the redacted response. Treat unresolved instrument metadata, timestamp semantics, quote freshness, or policy validation as blockers; do not infer missing values.

## Disable and rollback

- To disable authorization safely, use the approved secret process to replace the operator secret with an unavailable or shorter-than-32-byte value, then recreate the application so its startup-loaded settings take effect. Verify the route returns service unavailable. Do not remove or alter the Kite authentication secret or persistent auth volume.
- To roll back the code, redeploy the previously approved application artifact and its matching Compose configuration. Verify the diagnostic route is absent, existing application health is restored, and persistent volumes are unchanged. Do not delete secrets, volumes, images, archives, or backups as part of rollback.

## Acceptance criteria

- Exactly one application process and one replica serve the route; no horizontal scaling is enabled.
- The diagnostic request returns or times out at the fixed 45-second deadline; timed-out work cannot start later Kite calls, and concurrent calls remain blocked until the in-flight operation exits.
- The application health check succeeds.
- The diagnostic route remains unavailable without its dedicated operator secret and rejects unauthorized or public requests.
- The response is no-store and contains no credentials.
- Any diagnostic invocation was separately authorized, explicit, read-only, and not repeated automatically.
- No worker, paper execution, broker order operation, or Mission 04 persistence write occurred.
