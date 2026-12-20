# Mission 04 Phase 9.2D — Read-only OCI Host Evidence Runbook

**Historical runbook:** runtime settings and calendar-loader commands below
describe the earlier release and may not apply to current source. See the
[current runtime matrix](mission04-runtime-configuration-matrix.md).

This runbook collects read-only evidence from the OCI host. It does not authorize deployment, service changes, a diagnostic request, or Kite access. The commands below have not been executed by Copilot.

## 1. Local source findings

Local repository inspection found two Compose files: `compose.yaml` and `deploy/compose.production.yaml`. The latter is the production candidate, but it must not be assumed to be the Compose file active on OCI. The remote commands discover the running container's Compose labels and report the active paths.

The production candidate currently declares service `nexus-mobile`, container name `nexus-mobile`, image tag `nexus-mobile:phase6b-final`, user `10001:10001`, an external `/opt/nexus-mobile/.env`, and a Docker secret for `mission04_diagnostic_operator_token` sourced from `/opt/nexus-mobile/secrets/mission04_diagnostic_operator_token.txt`. Kite secret names are `kite_api_key` and `kite_api_secret`. Default in-container secret paths are `/run/secrets/<secret-name>`.

The diagnostic reads these non-secret policy settings:

- `REQUEST_TIMEOUT_SECONDS` (must be 1–15)
- `MISSION04_CALENDAR_PATH`
- `MISSION04_CALENDAR_MAX_AGE_SECONDS`
- `MISSION04_MASTER_MAX_AGE_SECONDS`
- `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS`
- `MISSION04_PRICE_TICK`
- `MISSION04_QUOTE_CLOCK_SKEW_SECONDS`
- `MISSION04_MAX_HISTORY_RANGE_SECONDS` (maximum 22500)
- `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE` (presence is checked; its value is not printed)
- `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` (defaults to `UNVERIFIED`)
- `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` (optional)

The diagnostic operator token may be supplied by `MISSION04_DIAGNOSTIC_OPERATOR_TOKEN` or the secret file. It must not be printed or read by the audit commands. Kite API credential/session values are also excluded.

The calendar JSON artifact should identify `schema_version`, `calendar_version`, `calendar_year`, `market_segment`, `verified_at`, `effective_from`, `effective_to`, and its session-date classifications. The audit reports only summary fields and a checksum, not full calendar contents.

## 2. Run from Windows PowerShell

First verify the OCI host fingerprint through the already-approved channel. The command below requires an existing `known_hosts` entry and refuses unknown or changed host keys. Do not use `ssh-keyscan` to trust a key without independent verification.

Copy the Bash script from section 3 into the here-string in this PowerShell block. It passes the script over SSH; it does not create a local script file.

```powershell
$Key = Join-Path $HOME 'Downloads\ssh-key-2026-11-06.key'
$KnownHosts = Join-Path $HOME '.ssh\known_hosts'
$Target = 'ubuntu@152.70.66.113'

if (-not (Test-Path -LiteralPath $Key -PathType Leaf)) {
    throw 'SSH key file is unavailable.'
}
if (-not (Test-Path -LiteralPath $KnownHosts -PathType Leaf)) {
    throw 'No existing known_hosts file; verify/pin the host key through the approved channel first.'
}

# Replace this placeholder with the complete Bash script in section 3.
$RemoteAudit = @'
PASTE THE SECTION 3 SCRIPT HERE
'@
$RemoteAudit = $RemoteAudit -replace "`r`n", "`n"

$RemoteAudit | & ssh -T -i $Key `
    -o IdentitiesOnly=yes `
    -o BatchMode=yes `
    -o StrictHostKeyChecking=yes `
    -o UpdateHostKeys=no `
    -o UserKnownHostsFile="$KnownHosts" `
    -o ForwardAgent=no `
    -o ClearAllForwardings=yes `
    -o ConnectTimeout=10 `
    $Target 'bash -s'
if ($LASTEXITCODE -ne 0) {
    throw "Read-only remote audit stopped with exit code $LASTEXITCODE."
}
```

The key is referenced by path only. If SSH host-key or authentication checks fail, stop; do not weaken SSH checks or change key permissions as part of this audit.

## 3. Remote read-only Bash script

This script:

- Finds likely Nexus containers by Compose service label, container name, or image reference.
- Prints only relevant container summaries and Compose labels.
- Reads no secret file contents and never prints any environment array.
- Uses the running container's selected runtime environment for policy evidence.
- Does **not** run `docker compose config`: Compose labels do not retain all original interpolation inputs.
- Does not start, stop, restart, recreate, build, pull, or deploy containers.

```bash
set -Eeuo pipefail
cd /opt/nexus-mobile

if ! docker info >/dev/null 2>&1; then
    echo 'docker_access=unavailable; stop and request approved read-only Docker access'
    exit 2
fi

mapfile -t ALL_IDS < <(docker ps -aq)
CANDIDATES=()
for id in "${ALL_IDS[@]}"; do
    name=$(docker inspect --format '{{.Name}}' "$id" 2>/dev/null || true)
    name=${name#/}
    service=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$id" 2>/dev/null || true)
    image=$(docker inspect --format '{{.Config.Image}}' "$id" 2>/dev/null || true)
    if [[ "$service" == 'nexus-mobile' || "$name" == *nexus-mobile* || "$image" == *nexus-mobile* ]]; then
        CANDIDATES+=("$id")
    fi
done

printf 'nexus_candidate_containers=%s\n' "${#CANDIDATES[@]}"
RUNNING_SERVICE_REPLICAS=0
PROJECTS=''
for id in "${CANDIDATES[@]}"; do
    name=$(docker inspect --format '{{.Name}}' "$id")
    name=${name#/}
    project=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$id" 2>/dev/null || true)
    service=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$id" 2>/dev/null || true)
    state=$(docker inspect --format '{{.State.Status}}' "$id")
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}not-configured{{end}}' "$id")
    image=$(docker inspect --format '{{.Config.Image}}' "$id")
    printf 'container id=%s name=%s project=%s service=%s state=%s health=%s image=%s\n' \
        "$id" "$name" "$project" "$service" "$state" "$health" "$image"
    if [[ "$service" == 'nexus-mobile' && "$state" == 'running' ]]; then
        RUNNING_SERVICE_REPLICAS=$((RUNNING_SERVICE_REPLICAS + 1))
    fi
    if [[ -n "$project" && " $PROJECTS " != *" $project "* ]]; then
        PROJECTS="$PROJECTS $project"
    fi
done
printf 'running_nexus_mobile_service_replicas=%s\n' "$RUNNING_SERVICE_REPLICAS"

for project in $PROJECTS; do
    printf 'compose_project_containers project=%s\n' "$project"
    docker ps -a --filter "label=com.docker.compose.project=$project" \
        --format 'name={{.Names}} image={{.Image}} status={{.Status}}'
done

for id in "${CANDIDATES[@]}"; do
    state=$(docker inspect --format '{{.State.Status}}' "$id")
    [[ "$state" == 'running' ]] || continue

    echo "runtime_image container_id=$id"
    docker inspect --format 'reference={{.Config.Image}} image_id={{.Image}}' "$id"
    image_id=$(docker inspect --format '{{.Image}}' "$id")
    docker image inspect --format 'repo_digests={{json .RepoDigests}}' "$image_id" 2>/dev/null \
        || echo 'repo_digests=unavailable'
    docker inspect --format \
        'compose_project={{index .Config.Labels "com.docker.compose.project"}} compose_service={{index .Config.Labels "com.docker.compose.service"}} compose_config_hash={{index .Config.Labels "com.docker.compose.config-hash"}} compose_working_dir={{index .Config.Labels "com.docker.compose.project.working_dir"}} compose_files={{index .Config.Labels "com.docker.compose.project.config_files"}}' \
        "$id"
    compose_workdir=$(docker inspect --format \
        '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$id" 2>/dev/null || true)
    compose_files=$(docker inspect --format \
        '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$id" 2>/dev/null || true)
    if [[ -z "$compose_workdir" || -z "$compose_files" ]]; then
        echo 'current_compose_file_hashes=unavailable; active Compose identity is unverified'
    else
        IFS=',' read -r -a compose_file_array <<< "$compose_files"
        for compose_file in "${compose_file_array[@]}"; do
            if [[ "$compose_file" == /* ]]; then
                resolved_file="$compose_file"
            else
                resolved_file="$compose_workdir/$compose_file"
            fi
            if [[ -r "$resolved_file" ]]; then
                checksum=$(sha256sum -- "$resolved_file" | awk '{print $1}')
                printf 'current_compose_file path=%s sha256=%s\n' "$resolved_file" "$checksum"
            else
                printf 'current_compose_file path=%s state=missing_or_unreadable\n' "$resolved_file"
            fi
        done
    fi

    echo 'container_mounts (source paths are omitted except the three secret source paths below):'
    mounts_json=$(docker inspect --format '{{json .Mounts}}' "$id")
    printf '%s' "$mounts_json" | python3 -B -c '
import json,sys
for m in json.load(sys.stdin):
    print("mount type={} target={} read_only={}".format(
        m.get("Type"), m.get("Destination"), not m.get("RW", False)
    ))
'

    echo 'process_counts (no process command lines are printed):'
    docker exec "$id" python3 -B -c '
import glob,os
app=uvicorn_cli=spawn=mission04_cli=worker_marker=0
for p in glob.glob("/proc/[0-9]*/cmdline"):
    try:
        pid=int(p.split("/")[2])
        if pid == os.getpid():
            continue
        argv=[x for x in open(p,"rb").read().split(b"\0") if x]
    except (OSError,ValueError):
        continue
    for i,token in enumerate(argv[:-1]):
        if token == b"-m" and argv[i+1] == b"app": app += 1
        if token == b"-m" and argv[i+1] == b"app.mission04": mission04_cli += 1
    if any(x == b"uvicorn" or x.endswith(b"/uvicorn") for x in argv):
        uvicorn_cli += 1
    joined=b" ".join(argv)
    if b"multiprocessing.spawn" in joined or b"--multiprocessing-fork" in joined:
        spawn += 1
    if b"mission04.worker" in joined or b"Mission04Worker" in joined:
        worker_marker += 1
print(f"python_m_app={app} uvicorn_cli={uvicorn_cli} uvicorn_spawn_candidates={spawn} mission04_cli={mission04_cli} worker_markers={worker_marker}")
' || echo 'process_counts=unavailable'

    echo 'runtime non-secret settings (only allowlisted keys are read/printed):'
    if ! docker exec -i "$id" python3 -B - <<'PY'
import datetime,hashlib,ipaddress,json,os,stat
safe=("HOST","PORT","REQUEST_TIMEOUT_SECONDS",
      "MISSION04_CALENDAR_MAX_AGE_SECONDS","MISSION04_MASTER_MAX_AGE_SECONDS",
      "MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS","MISSION04_PRICE_TICK",
      "MISSION04_QUOTE_CLOCK_SKEW_SECONDS","MISSION04_MAX_HISTORY_RANGE_SECONDS",
      "MISSION04_CANDLE_TIMESTAMP_SEMANTICS","MISSION04_NAIVE_TIMESTAMP_TIMEZONE")
for k in safe:
    v=os.environ.get(k)
    if k=="MISSION04_CANDLE_TIMESTAMP_SEMANTICS" and not v:
        v="UNVERIFIED (default)"
    print(k+"="+("<unset>" if v is None or v=="" else json.dumps(v,ensure_ascii=True)))
for k in ("MISSION04_REGULAR_SESSION_SOURCE_REFERENCE",
          "MISSION04_DIAGNOSTIC_OPERATOR_TOKEN","KITE_API_KEY",
          "KITE_API_SECRET","KITE_ACCESS_TOKEN","SCANNER_OPERATOR_ALLOWLIST"):
    print(k+"_presence="+("set" if k in os.environ else "unset"))

raw=os.environ.get("TAILSCALE_SERVE_PROXY_IPS","").strip()
peers=[x.strip() for x in raw.split(",") if x.strip()]
valid=0
for peer in peers:
    try:
        ipaddress.ip_address(peer)
        valid += 1
    except ValueError:
        pass
print("TAILSCALE_SERVE_PROXY_IPS_configured={} entries={} valid_ip_entries={}".format(
    "yes" if raw else "no",len(peers),valid))

p=os.environ.get("MISSION04_CALENDAR_PATH","")
print("MISSION04_CALENDAR_PATH_configured="+("yes" if p else "no"))
if not p:
    print("calendar=path-unset")
else:
    try:
        st=os.stat(p)
        data=open(p,"rb").read()
        artifact=json.loads(data)
        version=artifact.get("calendar_version")
        schema=artifact.get("schema_version")
        year=artifact.get("calendar_year")
        segment=artifact.get("market_segment")
        verified=artifact.get("verified_at")
        start=artifact.get("effective_from")
        end=artifact.get("effective_to")
        checked=datetime.datetime.now(datetime.timezone.utc)
        age=None
        try:
            stamp=datetime.datetime.fromisoformat(str(verified).replace("Z","+00:00"))
            age=int((checked-stamp.astimezone(datetime.timezone.utc)).total_seconds())
        except (TypeError,ValueError):
            pass
        print(f"calendar=readable=yes basename={os.path.basename(p)} bytes={st.st_size} mode={stat.S_IMODE(st.st_mode):04o} sha256={hashlib.sha256(data).hexdigest()} schema_version={schema} calendar_version={version} calendar_year={year} market_segment={segment} verified_at={verified} effective_from={start} effective_to={end} verified_age_seconds={age}")
        try:
            from app.mission04.calendar import TradingCalendar
            from zoneinfo import ZoneInfo
            max_age=datetime.timedelta(seconds=int(os.environ.get("MISSION04_CALENDAR_MAX_AGE_SECONDS","0")))
            local_date=checked.astimezone(ZoneInfo("Asia/Kolkata")).date()
            result=TradingCalendar.from_file(p,max_age=max_age).evaluate(local_date,checked_at=checked)
            print(f"calendar_loader_status={result.status.value} trading_date={result.trading_date.isoformat()} calendar_loader_reason={result.reason}")
        except (ImportError,TypeError,ValueError,OSError,KeyError) as exc:
            print(f"calendar_loader_validation=unavailable_or_invalid error_type={type(exc).__name__}")
    except FileNotFoundError:
        print("calendar=missing")
    except PermissionError:
        print("calendar=present_but_not_readable_by_application_user")
    except (OSError,UnicodeError,json.JSONDecodeError):
        print("calendar=unreadable_or_invalid_json")
PY
    then
        echo 'runtime_settings_calendar=inspection_failed'
    fi

    # Discover actual secret source and target paths from Docker's mount metadata.
    secret_mounts=$(printf '%s' "$mounts_json" | python3 -B -c '
import json,os,sys
wanted={"mission04_diagnostic_operator_token","kite_api_key","kite_api_secret"}
for m in json.load(sys.stdin):
    target=m.get("Destination","")
    base=os.path.basename(target)
    if target.startswith("/run/secrets/") and base in wanted:
        print("{}\t{}\t{}".format(base,m.get("Source",""),target))
')
    while IFS=$'\t' read -r secret_name source_path target_path; do
        [[ -n "$secret_name" ]] || continue
        if [[ -n "$source_path" ]]; then
            metadata=$(stat -Lc '%a %u %g %s' -- "$source_path" 2>/dev/null || true)
            if [[ -n "$metadata" ]]; then
                printf 'secret_source name=%s path=%s mode_uid_gid_bytes=%s\n' \
                    "$secret_name" "$source_path" "$metadata"
            else
                printf 'secret_source name=%s path=%s state=missing_or_not_statable\n' \
                    "$secret_name" "$source_path"
            fi
        else
            printf 'secret_source name=%s state=source_path_unavailable\n' "$secret_name"
        fi
        docker exec "$id" python3 -B -c '
import os,stat,sys
p=sys.argv[1]
try:
    s=os.stat(p)
    print(f"secret_mount name={os.path.basename(p)} present=yes readable={os.access(p,os.R_OK)} mode={stat.S_IMODE(s.st_mode):04o} uid={s.st_uid} gid={s.st_gid} bytes={s.st_size}")
except OSError:
    print(f"secret_mount name={os.path.basename(p)} present=no_or_unreadable")
' "$target_path" || true
    done <<< "$secret_mounts"

    # Compose labels do not retain original --env-file or shell interpolation inputs.
    echo 'compose_render=not-run; see interpolation-input gate in section 4'
done

echo 'nexus_mobile_image_inventory (repository:tag | registry_digest | local_image_id):'
docker image ls --digests --format '{{.Repository}}:{{.Tag}}|{{.Digest}}|{{.ID}}' \
    | awk -F '|' '$1 ~ /nexus-mobile/ {print}'

echo 'mission04_named_containers (names and image references only):'
docker ps -a --format '{{.Names}}|{{.Image}}|{{.Status}}' \
| awk -F '|' 'tolower($1" "$2) ~ /mission04|rover/ {print}'
echo 'host_mission04_process_markers (arguments are not printed):'
python3 -B -c '
import glob,os
count=0
for p in glob.glob("/proc/[0-9]*/cmdline"):
    try:
        pid=int(p.split("/")[2])
        if pid == os.getpid():
            continue
        argv=[x for x in open(p,"rb").read().split(b"\0") if x]
    except (OSError,ValueError):
        continue
    joined=b" ".join(argv).lower()
    if b"mission04.worker" in joined or b"app.mission04" in joined or b"mission04worker" in joined:
        count += 1
print(f"host_worker_process_markers={count}")
'
```

This reads only the calendar artifact itself (a non-secret JSON artifact) to produce its schema summary and checksum. Secret files are queried with `stat` only; no `cat`, `head`, `wc`, hashing, parsing, or application-level token check is performed on them.

## 4. Compose reconstruction and interpolation-input gate

Container labels can identify `com.docker.compose.project.config_files`, working directory, service, and Compose service config hash. They do **not** prove which `--env-file` arguments or exported shell variables were used when Compose created the container. A current `docker compose config` run can therefore produce a different configuration from the one that created the running container.

The default script intentionally does not re-render Compose. It reports actual running-container metadata and selected non-secret runtime settings instead.

If the active Compose project, service, file paths, or working directory cannot be established unambiguously from the running container labels, stop all Compose-dependent checks and report the identity as unverified. Direct Docker runtime observations may still be recorded, but they must not be presented as evidence of a particular Compose file.

Only run a sanitized Compose render if an approved deployment record establishes all of the following:

1. The exact ordered Compose files and working directory used.
2. Every original `--env-file` path and its current content is proven unchanged since deployment, and its values are known not to contain credentials or other secret data.
3. Any shell/CI interpolation variables used at launch are recorded and proven unchanged; no secret values are placed in command arguments or printed.
4. The discovered running container service label is used as `COMPOSE_SERVICE_NAME`.

If any input is unknown, has changed, or may contain secret values that would be read into the rendered configuration, **stop this subcheck** and record `original_effective_compose=not-reconstructable`. Do not substitute the current shell environment, the repository `.env.example`, or an assumed `/opt/nexus-mobile/.env`.

When and only when those inputs are independently verified, use the exact original file/env-file arguments and working directory to create `rendered` in memory, suppressing Compose diagnostics:

```bash
# Example shape only. Fill these arguments from verified deployment records.
# Do not add secret values to this command.
rendered=$(docker compose --env-file "$VERIFIED_ENV_FILE" \
    -f "$VERIFIED_COMPOSE_FILE" config --format json 2>/dev/null) \
    || { echo 'verified_compose_render=failed'; exit 3; }
SERVICE_LABEL=$(docker inspect --format \
    '{{index .Config.Labels "com.docker.compose.service"}}' "$CID")

printf '%s' "$rendered" | COMPOSE_SERVICE_NAME="$SERVICE_LABEL" python3 -B -c '
import ipaddress,json,os,sys

def _valid_ip(value):
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False

config=json.load(sys.stdin)
service_name=os.environ["COMPOSE_SERVICE_NAME"]
service=config.get("services",{}).get(service_name)
if service is None:
    print("rendered_service=missing")
    raise SystemExit(2)
print("rendered_service="+service_name)
print("image="+json.dumps(service.get("image")))
print("container_name="+json.dumps(service.get("container_name")))
print("user="+json.dumps(service.get("user")))
print("read_only="+json.dumps(service.get("read_only")))
print("ports="+json.dumps(service.get("ports",[])))
env=service.get("environment",{}) or {}
safe=("HOST","PORT","REQUEST_TIMEOUT_SECONDS",
      "MISSION04_CALENDAR_MAX_AGE_SECONDS","MISSION04_MASTER_MAX_AGE_SECONDS",
      "MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS","MISSION04_PRICE_TICK",
      "MISSION04_QUOTE_CLOCK_SKEW_SECONDS","MISSION04_MAX_HISTORY_RANGE_SECONDS",
      "MISSION04_CANDLE_TIMESTAMP_SEMANTICS","MISSION04_NAIVE_TIMESTAMP_TIMEZONE")
for key in safe:
    value=env.get(key)
    if key=="MISSION04_CANDLE_TIMESTAMP_SEMANTICS" and not value:
        value="UNVERIFIED (default)"
    print(key+"="+("<unset>" if value is None or value=="" else json.dumps(str(value))))
proxy=str(env.get("TAILSCALE_SERVE_PROXY_IPS","") or "").strip()
peers=[x.strip() for x in proxy.split(",") if x.strip()]
print("TAILSCALE_SERVE_PROXY_IPS=redacted entries={} valid_ip_entries={}".format(
    len(peers),sum(_valid_ip(x) for x in peers)))
for key in ("MISSION04_CALENDAR_PATH","MISSION04_REGULAR_SESSION_SOURCE_REFERENCE",
            "MISSION04_DIAGNOSTIC_OPERATOR_TOKEN","KITE_API_KEY","KITE_API_SECRET",
            "KITE_ACCESS_TOKEN","SCANNER_OPERATOR_ALLOWLIST"):
    print(key+"_presence="+("set" if env.get(key) else "unset"))
mounts=[]
for item in service.get("secrets",[]):
    if isinstance(item,str):
        mounts.append({"name":item,"target":"/run/secrets/"+item})
    else:
        name=item.get("source","")
        mounts.append({"name":name,"target":item.get("target","/run/secrets/"+name)})
print("secret_mount_names_and_targets="+json.dumps(mounts))
'
unset rendered
```

The render is still labelled a reconstruction from verified inputs, not proof by itself of what was originally applied. Never print `$rendered`, the full Compose JSON, or an unfiltered `docker compose config` result.

## 5. Expected output and pass/fail criteria

| Evidence | Pass criteria | Fail / stop condition |
|---|---|---|
| Running containers and health | Exactly one running Nexus Mobile service container and health `healthy`; related project list contains no unexpected worker service. | Zero/multiple app containers, unhealthy/no health status, or unexplained worker service. |
| Replica count | `running_nexus_mobile_service_replicas=1`; check all matching project/container labels. | Any other count. An undeclared `deploy.replicas` is not proof of actual scale. |
| Uvicorn processes | Expected `python_m_app=1`, `uvicorn_spawn_candidates=0`, with no unexpected separate Uvicorn CLI process. | Multiple app/worker processes or inability to inspect. This process scan is command-line based; pair it with source lifecycle review. |
| Image identity | Running reference, immutable image ID (`sha256:…`) and available registry repo digest recorded. A known-good rollback image is independently matched to deployment records. | No immutable ID/digest, or no known-good rollback artifact. Do not rely only on a mutable tag. |
| Compose identity | Container labels identify project/service, active Compose file paths, working directory, and config hash. Current file hashes are recorded separately. | Missing/ambiguous labels or active files unreadable. A current file hash is not proof it matches the file used at container creation. |
| Effective settings | Only named non-secret policy keys are shown from the running container; required keys are set and in range (`REQUEST_TIMEOUT_SECONDS` 1–15, positive ages/tick, nonnegative skew, history ≤22500). | Missing/invalid values. Do not infer from a local render or `.env.example`. |
| Compose reconstruction | Run only when all original interpolation inputs are verified; output must be allowlist-filtered. | If original `--env-file` or shell interpolation inputs cannot be proven, stop and mark the original effective Compose render unavailable. |
| Trusted proxy peers | Allowlist entries parse as IP addresses and the operator privately confirms exact trusted TCP peer entries against the approved Tailscale Serve configuration. | Empty/malformed/mismatched peer allowlist or no approved reference for comparison. Redact peer addresses before sharing. |
| Operator and Kite secret files | Source and container mount are present; only permissions, owner IDs, size, and mount readability are reported. Files are not group/world writable; mounted files are readable by app UID. | Missing/unreadable/unsafe metadata. Size alone cannot prove operator-token contents or its effective post-trim length. |
| Calendar | Configured path is readable by app UID; checksum and version captured; the existing `TradingCalendar` loader returns `OPEN` or `CLOSED`, proving its schema, segment, freshness, and effective-date checks passed for the current Asia/Kolkata date. | Missing, unreadable, invalid schema/segment, stale verification, date outside range, or loader validation unavailable/`UNVERIFIED`. |
| Mission 04 worker | No worker CLI/process markers in the app container or host, no Mission 04-named container, and API lifecycle source does not start the worker. | Any worker process/container marker or ambiguous evidence. |

## 6. Redaction before sharing

The script does not print secret contents, API credentials, access tokens, session data, complete environment arrays, or full Compose output. Before sharing results, redact public/private host addresses, Tailscale peer details if collected separately, container IDs/names where sensitive, image registry hostnames, internal paths, volume names, usernames, and unexpected output. Preserve pass/fail results, counts, permission modes, sizes, policy values, calendar version/checksum, and image digests only if permitted by operations policy. Never share SSH key material or secret file contents.

## 7. Final evidence checklist

- [ ] Running container count, health, actual service replica count, and process counts recorded.
- [ ] Running image reference, image ID, registry digest, and approved rollback image digest recorded.
- [ ] Active Compose paths, working directory, Compose config hash, and current file hashes recorded.
- [ ] Effective runtime non-secret policy settings captured from the running container.
- [ ] Original Compose interpolation inputs verified before any optional Compose render; otherwise marked not reconstructable.
- [ ] Trusted proxy allowlist presence/validity checked and exact peer matched privately to the approved Tailscale Serve path.
- [ ] Operator and Kite secret file metadata captured only (presence, permissions, size, mount readability); no contents accessed.
- [ ] Calendar artifact readable, versioned, current, in range, and checksum recorded.
- [ ] No Mission 04 worker process/service found.
- [ ] No HTTP diagnostic or Kite request, container operation, file write, deployment, or Git mutation performed.

Stop after collecting and reviewing this evidence. This runbook does not authorize deployment or live diagnostics.
