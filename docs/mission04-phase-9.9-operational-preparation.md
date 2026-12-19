# Mission 04 — Phase 9.9 Operational Preparation

**Snapshot:** 2026-12-17
**Repository:** `nexustradingsys-lab/nexusmob`
**Decision:** **NOT APPROVED FOR DEPLOYMENT**

This follow-up records safe authentication, local image verification, secret
provisioning, Compose validation, and the database recovery limitation. No
production container or configuration was changed or restarted. The Mission 04
trading worker was not started; no Kite API call, Telegram message, diagnostic
request, or order action was made. Secret values are intentionally omitted.

## 1. Executive summary

| Workstream | Status | Evidence and remaining condition |
|---|---|---|
| Kite authentication | **READY WITH CONDITIONS** | The application supports a private-client, interactive login and persists the resulting session. The production session has no access token; the login flow was not run. There is no silent session refresh. |
| Local image | **READY WITH CONDITIONS** | Image built and passed an isolated import/route smoke test on `linux/amd64`, matching the OCI host. It was built from a dirty worktree and is not an approved release image. |
| Telegram / Mission 04 secrets | **READY WITH CONDITIONS** | Telegram and diagnostic-token host files were provisioned and checked for metadata and parity without displaying values. Kite and OpenAI host secret sources remain absent. The files are not activated in the running container. |
| Compose | **NOT READY** | Actual base plus reviewed overlay passes Compose validation with placeholder values. The running-versus-rendered configuration hash mismatch remains unexplained; no production Compose file was changed. |
| Production recovery | **NOT VERIFIED** | The Mission 04 database does not exist on production, so a production backup/restore drill cannot be performed. Local synthetic-database tests pass. |

## 2. Kite authentication and session handling

### Observed application behavior

- `/auth/zerodha/login` is protected by the private-client dependency. It issues
  a state tied to a short-lived, HTTP-only login-session cookie. The state TTL is
  300 seconds.
- `/api/callback` validates and consumes that one-time state before exchanging
  the Kite request token. The exchange verifies the profile and atomically
  writes the session file with restrictive directory/file permissions on
  Linux (`0700` directory, `0600` file).
- After authentication, the callback also refreshes the instrument master.
  Consequently, completing this login flow makes Kite API requests; do not
  trigger it as a passive readiness check.
- The application has no silent refresh-token flow. If the stored access token
  is missing, invalid, or expired, an operator must complete a fresh
  interactive login. The session path is controlled by
  `MOBILE_AUTH_SESSION_PATH` and should remain on the existing persistent,
  access-restricted auth volume.

### Safe operator process for a separately approved login

1. Rotate the Kite API secret that was exposed as selected editor text. Do not
   reuse the prior value. Provision the replacement only through the approved
   secret-delivery mechanism; do not place it in chat, shell history, `.env`,
   logs, or a command argument.
2. Verify the new API key and secret are readable by the application identity
   from their protected files, without printing their contents. Confirm TLS
   and private-client access to the application before login.
3. Have the authorized operator start a fresh login through
   `/auth/zerodha/login`, complete the Kite-hosted login in the approved
   browser, and allow the application callback to finish. Do not copy or
   forward the callback URL or request token.
4. Verify only the non-secret authentication status through the protected
   status flow. Confirm instrument-master initialization separately, since it
   is part of the callback and can fail after session persistence.
5. On later expiry, repeat the interactive flow; do not attempt to reuse a
   request token or treat a stored access token as renewable.

No login, token exchange, profile call, instrument-master request, or session
refresh was performed during this preparation. A callback URL containing
one-time request-token/state material was visible in a browser title during
prior work; its value was not used or copied. Treat it as sensitive and do not
reuse it.

## 3. Local image build and verification

- Local tag: `nexus-mobile:mission04-verify-20261217`
- Local image ID reported by Docker:
  `sha256:fd06ae874aa5084f63dcc1e6863aa7b255a601872a78b951df6899269cec4d5b`
- Platform: `linux/amd64`; production host reports `x86_64`, and its active
  image is `linux/amd64`.
- Image size: `510,830,588` bytes.
- The image built and loaded locally. The primary context was about 2.42 MB;
  the sibling `kite_scanner` context was sanitized to the required source.
- An isolated container smoke check passed with networking disabled and a
  read-only root filesystem. It imported `app.main`, verified `/mobile` and
  `/api/mission04/status`, confirmed `.env` and `secrets/` were absent, and
  confirmed that importing the app did not start its reminder scheduler or
  trading worker.
- The build did not push or deploy the image. No application lifespan was
  entered and no reminder was evaluated. The calendar remains a separate
  deployment input and must be mounted at its approved read-only path.

The image was built from the current dirty worktree, not a clean, reviewed
commit. Its local image ID is evidence of this build only; it is not an
immutable release approval. Before deployment, build and verify from a clean,
reviewed source revision and pin the approved image by digest.

## 4. Host secrets and Compose configuration

The following OCI files were provisioned under
`/opt/nexus-mobile/secrets/`:

- `telegram_bot_token.txt`
- `telegram_chat_id.txt`
- `mission04_diagnostic_operator_token.txt`

Metadata checks confirmed mode `0440` and owner/group UID/GID `10001:10001`.
Format and parity checks were performed without displaying secret values.
These files were not mounted into or loaded by the running container.

The active Compose base still references Kite and OpenAI secret sources that
are absent on the host. The reviewed Mission 04 overlay is
`deploy/compose.option-a.mission04.override.yaml`; validation of the actual
production base merged with this overlay and placeholder non-secret settings
passed `docker compose config --quiet`. This validates rendering only; it does
not reconcile or install the overlay.

The Phase 9.8 re-audit recorded a running-container Compose hash of
`31878e5d39d3f49853ec870ed1b980cd82dc2004ad87a98fed790ebdef945cbd` and a
rendered active-base hash of
`f0f8d4632ff377a14253fc547925af14d24398f57db05705448ca95ae99812c`. The cause
of that drift remains unknown. Do not overwrite or recreate the active service
until the exact active file, interpolation inputs, and intended merged
configuration have been reconciled and approved.

No production Compose file, `.env`, or running container was changed. No
`docker compose up`, `down`, `restart`, `pull`, or `build` command was run
against OCI.

## 5. Backup and restore

The expected Mission 04 production database is absent. There is therefore no
production database to back up or restore, and no production recovery drill
can be claimed. No database or synthetic test data was created on the
production volume.

The repository's SQLite online backup and restore helpers were exercised
locally against synthetic databases:

- `pytest -q tests/mission04/test_database.py`: **14 passed**
- `pytest -q tests/test_docker_packaging.py`: **3 passed**

These tests do not establish production volume permissions, backup retention,
off-host durability, or a production restore. Before enabling Mission 04,
select an approved protected off-host destination, then test backup and
restore against a non-production copy with integrity checks. After a real
production database exists, preserve an immutable backup before any migration
or deployment and prove the documented restore path in an isolated recovery
location.

## 6. Verification and change record

- Local Docker import/route/secret-exclusion smoke check: **passed**.
- Image platform matches the OCI host: **passed** (`linux/amd64`).
- Compose base plus reviewed overlay syntax/render validation: **passed** with
  placeholder non-secret values; not deployed.
- Host Telegram and diagnostic-token file metadata and parity: **passed**;
  secret contents were not displayed.
- Focused database tests: **14 passed**.
- Docker packaging tests: **3 passed**.
- Phase 9.8 re-audit recorded the full repository suite at **686 passed** and
  Python compilation passed; neither was rerun for this operational follow-up.
- CRLF-aware `git diff --check`: **passed**. The ordinary check reports CRLF
  line endings as whitespace in this worktree; no line-ending normalization
  was performed.

The existing worktree was already dirty with Mission 04, UI, and deployment
changes. This follow-up adds this report and retains the `.dockerignore`
exclusions for `.git/` and root tar archives used to reduce the image build
context. No unrelated files were deleted, staged, committed, or pushed.

## 7. Required gates before deployment

1. Rotate the exposed Kite API secret and provision the replacement securely.
2. Restore the missing Kite and OpenAI host secret sources with verified
   ownership and permissions.
3. Explain and resolve the active Compose hash drift; review the exact merged
   configuration and secret mounts without printing values.
4. Build the image from a clean reviewed commit, verify its digest and runtime
   contents, and approve the calendar mount and required Mission 04 settings.
5. Establish an approved off-host backup destination and a successful
   non-production restore drill. A production drill remains impossible until
   the real database exists.
6. Only after separate authorization, have the operator complete interactive
   Kite login and verify non-secret status. Keep the Mission 04 trading worker
   stopped until separately approved.

# Overall decision: NOT APPROVED FOR DEPLOYMENT
