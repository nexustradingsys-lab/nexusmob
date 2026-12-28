"""One-time, fail-closed OCI calendar rollover for the approved 2027 artifact."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time as time_module
from zoneinfo import ZoneInfo


ROOT = Path("/opt/nexus-mobile")
CALENDARS = ROOT / "calendars"
CURRENT = CALENDARS / "nse_trading_calendar_2027.json"
APPROVED = CALENDARS / "mission04-2027-operator-confirmed.json"
PREVIOUS = CALENDARS / "nse_equity_derivatives_calendar_2026.json"
BACKUP = CALENDARS / "nse_trading_calendar_2027.provisional-before-cutover.json"
HASHES = {
    APPROVED: "c86f91a3639a41dd214b189126e126636f35e5788b318e3c74beb136d96f57cb",
    PREVIOUS: "393727cdf0c366edc68e570959eea931cfb9e472a2c6203a94f12d80b9f41c41",
    CURRENT: "722a9dd5db70bb53f1e5c7619e7f7a6e91069320e9798b36dbb3a9d8cc5f9b88",
}
OVERLAY_HASH = "f0adc3be995aeebdbf7e91b31988f0918a4277549ea9ee3a68eab943550ea477"
CONTAINERS = (
    "nexus-mobile",
    "nexus-mobile-mission04-paper-worker",
    "nexus-mobile-mission05-paper-worker",
)
SERVICES = ("nexus-mobile", "mission04-paper-worker", "mission05-paper-worker")
INSPECT = (
    '{{.Config.Image}}|{{.Image}}|{{.State.Status}}|'
    '{{index .Config.Labels "com.docker.compose.project.working_dir"}}|'
    '{{index .Config.Labels "com.docker.compose.project.config_files"}}'
)
LEDGER_CHECK = """
import sqlite3
for mission in ('04', '05'):
    path = f'/var/lib/nexus-mobile/analysis/runs/mission{mission}/mission{mission}.sqlite3'
    with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as db:
        unresolved = db.execute(
            "SELECT count(*) FROM paper_trades WHERE status NOT IN "
            "('CLOSED_TARGET','CLOSED_STOP_LOSS','CLOSED_SQUARE_OFF')"
        ).fetchone()[0]
        if unresolved:
            raise RuntimeError(f'Mission {mission} has unresolved legacy positions')
        if mission == '05':
            unresolved = db.execute(
                "SELECT count(*) FROM mission05_option_trades WHERE status != 'CLOSED'"
            ).fetchone()[0]
            if unresolved:
                raise RuntimeError('Mission 05 has unresolved option positions')
"""
RUNTIME_CHECK = """
import os
from datetime import date, datetime, timezone
from app.mission04.calendar import CalendarStatus, TradingCalendar
base = '/opt/nexus-mobile/data/mission04/'
current = base + 'mission04-2027-operator-confirmed.json'
previous = base + 'nse_equity_derivatives_calendar_2026.json'
assert os.getenv('MISSION04_CALENDAR_PATH') == current
assert os.getenv('MISSION04_PREVIOUS_CALENDAR_PATH') == previous
now = datetime.now(timezone.utc)
assert TradingCalendar.from_file(current).evaluate(date(2027, 1, 4), checked_at=now).status is CalendarStatus.OPEN
assert TradingCalendar.from_file(previous).evaluate(date(2026, 12, 31), checked_at=now).status is CalendarStatus.OPEN
"""
HEALTH_CHECK = """
import json
from urllib.request import urlopen
assert urlopen('http://127.0.0.1:8000/mobile', timeout=5).status == 200
for mission in ('04', '05'):
    with urlopen(f'http://127.0.0.1:8000/api/mission{mission}/status', timeout=5) as response:
        status = json.load(response)
    assert status['engine_status'].startswith('ACTIVE WORKER LEASE')
    assert status['calendar']['year_2027']['type'] == 'OPERATOR_CONFIRMED_NOT_NSE_VERIFIED'
"""
ALERT = """
from app.config import settings
from app.mission04.reminder import OperatorAlertContent
from app.mission04.telegram import TelegramReminderDelivery
TelegramReminderDelivery(
    bot_token=settings.telegram_bot_token, chat_id=settings.telegram_chat_id,
).emit(OperatorAlertContent(
    'Mission 04/05 calendar cutover failed or was unsafe. Check OCI service logs; manual action is required.'
))
"""


def _run(*args: str) -> str:
    result = subprocess.run(args, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{args[0]} command failed (exit {result.returncode})")
    return result.stdout.strip()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require_window(now: datetime) -> None:
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if local.date() != date(2027, 1, 1) or not time(0, 5) <= local.time() < time(9):
        raise RuntimeError("Cutover must run on 1 January 2027 between 00:05 and 09:00 IST.")


def _preflight(expected_image: str, expected_image_id: str, overlay: Path) -> list[str]:
    for path, digest in HASHES.items():
        if _digest(path) != digest:
            raise RuntimeError(f"Calendar hash mismatch: {path.name}")
    if BACKUP.exists() and _digest(BACKUP) != HASHES[CURRENT]:
        raise RuntimeError("Existing calendar rollback artifact differs.")
    if not overlay.is_file() or ROOT not in overlay.resolve().parents:
        raise RuntimeError("Calendar Compose override is unavailable.")
    if hashlib.sha256(overlay.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != OVERLAY_HASH:
        raise RuntimeError("Calendar Compose override has changed.")
    files = None
    for container in CONTAINERS:
        fields = _run("docker", "inspect", "--format", INSPECT, container).split("|")
        if (
            len(fields) != 5 or fields[0] != expected_image
            or fields[1] != expected_image_id or fields[2] != "running"
        ):
            raise RuntimeError(f"Unexpected image or state for {container}.")
        if fields[3] != str(ROOT):
            raise RuntimeError(f"Unexpected Compose directory for {container}.")
        config_files = fields[4].split(",")
        if any(not Path(item).is_file() or ROOT not in Path(item).resolve().parents for item in config_files):
            raise RuntimeError("Active Compose files are unavailable or outside the project.")
        if files is None:
            files = config_files
        elif files != config_files:
            raise RuntimeError("Container Compose configurations do not match.")
    if files is None:
        raise RuntimeError("No Compose services were inspected.")
    _run("docker", "exec", CONTAINERS[0], "python", "-c", LEDGER_CHECK)
    command = _compose(files, overlay)
    _run(*command, "config", "--quiet")
    return files


def _compose(files: list[str], overlay: Path | None = None) -> list[str]:
    command = ["docker", "compose", "--project-directory", str(ROOT), "-p", "nexus-mobile"]
    for file in files:
        command.extend(("-f", file))
    if overlay is not None:
        command.extend(("-f", str(overlay)))
    return command


def _atomic_copy(source: Path, destination: Path) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as target:
            temporary = Path(target.name)
            target.write(source.read_bytes())
            target.flush()
            os.fsync(target.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, destination)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _verify_runtime(expected_image: str, expected_image_id: str) -> None:
    for container in CONTAINERS:
        fields = _run("docker", "inspect", "--format", INSPECT, container).split("|")
        if (
            len(fields) != 5 or fields[0] != expected_image
            or fields[1] != expected_image_id or fields[2] != "running"
        ):
            raise RuntimeError(f"Unexpected post-cutover state for {container}.")
        _run("docker", "exec", container, "python", "-c", RUNTIME_CHECK)
    deadline = time_module.monotonic() + 180
    while True:
        try:
            _run("docker", "exec", CONTAINERS[0], "python", "-c", HEALTH_CHECK)
            return
        except RuntimeError:
            if time_module.monotonic() >= deadline:
                raise RuntimeError("Application health or worker leases did not recover.")
            time_module.sleep(5)


def _notify_failure() -> None:
    result = subprocess.run(
        ["docker", "exec", CONTAINERS[0], "python", "-c", ALERT],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    print("Failure alert delivered." if result.returncode == 0 else "Failure alert unavailable.", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected-image", required=True)
    parser.add_argument("--expected-image-id", required=True)
    parser.add_argument("--overlay", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    changed = False
    files = None
    try:
        if not args.check:
            _require_window(datetime.now(ZoneInfo("Asia/Kolkata")))
        files = _preflight(args.expected_image, args.expected_image_id, args.overlay)
        if args.check:
            print("Calendar cutover preflight passed; no changes made.")
            return 0
        if not BACKUP.exists():
            _atomic_copy(CURRENT, BACKUP)
        changed = True
        _atomic_copy(APPROVED, CURRENT)
        _run(*_compose(files, args.overlay), "up", "-d", "--no-deps", "--force-recreate", *SERVICES)
        _verify_runtime(args.expected_image, args.expected_image_id)
        print("Calendar cutover verified for the application and both workers.")
        return 0
    except Exception as exc:
        print(f"Calendar cutover failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        if changed and files is not None:
            try:
                _atomic_copy(BACKUP, CURRENT)
                _run(*_compose(files), "up", "-d", "--no-deps", "--force-recreate", *SERVICES)
                print("Restored the prior calendar and Compose configuration.", file=sys.stderr)
            except Exception as rollback_exc:
                print(f"Calendar rollback failed: {type(rollback_exc).__name__}", file=sys.stderr)
        if not args.check:
            try:
                _notify_failure()
            except OSError:
                print("Failure alert unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
