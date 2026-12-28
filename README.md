# Nexus Mobile

FastAPI service for Mobile raw evidence acquisition and the in-process Stage 0 reasoning workflow. Stage 1 and Stage 2 are raw acquisition only; there is no Stage 1/2 reasoning, order execution, or Stage 3 engine.

## Routes

- `GET /mobile`
- `POST /mobile/stage0/raw`
- `POST /mobile/stage1/raw`
- `POST /mobile/stage2/raw`
- `POST /automation/runs`
- `GET /automation/runs`
- `GET /automation/runs/{run_id}`
- `GET /automation/runs/{run_id}/artifacts`
- `GET /automation/health`
- `POST /api/intraday-scanner/run`
- `GET /api/intraday-scanner/status`
- `GET /api/intraday-scanner/latest`
- `GET /api/intraday-scanner/history`
- `GET /api/intraday-scanner/history/{run_id}`

`POST /automation/runs` creates a persistent run record. `POST /automation/runs/{run_id}/stage0/analyze` performs Kite/NSE acquisition, preflight, and Stage 0 reasoning in this Nexus Mobile process. There is no Nexus Orchestrator integration in this checkout. The Stage 0 reasoning call requires the `openai_api_key` secret; without it, reasoning fails safely. `POST /mobile/stage0/raw` is a separate raw acquisition route. Stage 1 and Stage 2 currently expose raw acquisition only. Zerodha authentication routes are registered separately; no order-execution routes exist. The API is intended to be reachable only through a private network such as Tailscale.

The intraday scanner endpoints use the existing Nexus Kite session and cached NSE instrument master. Scanner routes reuse the shared `private_auth_client` dependency used by the existing mobile routes. It permits loopback, private and link-local client addresses, plus explicitly configured addresses in `TAILSCALE_SERVE_PROXY_IPS`. Invalid proxy configuration fails closed with HTTP 503; untrusted public client addresses receive HTTP 403. This is network-source access control, not individual Tailscale-user authentication: scanner routes do not validate `Tailscale-User-Login` or Tailscale app-capability headers. Run records and per-run candle archives are stored beneath `ANALYSIS_RUNS_PATH/kite-scanner/`; archive writes complete before a run is marked completed.

The Nexus daily scanner uses its independent symbol list at `app/daily_scanner/stocks.json`. It passes that list to the canonical daily scan entry point without changing the standalone `kite_scanner/stocks.json` universe or the intraday scanner universe. Daily signal qualification requires the breakout Heikin-Ashi candle body to cross strictly from below to above DWMA(10), and the immediately following completed candle must close strictly above the breakout candle's HA high. Both candles need valid DWMA values; the confirmation candle does not need another crossover. The existing 90-day fetch and 50-candle indicator context are retained. The former daily downtrend streak/bucket is metadata only and no longer gates a confirmed signal. Confirmed pairs are written to the additive `scan_results_confirmed.csv` report with breakout and confirmation details; the legacy reports remain available.

The intraday scanner uses the confirmation candle's HA high for LONG or HA low for SHORT, including the wick, and waits for that candle to complete. Its breakout points and percentage use that same high or low; earlier archived scans retain their original close-based values.

Each scanner service UUID has its own `intraday/runs/<uuid>/` directory and persistent state JSON, so same-date runs remain separate. Completed results include a summary, signal pairs, stock summary, and failure CSV. A scan that returns incomplete universe data is persisted as `FAILED` with its available result rows and must be displayed as partial, not as a successful scan. A process-interrupted run is marked `FAILED` with a distinct interruption reason; an archive may be absent if interruption preceded archive finalization. Signal records contain exact setup and confirmation HA OHLC fields. A future dashboard can filter date and UUID from these records using a read-only mount of the shared analysis volume.

Analysis displays show verified timestamps in IST. New daily confirmation CSV
timestamps include the `+05:30` offset; their midnight value identifies the
daily candle date, not its intraday opening time. Existing reports are not
rewritten, and technical JSON and database timestamps retain their original
formats.

The shared canonical Intraday scanner qualifies LONG candidates with a strict HA body crossover above DWMA(10), followed by an immediately consecutive completed candle closing above the setup HA high. SHORT candidates use the strict reverse: setup HA open above DWMA(10), setup HA close below it, and the next completed candle closing below the setup HA low. Both directions reuse the same normalized 15-minute history, indicator context, Asia/Kolkata completion boundary, and archive/API pipeline. Direction and positive-magnitude breakout metrics are additive; legacy directionless rows are marked LONG only when their original Long pair can be verified from archived candle fields.

## Mission 04 calendar

The paper-only Mission 04 worker uses an operator-maintained annual trading
calendar. Calendar verification does not expire after seven days; the operator
reviews and updates the calendar when needed. Missing, malformed, future-dated,
wrong-year, out-of-range, and unclassified calendar data still fails closed.
Quote freshness checks are unchanged. The operator-confirmed 2027 calendar is
not independently NSE-verified and must be selected before use; see
[worker operations](docs/mission04-worker-operations.md).

Mission 04 warms its 15-minute spot Heikin Ashi and DWMA indicators with up to
16 calendar days of verified, complete historical sessions. Only a consecutive
pair from the current session can qualify an entry; missing history fails
closed. Cross-year history additionally requires a verified previous-year
calendar, as described in the worker guide.

Mission 04 uses strategy version `mission04-intrabar-v1`. After a completed
HA body crosses DWMA(10), a fresh spot tick during the next candle triggers a
LONG strictly above the setup HA high, or a SHORT strictly below its low. An
opposite qualifying signal exits the position. When the first stop signal
occurs by 12:45 IST, the paper position reverses atomically at the same
futures quote; at most two trades are allowed per date. Each new position
uses two actual contract lots: lot 1 exits at +50 spot points, lot 2 at +100.
Once spot reaches +50 points, lot 2 trails the best observed spot price by
30 points; a later tick at or beyond the trailing stop exits it. An opposite
stop closes all remaining lots and can reverse into two lots by the cutoff,
even after the first lot has exited.
Any remaining lots are squared off at 15:00. An unverified intrabar feed gap
requires recovery; missed ticks are not reconstructed.

Mission 05 is an independent paper-only options worker and ledger using the
same spot signals, two-lot spot targets, opposite-signal stop, 30-point trail,
15:00 square-off and single eligible reversal as Mission 04. It buys CE for
LONG and PE for SHORT; option P&L is always based on the change in premium.
The strike is the nearest 50-point spot level (25 rounds up), plus 100 for CE
or minus 100 for PE. The selected expiry is in the next Monday-Sunday week,
using the supplied expiry dates through 30 March 2027; a missing next-week
expiry blocks entry. Lot sizes and option identities come from Kite's NFO
instrument master. Both workers remain market-data-only.
The operator-approved provisional 2027 calendar is accepted for Mission 05
paper trading through 30 March 2027; Mission 04 still requires verification.
Legacy Mission 05 futures history is preserved, but new futures entries are
disabled. Missed ticks are never reconstructed.
Both worker services start in standby after a host restart unless manually
stopped. See [worker operations](docs/mission04-worker-operations.md).

## Local Development

Requires Python 3.12 or 3.13.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
Copy-Item .env.example .env
python -m uvicorn app.main:app --env-file .env --host 127.0.0.1 --port 8000 --no-access-log
```

Open `http://127.0.0.1:8000/mobile` locally. Set the Kite API key and secret in the untracked `secrets/` files (or `.env` for local non-Docker development), then use the local Zerodha login control to authenticate. Stage 1 needs outbound NSE access but no Kite session.

## Configuration and Secrets

### Non-Secret Configuration (`.env`)

Supported variables:

- `MOBILE_AUTH_SESSION_PATH` (default `data/auth/zerodha_session.json` locally; Compose uses `/var/lib/nexus-mobile/auth/zerodha_session.json`)
- `STAGE1_ARCHIVE_PATH` (default `data/stage1/runs` locally; container path `/var/lib/nexus-mobile/stage1/runs`)
- `ANALYSIS_RUNS_PATH` (default `data/analysis/runs` locally; container path `/var/lib/nexus-mobile/analysis/runs`)
- `LOG_LEVEL` (default `INFO`)
- `HOST` (default `0.0.0.0`)
- `PORT` (default `8000`)
- `HOST_PORT` (Compose host-side localhost port, default `8000`)
- `NEXUS_BIND_ADDRESS` (default `127.0.0.1`; do not change to a public interface)
- `REQUEST_TIMEOUT_SECONDS` (default `10`)
- `NSE_RETRIES` (default `2`)
- `TAILSCALE_SERVE_PROXY_IPS` (comma-separated exact source IPs observed and verified for Tailscale Serve; empty disables scanner access)
- `OPENAI_MODEL` (default `gpt-4.1-mini`)
- `OPENAI_TIMEOUT_SECONDS` (default `60`)

### Secret Credentials (`secrets/` or Host Environment)

- `kite_api_key` (injected via Docker Compose secret `secrets/kite_api_key.txt` or `KITE_API_KEY` env var)
- `kite_api_secret` (injected via Docker Compose secret `secrets/kite_api_secret.txt` or `KITE_API_SECRET` env var)

The scanner and raw acquisition routes do not need an OpenAI key. The in-process Stage 0 reasoning endpoint does require the `openai_api_key` secret. The production Compose candidate mounts `/opt/nexus-mobile/secrets/openai_api_key.txt`; provision this only from an approved secret source and never create a placeholder. The currently inspected OCI/local secret locations did not contain this file, so deployment remains blocked until its approved source is confirmed and the Stage 0 path is regression-tested.

Production runtime does NOT depend on a static `KITE_ACCESS_TOKEN` or any Google/Gemini cloud variables. Access tokens are generated via Zerodha login and stored in the persistent volume at `/var/lib/nexus-mobile/auth/zerodha_session.json`.

`.env.example` contains non-secret defaults only. Never commit `.env` or `secrets/`, copy an Original Nexus session, or put credentials in an image. On a hardened VPS, inject the API key and secret through Docker Compose secrets with `chmod 600` file permissions. Mobile stores only its own Kite session in its protected session file; callback request tokens are never persisted, and tokens are never returned by an endpoint or written to logs.

### Daily Zerodha Token Renewal

Kite access tokens are short-lived and are not refreshed automatically by Kite. Open the local/private Mobile UI and start Zerodha login; Kite redirects to `/api/callback`, which validates and atomically replaces the Mobile session. A stored session is verified at startup with Kite's profile endpoint. An invalid stored token is marked unavailable; complete a new login instead. Authentication status exposes only safe state metadata and never returns a token or token hash. Uvicorn access logging is disabled so the callback query string is not logged.

## Docker Build and Compose

The image packages the version-controlled `kite_scanner` directory, including `stocks.json`, from the same commit as the application.

For local development outside Docker, the adapter uses the version-controlled package. Set `KITE_SCANNER_SOURCE_PATH` only when intentionally testing another directory containing a `kite_scanner` package.

Create the protected secret files and `.env` beside `compose.yaml`:

```bash
mkdir -p secrets
echo -n "YOUR_KITE_API_KEY" > secrets/kite_api_key.txt
echo -n "YOUR_KITE_API_SECRET" > secrets/kite_api_secret.txt
chmod 600 secrets/kite_api_key.txt secrets/kite_api_secret.txt
docker compose build
docker compose up -d
```

Stage 0 reasoning requires the approved `openai_api_key` Compose secret. Do not put a key in `.env`, source code, documentation, logs, or Git, and do not create a placeholder.

Compose binds the service to `127.0.0.1:8000` only. There is no public host port binding, and authentication routes reject non-private source addresses. Stage 1 archives, Mobile Kite state, and analysis runs use separate Docker-managed volumes: `nexus-mobile-stage1-archives`, `nexus-mobile-kite-auth`, and `nexus-mobile-analysis-runs`. They survive container recreation. The auth volume is mounted only at `/var/lib/nexus-mobile/auth` and is not populated from any Original Nexus path. The image includes the versioned active SOP resources needed to create analysis run records.

The container runs as UID:GID `10001:10001`. Provision the analysis volume with that owner and at least owner read/write/execute permission on `/var/lib/nexus-mobile/analysis/runs` (recommended directory mode `0750`); the application creates scanner subdirectories beneath it. The local permission smoke test does not establish OCI volume ownership or permissions.

### Standalone Scanner Archive Migration

The importer defaults to a non-mutating audit. It copies historical daily runs, daily analytics and diagnostics, intraday runs, and intraday analytics into separate `daily/legacy/` and `intraday/legacy/` directories under the scanner storage root. Run IDs, archive-relative paths, file contents, and timestamps are preserved. Latest snapshots are excluded because they duplicate historical records. Existing identical files are skipped; conflicting files are reported and never overwritten.

```powershell
python -m app.intraday_scanner.migration --source ..\kite-scanner --analysis-runs data\analysis\runs
```

Review the printed counts, duplicate run IDs, skipped records, and errors before importing. Add `--apply` only when the dry-run report is approved; repeated imports are idempotent.

Run IDs use the Asia/Kolkata date and a persistent per-day sequence (`NX-YYYYMMDD-NNN`). Allocation is protected by a filesystem lock and an atomically replaced counter on the analysis volume. Per-run status updates and execution locks also use filesystem locks. This is suitable for the single-container deployment; do not share the volume across independent hosts or container replicas and expect distributed-lock guarantees. Creating a run verifies and copies the committed active SOP v6.0 resources. Stage directories are initialized empty, and no placeholder acquisition or analysis artifacts are created.

Stage-specific SOP context resources are maintained under `docs/sop/v6.0/stages/` and validated against the approved SOP checksum and pinned resource checksums during application startup. Stage 0 uses one independent OpenAI Responses API call after authentication, acquisition, and essential-data preflight succeed; it receives shared safety rules, Stage 0 context, raw Stage 0 data, and session details. The complete SOP PDF is never sent. The three candle-derived inputs are reported as not precomputed, but do not alone block reasoning: OpenAI assesses them from acquired candles when the SOP and supplied data allow, otherwise it must return DATA INSUFFICIENT and Stage 0 stops. The app infers session dates only when Nifty and BankNifty current source timestamps and intraday candles agree with the local analysis date and their daily histories agree on the prior session; inconsistent or missing dates remain blocked. Stage 1 and Stage 2 reasoning are not implemented. The SOP does not define the Stage 2 Structure Score point-allocation formula. Stage 2 must not produce a calculated score or qualify a trade from an invented score until an authoritative SOP addendum defines it.

Run Stage 0 from the private automation endpoint `/automation/runs/{run_id}/stage0/analyze`. The existing `/stage0/preflight` endpoint is retained as a deprecated alias to the same complete workflow. A valid Stage 0 PASS moves the run to `AWAITING_STAGE_1`; neutral, conflicted, or failed Stage 0 decisions stop the run without executing later stages.

The mobile page provides two independent Stage 0 actions. **Fetch Stage 0 Raw JSON** calls only `POST /mobile/stage0/raw`, displays and downloads its existing JSON response, and neither creates an automation run nor invokes the LLM. **Run Stage 0 LLM Analysis** creates an automation run and calls `POST /automation/runs/{run_id}/stage0/analyze`; this action requires the `openai_api_key` secret and persists the existing reasoning and decision artifacts. LLM failures do not affect raw acquisition. Stage 1 and Stage 2 remain separate raw acquisition actions. A PASS persists Stage 0 artifacts and changes the run to `AWAITING_STAGE_1`; it does not execute Stage 1 or Stage 2. A non-PASS decision persists `NO_TRADE` and marks later stages skipped.

### Production backup and rollback (approval required; do not run during preparation)

This procedure stops the running application only after an explicitly approved maintenance window, so the Kite authentication, Stage 1 archive, and optional analysis-volume archives are consistent. It saves the original image by tag and ID, redacted container metadata, network metadata, Compose and environment files, and verified volume archives. The backup directory is root-only. It prints no environment values or volume contents.

Run this on OCI only after the maintenance-window approval, while `/opt/nexus-mobile/compose.yaml` and `.env` still contain the original deployment configuration. It requires GNU `tar`, `jq`, `sha256sum`, and Python 3:

```bash
sudo env MAINTENANCE_WINDOW_APPROVED=YES bash -s <<'BASH'
set -Eeuo pipefail

app=/opt/nexus-mobile
container=nexus-mobile
[[ "${MAINTENANCE_WINDOW_APPROVED:-}" == YES ]] || {
  echo "Explicit maintenance-window approval is required." >&2
  exit 2
}
command -v jq >/dev/null
command -v sha256sum >/dev/null
command -v tar >/dev/null
command -v python3 >/dev/null
cd "$app"
test -s compose.yaml
test -s .env

stamp=$(date -u +%Y%m%dT%H%M%SZ)
backup_root="$app/backups"
backup="$backup_root/$stamp"
install -d -o root -g root -m 0700 "$backup_root" "$backup"
chmod 0700 "$backup_root" "$backup"

running=$(docker inspect -f '{{.State.Running}}' "$container")
test "$running" = true
image_ref=$(docker inspect -f '{{.Config.Image}}' "$container")
image_id=$(docker inspect -f '{{.Image}}' "$container")
test "$(docker image inspect -f '{{.Id}}' "$image_ref")" = "$image_id"
printf '%s\n' "$image_ref" > "$backup/original-image-ref"
printf '%s\n' "$image_id" > "$backup/original-image-id"
cp -a compose.yaml .env "$backup/"
chmod 0600 "$backup/compose.yaml" "$backup/.env"
docker inspect "$container" |
  jq '.[0] | .Config.Env = ((.Config.Env // []) | map((split("=")[0]) + "=[REDACTED]"))' \
  > "$backup/container-inspect-redacted.json"
docker inspect "$container" |
  jq -r '.[0].NetworkSettings.Networks | keys[]' |
  while IFS= read -r network; do
    docker network inspect "$network" > "$backup/network-$network.json"
  done
volumes=()
volume_bytes=0
for volume in nexus-mobile-kite-auth nexus-mobile-stage1-archives nexus-mobile-analysis-runs; do
  if docker volume inspect "$volume" >/dev/null 2>&1; then
    mountpoint=$(docker volume inspect -f '{{.Mountpoint}}' "$volume")
    test -d "$mountpoint"
    volume_bytes=$((volume_bytes + $(du -sb "$mountpoint" | cut -f1)))
    volumes+=("$volume")
  elif [[ "$volume" != nexus-mobile-analysis-runs ]]; then
    echo "Required existing volume is missing: $volume" >&2
    exit 1
  fi
done
image_bytes=$(docker image inspect -f '{{.Size}}' "$image_ref")
required_bytes=$(((volume_bytes + image_bytes) * 12 / 10 + 1073741824))
available_bytes=$(df -PB1 "$backup" | awk 'END {print $4}')
if (( available_bytes < required_bytes )); then
  echo "Insufficient backup disk space; no application stop was requested." >&2
  exit 1
fi
docker image save "$image_ref" -o "$backup/original-image.tar"

stopped=0
cleanup() {
  result=$?
  trap - EXIT
  if (( stopped )); then
    if docker start "$container" >/dev/null; then
      healthy=
      for attempt in $(seq 1 60); do
        state=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container")
        if [[ "$state" == healthy || "$state" == running ]]; then
          healthy=1
          break
        fi
        if [[ "$state" == unhealthy || "$state" == exited ]]; then
          break
        fi
        sleep 5
      done
      if [[ -z "$healthy" ]]; then
        echo "Original application did not return to healthy/running state." >&2
        result=1
      fi
    else
      echo "Could not restart the original application." >&2
      result=1
    fi
  fi
  exit "$result"
}
trap cleanup EXIT

stopped=1
docker stop --time 60 "$container" >/dev/null
for volume in "${volumes[@]}"; do
  mountpoint=$(docker volume inspect -f '{{.Mountpoint}}' "$volume")
  archive="$backup/$volume.tar"
  (
    cd "$mountpoint"
    find . -xdev -type f -print0 | sort -z | xargs -0 -r sha256sum
  ) > "$backup/$volume.files.sha256"
  file_count=$(find "$mountpoint" -xdev -type f -printf . | wc -c)
  tar --numeric-owner --xattrs --acls --sparse --one-file-system \
    -cpf "$archive" -C "$mountpoint" .
  tar -tf "$archive" >/dev/null
  tar --compare --xattrs --acls --file="$archive" --directory="$mountpoint" .
  archive_file_count=$(python3 -c \
    'import sys,tarfile; t=tarfile.open(sys.argv[1]); print(sum(m.isfile() or m.islnk() for m in t))' \
    "$archive")
  test "$archive_file_count" = "$file_count"
  (
    cd "$mountpoint"
    find . -xdev -type f -print0 | sort -z | xargs -0 -r sha256sum
  ) > "$backup/$volume.files.after.sha256"
  cmp "$backup/$volume.files.sha256" "$backup/$volume.files.after.sha256"
  rm "$backup/$volume.files.after.sha256"
done
find "$backup" -type f ! -name SHA256SUMS -print0 |
  sort -z | xargs -0 sha256sum > "$backup/SHA256SUMS"
chmod -R go-rwx "$backup"
(
  cd "$backup"
  sha256sum --check SHA256SUMS
)
BASH
```

The command deliberately does not run as part of deployment preparation. If it exits after stopping the application, its exit trap attempts to restart the original container and waits for its health check. Confirm the application is healthy and verify `SHA256SUMS` before proceeding. If the analysis volume does not exist, it is omitted; the script neither creates nor modifies volumes.

After an approved candidate deployment, rollback the application and Compose configuration without deleting, recreating, or restoring over persistent volumes:

```bash
sudo bash -s -- /opt/nexus-mobile/backups/REPLACE_WITH_TIMESTAMP <<'BASH'
set -euo pipefail
backup=$1
cd /opt/nexus-mobile
(
  cd "$backup"
  sha256sum --check SHA256SUMS
)
cp -a "$backup/compose.yaml" ./compose.yaml
cp -a "$backup/.env" ./.env
docker image load -i "$backup/original-image.tar"
image_ref=$(cat "$backup/original-image-ref")
expected_id=$(cat "$backup/original-image-id")
test "$(docker image inspect -f '{{.Id}}' "$image_ref")" = "$expected_id"
docker compose -f /opt/nexus-mobile/compose.yaml up -d --no-deps nexus-mobile
health=
for attempt in $(seq 1 60); do
  health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' nexus-mobile)
  if [[ "$health" == healthy ]]; then
    break
  fi
  if [[ "$health" == unhealthy || "$health" == exited ]]; then
    echo "Original application failed its health check." >&2
    exit 1
  fi
  sleep 5
done
test "$health" = healthy
docker compose -f /opt/nexus-mobile/compose.yaml ps
BASH
```

Rollback has single-container downtime during recreation. It preserves current volumes. Restore a volume archive only as a separate, explicitly approved recovery action with the application stopped; never use `docker compose down -v`.

The Compose deployment fixes `ANALYSIS_RUNS_PATH` to the mounted `/var/lib/nexus-mobile/analysis/runs`. For a custom container path, update both the environment value and persistent volume mount and ensure the mounted directory is writable by UID 10001. Local development defaults to `data/analysis/runs` without requiring Docker.

## Linux VPS and Tailscale

1. Install Docker Engine and the Docker Compose plugin on a supported Ubuntu VPS.
2. Install and authenticate Tailscale on the VPS and Android phone into the same tailnet. Apply least-privilege ACLs so only approved devices/users can reach this host.
3. Do not open port 8000 in the VPS firewall or cloud security group. Allow only the required Tailscale transport and outbound HTTPS for Kite/NSE.
4. For local development, deploy this directory independently and use the local `compose.yaml`. The production candidate is `deploy/compose.production.yaml`; it requires the pre-existing external Kite-auth, Stage 1 archive, and Docker network resources, and an explicitly provisioned external analysis volume. Do not use the local Compose startup instructions as a production deployment procedure.
5. Publish the private mobile UI through Tailscale Serve, forwarding to localhost:

```bash
sudo tailscale serve --bg http://127.0.0.1:8000
```

Use the HTTPS Tailscale hostname shown by `tailscale serve status` from the phone, ending in `/mobile`. Tailscale Serve is private to the tailnet unless explicitly configured otherwise; do not enable Funnel or any public ingress.

The production candidate Compose is different from the generic local binding above: it preserves the existing `100.77.238.66:8000:8000` host binding. This is a tailnet-interface listener, not a localhost-only listener. Before relying on the shared private-client authorization for scanner access:

- Configure `TAILSCALE_SERVE_PROXY_IPS` with the observed Tailscale Serve proxy source IP (`100.77.238.66` in the current OCI deployment).
- Keep the OCI host firewall and tailnet ACL restrictive. Permit intended clients to reach the HTTPS Tailscale Serve hostname, and restrict direct access to backend TCP port 8000 so unauthorized tailnet devices cannot bypass Serve.
- Verify the backend observes the expected `request.client.host` for genuine Serve traffic. Do not assume the proxy address; confirm it from the running deployment.
- Do not enable Funnel or public ingress. The shared dependency does not authenticate individual Tailscale users and accepts private source addresses, so network-level restrictions on direct backend access are essential.
- The scanner's Kite session validation remains in place for `POST /api/intraday-scanner/run`; this change does not execute a scan during deployment.

The scanner no longer requires `SCANNER_OPERATOR_ALLOWLIST`, `Tailscale-User-Login`, or the `nexus-mobile.com/scanner-run` app capability. These are not part of Option A authorization.

### Production deployment sequence (approval required; do not skip steps)

The following is an ordered preparation checklist, not authorization to deploy. Stop if any prerequisite fails. Do not replace the running container until steps 1–8 are complete and independently reviewed.

1. Obtain explicit maintenance-window and deployment approval. Confirm the production Compose path, current image reference, existing Kite-auth and Stage 1 volume names, and approved OpenAI secret source without printing secret contents.
2. Complete the documented application-consistent backup procedure above. Verify its image ID, Compose/environment backups, volume archives, file counts, checksums, and archive integrity. Confirm the original application has returned healthy before continuing.
3. Only after separate explicit approval to provision storage, create the external analysis volume if it does not already exist. Never create or alter the existing Kite-auth or Stage 1 volumes as part of this step.

   ```bash
   sudo docker volume create nexus-mobile-analysis-runs
   ```

4. Set the analysis volume directory owner to UID/GID `10001:10001` and mode `0750` (or stricter if compatible). Verify the mounted directory ownership and mode, then run a disposable candidate-container write/read/rename/delete test as UID/GID 10001 with a read-only root filesystem and `/tmp` tmpfs. Do not proceed unless every operation succeeds.
5. Run the archive migration CLI in dry-run mode against the intended source and analysis path. Review its counts, conflicts, skipped snapshots, and errors. Do not apply migration at this stage.
6. Obtain separate explicit archive-import approval. Only then run the reviewed migration with `--apply`; verify source/destination counts and checksums, and preserve the original source archives.
7. Transfer the approved candidate image and production Compose file only after the prior backup, storage, and migration approvals. Generate a SHA-256 checksum on the source, transfer both files over the approved channel, and verify the checksum on the target before loading the image.
8. On the target Linux host, resolve the production Compose configuration using the actual protected `.env`, Kite secrets, and approved OpenAI secret. Run `docker compose -f /opt/nexus-mobile/compose.yaml config --quiet`; do not print the rendered configuration or secret contents. Verify the expected existing external network/volumes and tailnet-only bind address.
9. Only after steps 1–8 pass, obtain final replacement approval and recreate the Nexus Mobile service without removing volumes. Wait for the container health check to pass; retain the backed-up image and Compose/environment files for rollback.
10. Before any scanner run, smoke-test the existing Kite authentication status, raw Stage 0 JSON action, Stage 0 LLM action only if its approved secret is present and invocation is separately authorized, Stage 1 raw acquisition, and Stage 2 raw acquisition. Verify scanner status/history access without starting a scan. The first scanner execution requires its own explicit approval.

## Health, Logs, and Operations

The container health probe requests `GET /mobile`. `GET /automation/health` separately reports run-storage readiness and active SOP checksum validity without exposing filesystem paths. Neither health check performs market-data requests or exposes configuration values.

```bash
docker compose ps
docker compose logs --tail=100 -f nexus-mobile
docker compose restart nexus-mobile
docker compose down
```

Do not use `docker compose down -v` unless deletion of archives, Kite session data, and analysis runs is explicitly intended.

Request logs include request ID, path, HTTP status, and duration. They do not include payloads, cookies, headers, or secrets. Application errors are summarized by exception category.

## Tests

```bash
python -m pytest -q
```

The tests cover route inventory, raw serialization, valid empty NSE datasets, archives, exact NSE equity identity, mapping/alias contracts, Stage 2 context behavior, automation run persistence and locking, SOP integrity, and an import-isolation check that verifies the application modules are loaded from this project.

## Troubleshooting

- **Kite-backed routes unavailable:** check `/auth/zerodha/status` locally/private. If login is required, complete Zerodha login from the Mobile UI; inspect logs for error category only.
- **Exact stock unresolved:** the current Kite instrument master may not include an exact NSE cash-equity row. The service intentionally does not substitute another ticker or BSE listing.
- **NSE 401/403 or request failures:** the client refreshes cookies and retries. NSE may rate-limit or block a VPS egress address; check outbound DNS/HTTPS and retry policy before changing source behavior.
- **No phone access:** verify both devices are in the same tailnet, Tailscale ACLs allow access, `tailscale serve status` is healthy, and public port 8000 remains closed.
- **Archive permission errors:** ensure the mounted archive volume is writable by UID/GID 10001.
- **Container healthy but acquisition failing:** health indicates only that the application/UI is serving. It deliberately does not probe external market-data providers.

## Security Notes

The generic Compose network boundary is Android phone -> Tailscale Serve -> localhost-bound service -> outbound HTTPS to Kite/NSE. The production candidate instead retains the approved tailnet-IP host binding; direct access is governed by tailnet ACLs and must be verified separately from Serve before scanner authorization is enabled. FastAPI must not be exposed to the public internet. Never enable Tailscale Funnel for this service. Kite credentials stay on the server; mobile responses contain only the requested acquisition evidence.
