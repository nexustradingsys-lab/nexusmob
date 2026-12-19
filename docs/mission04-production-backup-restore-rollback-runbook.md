# Nexus Mobile — Production Backup, Restore, and Rollback Runbook

**Status:** Prepared for operator review; not executed.
**Scope:** Production data and Mission 04 pre-deployment recovery.
**Evidence basis:** Repository inspection and prior read-only OCI observations through 2026-12-19. No OCI connection or production command was used for this runbook.

## 1. Known production layout

The last observed `nexus-mobile` container mounted these external Docker volumes read-write:

| Docker volume | Container path | Known data / sensitivity |
|---|---|---|
| `nexus-mobile-stage1-archives` | `/var/lib/nexus-mobile/stage1/runs` | Existing Stage 1 run/archive data. |
| `nexus-mobile-kite-auth` | `/var/lib/nexus-mobile/auth` | Persisted Kite session material; highly sensitive. Never print its contents. |
| `nexus-mobile-analysis-runs` | `/var/lib/nexus-mobile/analysis/runs` | Existing production analysis data and the planned Mission 04 database parent. |

These are external volumes; they must not be removed or recreated during deploy or rollback. The analysis volume was previously observed owned by UID `10001`, GID `999`, mode `0755`; the application runs as `10001:10001`. The Mission 04 directory/database did not exist in the last inspection.

Mission 04 database target:

`/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3`

`Mission04Database` creates the dedicated directory and, on POSIX systems,
enforces mode `0700` on that directory and `0600` on the database and SQLite
WAL/SHM sidecars after writable connections close. The application identity is
UID/GID `10001:10001`; verify ownership and modes after initialization.

Other state is not in those volumes:

- Active Compose file: `/opt/nexus-mobile/compose.option-a.yaml`; its `.env` is referenced by the service.
- Calendar bind directory: `/opt/nexus-mobile/calendars`. This is a host directory, not a Docker volume; archive it separately before replacing calendar files.
- Docker secrets are host files under `/opt/nexus-mobile/secrets`, mounted as individual read-only files. **Do not include secret contents in these data archives or roll back to previously exposed credentials.** Record metadata only; provision/rotate secrets separately.
- The prior container also had read-only Kite and OpenAI secret mounts. The Mission 04 override adds Telegram/operator secrets and the calendar bind; recheck the actual mounts at change time.

No executable production backup script was found in the repository. The existing [database helper](../app/mission04/database.py) provides SQLite online backup/restore functions. Its synthetic backup/restore tests are not a production-volume backup or restore drill.

Prior read-only evidence recorded active image `nexus-mobile:candidate-20261205` (`sha256:36ca3b235d74d75ac206cfb2a5fe4d739fcee65b9b39c17f1951d20a4c9db4ec`) and rollback tag `nexus-mobile:rollback-pre-candidate-20261205` (`sha256:4f8e4fa5fee029c3dcd8a0852c83547aa467110256a2e349522a3042252c4d27`). Re-verify both at change time. The observed container Compose hash differed from the current host-file render, so neither the old Compose file nor rollback tag is a certified rollback pair until the drift is explained.

## 2. Preconditions

Do not begin until an operator has:

1. Approved a maintenance window and confirmed there is exactly one intended `nexus-mobile` container.
2. Rechecked the active Compose invocation, service, image ID, container health, all volume mounts, and host Compose/`.env` hashes. Stop if these do not describe the same deployed configuration.
3. Confirmed sufficient free space for a full copy of all three volumes, calendars, and config; determined an approved encrypted off-host destination.
4. Confirmed root access, GNU `tar` with ACL/xattr support, Docker CLI, and `sha256sum` are available.
5. Ensured the backup destination is outside Docker volume mountpoints. A same-host backup alone is not disaster recovery.

Run the following only on the approved production host during the maintenance window. The commands below are instructions, not commands executed for this task.

## 3. Capture a timestamped, quiescent backup

Run in a root shell. This stops only the named application container to make the three volume archives and any SQLite files consistent; the `EXIT` trap attempts to start it again even if an archive command fails.

```sh
sudo -i
set -euo pipefail
umask 077

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_ROOT=/opt/nexus-mobile/backups
BACKUP_DIR="$BACKUP_ROOT/$STAMP"
CONTAINER=nexus-mobile
VOLUMES="nexus-mobile-stage1-archives nexus-mobile-kite-auth nexus-mobile-analysis-runs"

install -d -o root -g root -m 0700 "$BACKUP_ROOT"
mkdir -m 0700 "$BACKUP_DIR"   # Fails rather than reusing an existing timestamp.

test "$(docker inspect --format '{{.State.Running}}' "$CONTAINER")" = true
docker inspect --format \
  'name={{.Name}} image={{.Config.Image}} image_id={{.Image}} state={{.State.Status}} user={{.Config.User}}' \
  "$CONTAINER" > "$BACKUP_DIR/container-metadata.txt"
docker inspect --format '{{json .Mounts}}' "$CONTAINER" \
  > "$BACKUP_DIR/container-mounts.json"
docker volume inspect $VOLUMES > "$BACKUP_DIR/volume-metadata.json"
docker image inspect --format '{{.Id}} {{.RepoTags}}' \
  "$(docker inspect --format '{{.Config.Image}}' "$CONTAINER")" \
  > "$BACKUP_DIR/active-image.txt"

cp -a /opt/nexus-mobile/compose.option-a.yaml "$BACKUP_DIR/compose.option-a.yaml"
cp -a /opt/nexus-mobile/.env "$BACKUP_DIR/.env"
sha256sum /opt/nexus-mobile/compose.option-a.yaml /opt/nexus-mobile/.env \
  > "$BACKUP_DIR/host-config-sha256.txt"

restart_container() {
  if [ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER")" = false ]; then
    docker start "$CONTAINER" >/dev/null
  fi
}
trap restart_container EXIT
docker stop --time 30 "$CONTAINER"

for volume in $VOLUMES; do
  mountpoint=$(docker volume inspect --format '{{.Mountpoint}}' "$volume")
  test -d "$mountpoint"
  tar --create --file="$BACKUP_DIR/$volume.tar" \
    --directory="$mountpoint" --numeric-owner --acls --xattrs --sparse .
  tar --list --file="$BACKUP_DIR/$volume.tar" >/dev/null
done

if [ -d /opt/nexus-mobile/calendars ]; then
  tar --create --file="$BACKUP_DIR/calendars.tar" \
    --directory=/opt/nexus-mobile --numeric-owner --acls --xattrs calendars
fi

(
  cd "$BACKUP_DIR"
  sha256sum *.tar compose.option-a.yaml .env container-metadata.txt \
    container-mounts.json volume-metadata.json active-image.txt \
    host-config-sha256.txt > SHA256SUMS
  sha256sum --check SHA256SUMS
)

printf 'BACKUP_DIR=%s\n' "$BACKUP_DIR"
printf 'BACKUP_COMPLETE=verified-local-archives\n'
```

Expected: `docker stop` prints `nexus-mobile`; every `sha256sum --check` entry prints `OK`; the final two lines identify the timestamped directory. The trap starts the container if it was running at entry. After the shell exits, separately verify the container is running and healthy before ending the maintenance window.

`container-mounts.json` and `volume-metadata.json` are metadata only. The volume tar files include the Kite-auth volume and must be treated as secret-bearing. Keep the directory root-only; encrypt it using the approved key/process before off-host transfer. Verify checksums again at the encrypted off-host destination. Do not copy plaintext archives to an unapproved host.

The existing encrypted backup received on 2026-12-19 is preserved at
`D:\NexusBackups\Mission04\incoming\mission04-20261219T141347Z`. Its
`configuration.tar.gz.age` and `volumes.tar.gz.age` SHA-256 values were checked
against the saved `SHA256SUMS` manifest and both matched. A later isolated
local restore test decrypted and extracted both archives, then restored all
three volume trees into uniquely named temporary Docker volumes on the local
`desktop-linux` context. It verified exact content/path/UID/GID/mode matches
and cleaned up the temporary volumes and work directories. Do not overwrite or
delete the original backup.

The restore test found no Mission 04 database or Mission 04 Compose overlays.
The archived 2026 calendar was valid but had digest
`5c0354b79f7dd02065e7c11a8def807ed8994cd472b61d193237d8f9a8d146d7`, differing
from the current approved local calendar. The archived 2027 calendar matched
its expected digest but remains provisional. Neither archived calendar should
be substituted for the current approved deployment artifact. This was an
isolated workstation restore test, not a production-volume restore.

For regular online Mission 04 SQLite backups after the DB exists, the helper uses SQLite's online backup API, validates integrity/foreign keys, creates a self-contained DELETE-journal copy, and refuses to overwrite an existing destination. Example from a root shell, using a fresh `STAMP` and the already-created protected `$BACKUP_DIR`:

```sh
TMP_DB="/tmp/mission04-$STAMP.sqlite3"
docker exec --user 10001:10001 nexus-mobile python -c \
  "from app.mission04.database import Mission04Database; Mission04Database.backup_existing('/var/lib/nexus-mobile/analysis/runs/mission04/mission04.sqlite3', '$TMP_DB')"
docker cp "nexus-mobile:$TMP_DB" "$BACKUP_DIR/mission04-$STAMP.sqlite3"
chown root:root "$BACKUP_DIR/mission04-$STAMP.sqlite3"
chmod 0600 "$BACKUP_DIR/mission04-$STAMP.sqlite3"
sha256sum "$BACKUP_DIR/mission04-$STAMP.sqlite3"
docker exec --user 10001:10001 nexus-mobile rm -- "$TMP_DB"
```

This online helper procedure is not applicable before the Mission 04 database exists. The full-volume quiescent backup remains necessary for recovery of all existing volume data.

## 4. Isolated restore verification

This drill extracts only beneath a new `/var/tmp` directory. It does not create Docker volumes, mount a restored directory into the app, or write under `/var/lib/docker/volumes` or `/var/lib/nexus-mobile`.

```sh
sudo -i
set -euo pipefail
umask 077

BACKUP_DIR=/opt/nexus-mobile/backups/<UTC_TIMESTAMP>
RESTORE_ROOT="/var/tmp/nexus-mobile-restore-drill-<UTC_TIMESTAMP>"
test -d "$BACKUP_DIR"
test ! -e "$RESTORE_ROOT"
case "$RESTORE_ROOT" in
  /var/lib/docker/volumes/*|/var/lib/nexus-mobile/*)
    echo "Refusing non-isolated restore destination" >&2
    exit 1
    ;;
esac
(
  cd "$BACKUP_DIR"
  sha256sum --check SHA256SUMS
)
install -d -o root -g root -m 0700 "$RESTORE_ROOT"

for volume in \
  nexus-mobile-stage1-archives \
  nexus-mobile-kite-auth \
  nexus-mobile-analysis-runs
do
  install -d -o root -g root -m 0700 "$RESTORE_ROOT/$volume"
  tar --extract --file="$BACKUP_DIR/$volume.tar" \
    --directory="$RESTORE_ROOT/$volume" \
    --numeric-owner --same-owner --acls --xattrs
  tar --compare --file="$BACKUP_DIR/$volume.tar" \
    --directory="$RESTORE_ROOT/$volume"
done

if [ -f "$BACKUP_DIR/calendars.tar" ]; then
  install -d -o root -g root -m 0700 "$RESTORE_ROOT/host-files"
  tar --extract --file="$BACKUP_DIR/calendars.tar" \
    --directory="$RESTORE_ROOT/host-files" \
    --numeric-owner --same-owner --acls --xattrs
fi
```

Expected: checksum verification prints `OK`; each `tar --compare` exits `0` with no differences. The restored trees remain under `/var/tmp`, outside every production volume. Do not run `docker volume create` or extract any archive into a Docker volume during this drill.

Check SQLite files found in the isolated analysis-volume restore without printing database contents:

```sh
python3 - "$RESTORE_ROOT/nexus-mobile-analysis-runs" <<'PY'
import sqlite3
import sys
from pathlib import Path

root = Path(sys.argv[1])
files = sorted(
    path for path in root.rglob("*")
    if path.is_file() and path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
)
if not files:
    print("NO_SQLITE_FILES_FOUND")
for path in files:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        foreign_keys = list(connection.execute("PRAGMA foreign_key_check"))
    finally:
        connection.close()
    if integrity != ["ok"] or foreign_keys:
        raise SystemExit(f"INTEGRITY_FAILED: {path.name}")
    print(f"INTEGRITY_OK: {path.name}")
PY
```

If a Mission 04 DB backup exists after deployment, additionally test the application restore helper in a **network-isolated disposable container** with only the isolated drill directory mounted. Use the exact reviewed image that created the backup; mount no production volumes or secrets. The destination must be new/nonexistent because `restore_from` refuses overwrite:

```sh
MISSION04_IMAGE=nexus-mobile:mission04-<REVIEWED_SHA>
RESTORE_DB_DIR="$RESTORE_ROOT/mission04-helper-test"
install -d -o root -g root -m 0700 "$RESTORE_DB_DIR"
install -o root -g root -m 0600 \
  "$BACKUP_DIR/mission04-<UTC_TIMESTAMP>.sqlite3" \
  "$RESTORE_DB_DIR/source.sqlite3"
test ! -e "$RESTORE_DB_DIR/restored.sqlite3"

docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --mount "type=bind,src=$RESTORE_DB_DIR,dst=/restore,rw" \
  --user 0:0 --entrypoint python "$MISSION04_IMAGE" -c \
  "from app.mission04.database import Mission04Database; db=Mission04Database.restore_from('/restore/source.sqlite3','/restore/restored.sqlite3'); db.integrity_check(); print('RESTORE_INTEGRITY_OK schema='+str(db.schema_version()))"
```

Expected output starts `RESTORE_INTEGRITY_OK schema=`. This creates only `restored.sqlite3` beneath the isolated drill directory. Preserve the source backup unchanged and compare its checksum afterward.

## 5. Application rollback

Before any deployment, retain the exact approved pre-change Compose file, its required non-secret interpolation inputs, current container/image IDs, and all external volumes. Do not roll back `.env` or secret files blindly: the saved `.env` may contain sensitive values, and secret rollback must never reinstate exposed credentials.

The following is conditional: use it only after the saved Compose file is verified to match the actual pre-deployment service configuration and its image resolves to the recorded pre-deployment image ID. The historical container-creation hash discrepancy was not re-investigated per operator instruction; before a future mutating change, capture the active Compose file and current deployment inputs as the rollback baseline rather than infer the original file from Docker metadata.

```sh
sudo -i
set -euo pipefail
BACKUP_DIR=/opt/nexus-mobile/backups/<UTC_TIMESTAMP>
test -s "$BACKUP_DIR/compose.option-a.yaml"

# Preserve the currently deployed file before restoring the saved base.
cp -a /opt/nexus-mobile/compose.option-a.yaml \
  "/opt/nexus-mobile/compose.option-a.yaml.before-rollback.$(date -u +%Y%m%dT%H%M%SZ)"
cp -a "$BACKUP_DIR/compose.option-a.yaml" \
  /opt/nexus-mobile/compose.option-a.yaml

# Validate before recreation. Use only separately reviewed/approved env inputs.
docker compose --project-directory /opt/nexus-mobile \
  --project-name nexus-mobile \
  --file /opt/nexus-mobile/compose.option-a.yaml config --quiet

# Recreate only the app service; this does not remove named volumes.
docker compose --project-directory /opt/nexus-mobile \
  --project-name nexus-mobile \
  --file /opt/nexus-mobile/compose.option-a.yaml \
  up -d --no-deps nexus-mobile

docker compose --project-directory /opt/nexus-mobile \
  --project-name nexus-mobile \
  --file /opt/nexus-mobile/compose.option-a.yaml ps nexus-mobile
docker inspect --format '{{.State.Status}} {{.State.Health.Status}} {{.Image}}' nexus-mobile
```

Expected: Compose config exits `0`; the service is running/healthy and reports the approved prior image ID. If the saved file does not select that exact image/configuration, stop and use the separately reviewed rollback pair. Do not run `docker compose down`, `docker volume rm`, or remove any volume, image, archive, secret, or backup.

An application rollback is not automatically a database rollback. Preserve the Mission 04 database and all WAL/SHM sidecars. Do not restore or delete the database unless a separate incident procedure is approved, the app is stopped, the entire current database directory is preserved under a unique name, and the isolated restore has passed. No Mission 04 production database exists yet, so a production DB restore procedure has not been exercised.

## 6. Readiness gaps and stop conditions

- The encrypted archives passed the isolated workstation restore test, but no
  OCI backup or restore was performed. This does not prove production-volume
  ownership or permissions.
- The backup predates the Mission 04 database and Compose overlays; it cannot
  restore a Mission 04 production deployment or database that was not present
  in the archive.
- Before any future mutating change, preserve the current active Compose file,
  required environment references, container/image metadata, and persistent
  data as an explicit rollback pair. The historical hash discrepancy alone is
  not treated as evidence of a material runtime difference.
- Re-verify the prior image tag and immutable ID at the change window; historical image metadata alone is not rollback proof.
- Current Mission 04 database path is absent. Initialization now enforces POSIX
  directory/file modes `0700`/`0600`; verify ownership and effective modes on
  the production volume after first initialization.
- Back up the entire `analysis-runs` volume, not just the future Mission 04 DB. Existing data in that volume predates Mission 04 and must be preserved.
- Treat the Kite-auth volume archive as credential-bearing. The 2026-12-19 backup is age-encrypted; verify permissions and key availability without exposing the private key before any restore.
- Never restore a volume archive in-place as part of a drill. Production volume restoration requires a separately approved cutover plan and a new verified backup of the current production state.

**Result:** Procedure prepared for review only. No backup, restore, rollback, production connection, or file modification outside this runbook was performed.
