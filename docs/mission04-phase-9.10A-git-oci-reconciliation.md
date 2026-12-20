# Mission 04 — Phase 9.10A: GitHub, Local and OCI Reconciliation

**Historical audit:** calendar-age requirements below are superseded by the
[current runtime matrix](mission04-runtime-configuration-matrix.md).

**Audit date:** 2026-12-17
**Scope:** Read-only comparison of local Git/worktree, public GitHub history, Mission 04 artifacts, and the most recent read-only OCI evidence. No deployment, build, container restart, production configuration change, authentication request, Telegram delivery, database change, trade-worker startup, commit, or push was performed.

## Executive summary

Local `main` and GitHub `main` point to the same commit, `70bda936accc9803cdbe9db8fe9ba100bffd9789`; neither is ahead of the other. The GitHub default branch does **not** contain Mission 04. The local worktree has substantial uncommitted Mission 04 implementation, tests, calendar data, deployment overlays, and operational documentation. Those changes are not a reviewed release source.

The public GitHub history scan found no credentials or credential-bearing files, and the requested OCI public host address was not found there. It did find a Tailscale/CGNAT endpoint in the public default branch. Separately, two local-only image archives contain non-empty Kite credential/session fields; credentials were not printed. A Kite API secret and Telegram bot token were also disclosed in prior conversation text. Treat these credentials as compromised and rotate before use.

The running OCI image is `nexus-mobile:candidate-20261205` and has no reliable embedded source revision. It contains no Mission 04 source. The active Compose configuration differs from the current host render, and no Mission 04 database or calendar is installed. The initial unprivileged secret-file check was later corrected: all six expected host-side secret source files exist, but Telegram and the diagnostic token are not mounted into the running container. Therefore the production source is **UNKNOWN**, and deployment is **not approved**.

**Recommendation:** Source **D** — create a reviewed reconciliation branch from current GitHub `main`, selectively port the necessary local Mission 04 changes, exclude credential-bearing archives and local secrets, and validate the clean source before any image build or deployment. This report does not create that branch.

## 1. Local Git state — VERIFIED

- Local branch: `main`.
- `HEAD`: `70bda936accc9803cdbe9db8fe9ba100bffd9789` — 2026-12-05, `feat: add intraday short strategy`.
- `origin/main`: the same commit; ahead/behind: `0 / 0`; common ancestor is `HEAD`.
- No staged changes were present.
- Before creating this report, the worktree contained 11 tracked modifications and 56 untracked files. This report is an additional untracked document; no prior worktree changes were changed or discarded.
- Tracked modifications: `.dockerignore`, `.env.example`, `app/config.py`, `app/main.py`, `app/routes/jarvis_ui.py`, `app/routes/mobile.py`, `app/security.py`, `deploy/compose.production.yaml`, `tests/test_docker_packaging.py`, `tests/test_jarvis_ui.py`, and `tests/test_standalone_mobile.py`.
- Untracked content includes `app/mission04/`, Mission 04 API/UI and operator-auth modules, `tests/mission04/`, two Mission 04 Compose overrides, Phase 9.x documentation, and three local image archives.
- Ignored local paths include `.env`, `secrets/`, `data/auth/`, and `data/mission04/`. Their secret/session contents were not read.
- There are 129 internal `refs/agents/...` references and 253 commits reachable from local refs but not `origin/main`. These are internal checkpoint refs, not a reviewed release branch. The current local-only changes must not be treated as an approved commit or pushed wholesale.

## 2. GitHub branch and commit state — VERIFIED

- Public default branch: `main`; 20 commits are reachable from `origin/main`.
- The local and remote branch have no commit-level divergence.
- Recent public history:
  - `70bda936accc9803cdbe9db8fe9ba100bffd9789` — 2026-12-05 — `feat: add intraday short strategy`.
  - `3975353ae960452f8af7fcc8d9fa748fd441fbab` — 2026-12-03 — `fix: align daily scanner with intraday confirmation strategy`.
  - `38ebb4d461279d200f147573b3b1be821470c24b` — 2026-12-01 — `fix: show live daily scanner progress`.
- Tags `v1.0.0` and `nexus-mobile-v1.0.0` both resolve to `6f50029791242c0bc03fb2c4489164120f8b449a` (2026-10-04). No GitHub releases were found.
- No remote branch contains the local Mission 04 work.

## 3. Mission 04 completeness and file comparison — DIFFERENT

- GitHub `main` contains none of `app/mission04/`, `tests/mission04/`, `app/routes/mission04_ui.py`, or Mission 04 calendar files.
- The local worktree contains 21 files under `app/mission04/` and 18 files under `tests/mission04/`. The dashboard UI and status/diagnostic route work are local-only.
- The 2026 calendar and provisional 2027 calendar are ignored local data under `data/mission04/`; they are not in GitHub and are not packaged by the current Docker context rules.
- Local-only deployment files include `deploy/compose.option-a.mission04.override.yaml` and `deploy/compose.mission04-diagnostic.override.yaml`. Neither is installed on OCI or present on GitHub `main`.
- `app/mission04/database.py` defines SQLite backup and restore helpers. `tests/mission04/test_database.py` verifies synthetic backup/restore, integrity, and no-overwrite behavior. This is evidence for local implementation only; it is not a production backup/restore drill.
- Phase 9.8/9.9 reports record prior tests and an isolated local image smoke test, but those results were not rerun in this reconciliation phase. The Phase 9.8 report recorded 686 passing tests; the earlier Phase 9.8 audit recorded 680. These are historical results, not current verification of a clean release source.

## 4. Public repository security audit — SECURITY ISSUE

The scan covered all 20 commits reachable from public `main`, 162 unique blobs, and the public tags. No API credentials, Kite access tokens, Telegram tokens, committed `.env` files, session JSON, private-key files, database backups, or image archives were found in GitHub-reachable history. The requested OCI public host address was not found in that history.

However, a Tailscale/CGNAT endpoint is present in the current public tree:

- `README.md`: lines 312 and 314.
- `deploy/compose.production.yaml`: line 24.
- The endpoint first appears in public history in commit `9b0b840d0a7bf8cd4b6bb2c32a815fb90bbf8110` (2026-11-22).

This is internal network information, not an authentication credential. Remove the hardcoded endpoint from the public tree or replace it with a documented, non-sensitive configuration mechanism. The existing public history remains accessible; do not rewrite it without separate authorization.

Local-only exposure findings:

- `nexus-mobile-option-a-private-auth.tar` and `nexus-mobile-scanner-auth-diagnostic.tar` contain non-empty Kite API key, API secret, and access-token fields in embedded `kite_scanner/.env` (lines 1–2) and `kite_session.json` (line 1). The archives appear in internal local checkpoint refs, including commit `2f36d3497e6a00b4103eab8eb3a5309e3d0394d6`; they were not found in GitHub history. The separate `nexus-mobile-candidate-20261205.tar` did not contain those files. Do not publish or use the affected credentials; rotate them.
- A Kite API secret and a Telegram bot token were disclosed in prior conversation text. Their values are intentionally omitted. Rotate both before use.
- Local-only OCI evidence documents contain an internal host literal: `docs/mission04-phase-9.2d-read-only-oci-evidence-runbook.md:38` and `docs/mission04-phase-9.8-production-readiness-audit.md:43`. Redact these before publishing.
- Ignored `.env`, `secrets/`, and authentication/session paths were not read, so this audit makes no claim about their contents.

### Security findings summary

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🟠 HIGH | `nexus-mobile-option-a-private-auth.tar`; `nexus-mobile-scanner-auth-diagnostic.tar` | embedded `.env`: 1–2; `kite_session.json`: 1 | Local-only archive history contains non-empty Kite API key, API secret, and access-token fields. Rotate before use; values were not printed. | 10/10 |
| 2 | 🟠 HIGH | Prior conversation history | N/A | A Kite API secret and Telegram bot token were disclosed in chat text. Treat both as compromised and rotate; values were not repeated. | 10/10 |
| 3 | 🟡 MEDIUM | `README.md`; `deploy/compose.production.yaml` | 312, 314; 24 | Internal Tailscale/CGNAT endpoint is present in the public default branch. It is not a credential, but exposes internal network information. | 10/10 |
| 4 | ⚪ LOW | `docs/mission04-phase-9.2d-read-only-oci-evidence-runbook.md`; `docs/mission04-phase-9.8-production-readiness-audit.md` | 38; 43 | Local-only audit documents contain an internal host literal. They are not in the current GitHub tree; redact before publication. | 10/10 |

## 5. OCI production comparison — DIFFERENT / UNKNOWN

The following is based on the freshest read-only host inspection available for this phase; no endpoint, Kite API, Telegram delivery, diagnostic route, database, or worker was invoked.

- Compose project/service: `nexus-mobile` / `nexus-mobile`.
- Active file: `/opt/nexus-mobile/compose.option-a.yaml`; its observed SHA-256 begins `6a3f0a81`.
- Running image: `nexus-mobile:candidate-20261205`, image ID/digest `sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`; the container was healthy.
- Restart policy: `unless-stopped`; application user: `10001:10001`; one Uvicorn process was observed.
- The container Compose config-hash label is `31878e5d39d3f49853ec870ed1b980cd82dc2004ad87a98fed790ebdef945cbd`. The current host render reports `f0f8d4632ff377a14253fc547925af14d24398f57db05705448ca95ae99812c`. The cause of the mismatch is unknown and must be reconciled before using Compose to alter the service.
- The image has no reliable source revision/build label. Comparison of the matching local candidate archive found 24 of 44 application files differ from GitHub `main`; the image has no Mission 04 package or calendar. The deployed source commit is **UNKNOWN**.
- The active service retains existing persistent volumes for Stage 1 archives, Kite auth, and analysis runs. The initial audit found no Mission 04 database path or calendar installation; Phase 9.10E below records the later host-side calendar installation, while the database remains unprovisioned.
- The initial host check ran as `ubuntu` and reported the six secret files absent. A later elevated metadata-only check established that all six files exist. The earlier check could not traverse the root-owned `0700` secrets directory; its `test -e` result was a permission false negative.
- The running container mounts Kite key, Kite secret, and OpenAI key read-only. Telegram bot token, Telegram chat ID, and Mission 04 diagnostic operator token files exist on the host but are not mounted by the active Compose file.
- Current container status reports Kite credentials configured, but `session_valid=false` and `token_present=false`; no Kite API call was made.
- The prior rollback image was recorded as `nexus-mobile:rollback-pre-candidate-20261205` with image ID `sha256:4f8e4fa5fee029c3dcd8a0852c83547aa467110256a2e349522a3042252c4d27`; this is not proof of a tested rollback.

## 6. Compose configuration comparison — DIFFERENT

- The active OCI Compose file is the Option A base above. Local Mission 04 overrides are untracked and are not present on OCI.
- Local `deploy/compose.production.yaml` is modified and must not be assumed to match the active OCI file. Its configuration and interpolation inputs differ from the configuration that created the running container.
- The proposed local override adds Mission 04 configuration, secret references, and a calendar mount; none is active in production. No Compose deployment command was run.
- Current host secret source files are present with restrictive metadata. Their contents/rotation are not established by metadata checks. Telegram and diagnostic-token mounts must be included in the reviewed Compose merge before recreation. No secret values belong in this report or in Git.
- The Mission 04 database needs a persistent writable path for UID/GID `10001:10001`; the active Compose setup does not provide it. Calendar data should be separately mounted read-only and must remain operator-supplied.

## 7. Image/build preparation — UNKNOWN

- `Dockerfile` is unchanged from GitHub `main`. It uses `python:3.12-slim`, installs `requirements.lock`, copies the app, and copies `kite_scanner/` from a named external build context.
- `compose.yaml` defaults that named context to the sibling `../kite-scanner` checkout. The scanner source is not pinned to a Git commit by this repository, and the Python base image is not pinned by digest. A clean, reproducible Linux/AMD64 release build is therefore not established.
- `.dockerignore` is locally modified to exclude `.git/` and `*.tar`; the GitHub version lacks those exclusions. The local archives are untracked and must be excluded from any build context and staging operation.
- The project-level `.dockerignore` excludes `data/**`; calendar data therefore requires an explicit approved mount and must not be assumed to be in the image.
- A prior local image build and isolated smoke test passed, but it used a dirty worktree and does not prove a reproducible release build. No image was built in this phase.

## 8. Persistence and recovery — DIFFERENT

- Mission 04 local code defaults to `/var/lib/nexus-mobile/mission04/mission04.sqlite3`; its database class creates the parent directory, uses SQLite WAL and `synchronous=FULL`, and exposes backup/restore helpers.
- Synthetic backup/restore and integrity tests exist and were reported passing in Phase 9.9. They do not prove a production backup, restore, ownership, or rollback.
- The production Mission 04 database does not exist, so a Mission 04 production backup/restore drill is not currently possible. No production database was modified.
- Before deployment, separately back up the existing production data, verify the backup integrity, perform a restore drill to an isolated destination, and document rollback inputs. Do not assume the Mission 04 SQLite tests cover existing production volumes.

## 9. Recommended deployment source and next steps

**Selected source: D — a reviewed reconciliation branch containing local Mission 04 changes.** Build it from `origin/main` at `70bda936accc9803cdbe9db8fe9ba100bffd9789`, then port only reviewed, necessary source/tests/docs/configuration. Do not use the internal checkpoint refs as a release source and do not stage the worktree wholesale.

Before that branch can be considered a deployment source:

1. Rotate the exposed Kite API secret, Kite access token, and Telegram bot token. Do not attempt Kite authentication until rotation and the approved session-refresh procedure are complete.
2. Exclude the two credential-bearing archives, all local secret/session files, and any host-identifying audit documentation. Review the current public Tailscale endpoint and remove it from the public tree.
3. Reconcile local Mission 04 Compose settings with the actual OCI base, project, service, interpolation inputs, and config-hash drift. Provision and verify host secret files without exposing values.
4. Pin the external `kite_scanner` source to a reviewed commit and use an immutable Python base image digest. Build only from a clean Linux/AMD64 source tree after review.
5. Include the required Mission 04 source, dashboard, API, tests, and approved calendar handling; keep calendar files and secrets out of the image and Git.
6. Rerun the required Mission 04 and Nexus regression suites on the clean branch. Record the exact commit, dependency/source inputs, test results, image digest, and rollback image.
7. Verify persistent Mission 04 database ownership, backup/restore on an isolated copy, and a production rollback plan. Do not start the trading worker as part of dashboard or reminder validation.
8. Re-audit OCI secret availability, Compose drift, health, and recovery immediately before any separately authorized deployment.

No exact deployment command is certified by this report: the release commit, image digest, final Compose merge, secret sources, and verified production backup/restore destination do not yet exist as approved, reconciled inputs.

## 10. Area status

| Area | Status | Evidence / reason |
|---|---|---|
| Local Git and GitHub `main` | VERIFIED | Same commit; zero commits ahead or behind. |
| Local Mission 04 versus GitHub | DIFFERENT | Mission 04 source/tests/UI/calendars/overlays exist locally but not on public `main`. |
| Public GitHub credential scan | SECURITY ISSUE | No credentials found; public tree contains internal Tailscale/CGNAT endpoint. |
| Local archive/chat exposures | SECURITY ISSUE | Non-empty Kite credential/session fields in local archives; Kite secret and Telegram token disclosed in prior chat. |
| OCI deployed source identity | UNKNOWN | No source revision label; application tree differs from GitHub and lacks Mission 04. |
| OCI Compose/secret readiness | DIFFERENT | Active/rendered Compose hashes differ; host secret sources exist, but Telegram/operator mounts and the Mission 04 overlay are absent from the running container. |
| Clean reproducible Linux/AMD64 image | UNKNOWN | Existing Dockerfile has floating base tag and unpinned external scanner context; prior build used dirty source. |
| Mission 04 database recovery | DIFFERENT | Local backup/restore implementation and synthetic tests exist; no production database or restore drill exists. |
| Deployment source approval | MISSING | No reviewed reconciliation commit or release image exists. |

## Final decision

**CAN WE SAFELY RECONCILE AND PREPARE A DEPLOYMENT SOURCE?**
**Yes, conditionally, using source D after the listed remediation and review.** Current GitHub `main` does not contain Mission 04, the local worktree is not a clean release source, and OCI's source commit is unknown. **No source is currently approved for deployment.**

## Phase 9.10B follow-up — 2026-12-17

This follow-up supersedes the earlier missing-secret and deployment-readiness observations above where noted:

- Elevated `stat` confirmed the Kite key/secret, OpenAI key, Telegram bot token/chat ID, and Mission 04 operator-token source files exist under `/opt/nexus-mobile/secrets/`. The directory itself is root-owned mode `0700`, explaining why the prior `ubuntu`-level existence checks failed. Values were not read.
- `docker inspect` confirms only the Kite key, Kite secret, and OpenAI key are mounted in the live container. The three Telegram/operator files are not mounted until the Mission 04 override is applied.
- The live `/auth/zerodha/status` route returned `configured=true`, `authenticated=false`, `session_valid=false`, `action_required=LOGIN`, `token_present=false`, and `session_source=persisted`. Only these non-secret status fields were emitted; the route did not call Kite.
- The persisted session file exists and is readable by app UID `10001`; its contents were not inspected.
- The exact active OCI Compose file was copied read-only and its SHA-256 verified against the host. A local `docker compose config` render of that base plus `deploy/compose.option-a.mission04.override.yaml` passed with validation-only values. It retained the existing Tailscale bind, external network and persistent volumes; added the three Telegram/operator secret references, Mission 04 environment, image selector, and read-only calendar bind. This was render validation only, not a production deployment.
- The host calendar directory is currently absent, so the calendar bind source must be installed before container recreation. Production policy values remain subject to operator approval.
- On `feature/mission04-production`, the 2026 and provisional 2027 calendar files are staged, the Dockerfile copies only those calendar files, and the Python AMD64 base image is pinned by digest. The external scanner package has no Git commit in its local context; its package tree was fingerprinted for the clean build. The full test suite passed **688 tests**, Python compilation passed, and the focused Docker packaging tests passed **6 tests**. No branch commit, push, image build, or OCI change had been made when this addendum was written.

## Phase 9.10C follow-up — 2026-12-17

- Created `feature/mission04-production` from the unchanged public `main` SHA `70bda936accc9803cdbe9db8fe9ba100bffd9789`. The reviewed 58-file Mission 04 change set was committed and pushed as `0e69df00c08429169dae97a4cd1620fdc5d9536c`. Local audit documents and three local image archives remain untracked and were not committed.
- Final full regression suite: **690 passed**. Python compilation passed. The focused reminder suite passed **27 tests** after the final audit-payload typing adjustment. The CRLF-aware staged diff check passed. The credential scan found only one reviewed synthetic fixture in a Mission 04 test; no credentials or runtime files were included in the commit.
- The code review noted that the provisional 2027 calendar could produce a definitive “market open” reminder. The reminder now explicitly states that a provisional classification does not confirm trading eligibility, and the audit record carries the provisional flag. A focused regression test covers this.
- **Fail-closed calendar-age decision:** the 2026 artifact is verified at `2026-12-17T10:18:12+05:30`; dashboard and reminder eligibility use a seven-day maximum age. Without a newly verified official artifact, it becomes stale at approximately `2026-12-24T10:18:12+05:30`, after which eligibility/reminders fail closed. Keep this policy; do not extend the age limit without operator approval. Reverify and update the official calendar before then for uninterrupted operation.
- Read-only OCI status remains `configured=true`, `authenticated=false`, `session_valid=false`, and `token_present=false`; no login or Kite API request was made. Host source-file metadata does not independently prove rotation. The operator reported rotations were completed, but the live Kite session still requires the separately approved login/refresh procedure before worker readiness.
- The current container does not mount Telegram or operator-token files. The reviewed overlay references the existing host files, but the calendar bind source `/opt/nexus-mobile/data/mission04` is absent and must be provisioned before container recreation.
- The proposed SQLite path is `/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3`. It and its `mission04` directory are absent; the existing persistent analysis volume is writable by app UID `10001`. No database was created or modified.
- Production deployment and worker startup remain blocked: the live session is not authenticated, the calendar bind source is absent, operational policy values remain unapproved, and no production backup/restore drill has been completed. No container, production configuration, database, Telegram delivery, or worker was changed or started.
- Built `nexus-mobile:mission04-0e69df0` from the exact pushed commit using a clean `git archive` context and an allowlisted external scanner package context (11 files; tree SHA-256 `166aaf8f857b77b17bebcc09b6a83d1dda8efdf1d4054290c401fdfda99ee79a`). The build is Linux/AMD64; image ID/index digest is `sha256:c0c78432620afcaeaeb6078dda80fa7fe9a43f2f03fbbe3a6f3f00b5af70f1b6`, with platform manifest `sha256:a437d0fc98d99ce7ed0b779368457db10c4bd70cb3b7b19c95e6ad054ddeef46` and image config `sha256:f1216c496bd9fb4cd4f79fd8a41a923482cff4d3c6d9f7359ffe636f30909d4f`. Build label timestamp: `2026-12-17T10:05:29Z`. The image was not pushed to a registry or deployed to OCI.
- Image smoke checks confirmed Mission 04 routes/files, the 2026 calendar and provisional 2027 calendar, and absence of `.env`, secrets, Kite session, and SQLite database files. A temporary network-isolated container reached healthy status and returned HTTP 200 from `/mobile`; the reminder scheduler emitted once across repeated polls, with no Telegram credentials and no network. The trading worker was not started.
- The temporary scanner/source contexts and read-only Compose copy were removed. Docker Desktop was stopped after local verification; the built image remains locally tagged for later review.

## Phase 9.10D follow-up — automatic calendar installation preparation

- Updated the 2026 artifact metadata with actual verification time `2026-12-17T15:56:01+05:30` and classification `HISTORICAL_NSE_OFFICIAL_OPERATOR_INSTRUCTED_REMAINDER`. Historical official-source dates were preserved. The remaining weekday rule and Christmas closure follow the operator instruction; the artifact explicitly states that this tail is not independently verified NSE data. Historical open/closed date-list SHA-256 fingerprints were unchanged.
- The requested date decisions evaluate as 2026-12-24 OPEN, 2026-12-25 CLOSED, 2026-12-28 OPEN; 2027-01-26 CLOSED and 2027-01-27 OPEN. The 2027 file remains `PROVISIONAL_OPERATOR_PROVIDED` with exactly the original ten holidays; worker rejection of provisional calendars remains in force.
- The dashboard/API now labels the mixed 2026 source classification instead of calling the whole calendar a verified NSE calendar. The 2027 designation remains provisional.
- The reviewed Compose overlay now reads host `/opt/nexus-mobile/calendars` and mounts it read-only at `/opt/nexus-mobile/data/mission04`, the directory used by dashboard/reminder code. Diagnostic configuration points to the 2026 file within that mount. Rendering this overlay with the exact active OCI base (SHA-256 `6a3f0a81b153aca8de9751dcc9995f2b2d23653960253eab1d408dcc4b4e2ba0`) passed and retained existing persistent volumes.
- Local calendar SHA-256: 2026 `5c0354b79f7dd02065e7c11a8def807ed8994cd472b61d193237d8f9a8d146d7`; 2027 `722a9dd5db70bb53f1e5c7619e7f7a6e91069320e9798b36dbb3a9d8cc5f9b88`. The 2026 seven-day freshness limit means it will fail closed after approximately `2026-12-24T15:56:01+05:30` without a fresh verification.
- At the 9.10D read-only check, `/opt/nexus-mobile/calendars` was absent and the running container had no calendar bind. Phase 9.10E below records the subsequent installation from the exact reviewed commit. Container-side hash/readability and dashboard checks still require the controlled application deployment.
- The original rollback plan was to restore the prior Compose/image and any preserved calendar snapshot. Phase 9.10E confirms the destination was absent immediately before installation, so there was no prior calendar directory to back up. Preserve the newly installed directory; if rolling back before the new Compose mount is activated, it remains inert.
- A Kite API secret was exposed again in the user-provided IDE selection. Its value is not recorded here, was not read from the workspace, and was not used. Treat it as compromised and rotate before any Kite authentication or credential use.
- These calendar/source/configuration changes passed **693 full-suite tests**, Python compilation, and focused calendar/dashboard/Compose tests. Commit `3e455202afc188e4f0100485f5f091e2ee24c454` was pushed to `feature/mission04-production`; no change was pushed to `main`.
- Built `nexus-mobile:mission04-3e45520` from that exact pushed commit for Linux/AMD64. Image/index digest: `sha256:c474337cfc785c58068586a2862e6998cb6ed5b6317e8a40805cac83c0a85dfd`; platform manifest: `sha256:5322b87b5e2b8d8c70c6767b66ee89446d4b934f8b4d72d1de3c15ac48b33510`; config digest: `sha256:be75de48ae658df550055d32d62d70f8a0b649d8e2d0f6bfac46741ee995aa0a`; build label timestamp `2026-12-17T16:02:05+05:30`.
- Image calendar SHA-256 values match the local files: 2026 `5c0354b79f7dd02065e7c11a8def807ed8994cd472b61d193237d8f9a8d146d7`; 2027 `722a9dd5db70bb53f1e5c7619e7f7a6e91069320e9798b36dbb3a9d8cc5f9b88`. Runtime image smoke tests reported healthy, `/mobile` 200, status API 200, 2026 mixed-source classification, 2027 provisional status, and worker stopped. With network disabled and no Telegram credentials, the reminder scheduler emitted once across repeated polls without a real Telegram message.
- At the time this 9.10D addendum was written, no OCI calendar files, Compose settings, container, or database had been changed; no production app was started. The subsequent 9.10E update records the host calendar installation. Deployment remains blocked pending rotation of the newly exposed Kite API secret, a valid Kite session, approved runtime policy values, a production backup/restore drill, and explicit approval for any real Telegram delivery.

## Phase 9.10E follow-up — OCI calendar assets installed — 2026-12-17

- Installed both calendar JSON files on OCI from commit `3e455202afc188e4f0100485f5f091e2ee24c454` into `/opt/nexus-mobile/calendars/`. The directory was absent immediately before installation, so there were no pre-existing calendar files to replace or back up. Temporary transfer files were removed after verification.
- OCI JSON parsing and the specified date decisions passed: 2026-12-24 OPEN, 2026-12-25 CLOSED, 2026-12-28 OPEN, 2027-01-26 CLOSED, and 2027-01-27 OPEN. The 2027 file remains `PROVISIONAL_OPERATOR_PROVIDED` with exactly ten holidays. The original 2026 `verified_at` timestamp and seven-day freshness rule were not changed.
- Local and OCI SHA-256 values match exactly: 2026 `5c0354b79f7dd02065e7c11a8def807ed8994cd472b61d193237d8f9a8d146d7`; 2027 `722a9dd5db70bb53f1e5c7619e7f7a6e91069320e9798b36dbb3a9d8cc5f9b88`. OCI metadata is root:root, directory mode `0755`, and file modes `0644`.
- This is a host-side preinstallation only. The running `nexus-mobile:candidate-20261205` container remains healthy with its original image ID `sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`, restart count zero, and no calendar bind. The files are therefore not yet available at the Mission 04 container path; verify in-container readability, dashboard status, and the read-only mount after the reviewed Compose/image is deployed.
- Active Compose hash remains `6a3f0a81b153aca8de9751dcc9995f2b2d23653960253eab1d408dcc4b4e2ba0`. No Compose configuration, container, database, reminder scheduler, Telegram delivery, or trading worker was changed or started. The new calendar directory is inert until the Mission 04 bind mount is applied.
- Deployment remains blocked pending rotation of the Kite API secret exposed again in the user-provided IDE selection, valid Kite authentication, approved runtime policy values, a production backup/restore drill, and any required explicit approval for real Telegram delivery. The provisional 2027 calendar cannot authorize the trading worker.

## Phase 9.10F follow-up — Telegram and diagnostic secret provisioning — 2026-12-17

- The approved local Telegram token, chat ID, and Mission 04 diagnostic-token source files existed, were nonempty, and had been modified within 24 hours. The operator had reported credential rotations were complete. Secret contents were not displayed or compared with historical values.
- Provisioned those three files from the approved local sources over SSH using a temporary mode-`0700` staging directory under the OCI operator home. The staging directory was removed after installation. No credential was placed in Git, Compose values, command arguments, or logs.
- OCI secret metadata is `10001:10001`, mode `0440`; sizes are 46 bytes (Telegram token), 9 bytes (chat ID), and 66 bytes (diagnostic token). The parent `/opt/nexus-mobile/secrets` remains root-owned mode `0700`. Existing Kite and OpenAI secret files and mounts were not changed.
- The reviewed Compose overlay already defines file-backed secrets at the three requested host paths and attaches them to the application service. Compose exposes these as read-only `/run/secrets/telegram_bot_token`, `/run/secrets/telegram_chat_id`, and `/run/secrets/mission04_diagnostic_operator_token`, matching `app/config.py`'s default secret loader. The focused Docker packaging suite passed **6 tests**.
- A local, network-free configuration check using temporary restricted copies at the Compose mount names reported Telegram, chat ID, and diagnostic-token settings configured. It sent no message and invoked no diagnostic endpoint. This verifies the loader contract, not live production configuration.
- The running OCI container remains `nexus-mobile:candidate-20261205`, healthy with restart count zero. Its mounts still include only the existing Kite and OpenAI Docker secrets; all three newly provisioned files are **not mounted** in that container. The active Compose hash is unchanged. Therefore production-side application detection and mount availability remain unverified until the reviewed Compose/image deployment.
- Rollback must not restore any previously exposed Telegram credential. Keep the newly provisioned host files with restrictive permissions; if a deployment rollback is needed, revert the Compose/image to the prior version and remove the new mounts from the service without reverting the host files to old credentials. No application restart, Telegram delivery, or diagnostic endpoint invocation occurred.
