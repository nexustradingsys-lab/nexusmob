from datetime import datetime
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

import pytest

from deploy import mission04_calendar_cutover_2027 as cutover


IST = ZoneInfo("Asia/Kolkata")


def test_cutover_only_runs_in_the_approved_window():
    cutover._require_window(datetime(2027, 1, 1, 0, 5, tzinfo=IST))
    for now in (
        datetime(2026, 12, 31, 23, 59, tzinfo=IST),
        datetime(2027, 1, 1, 0, 4, tzinfo=IST),
        datetime(2027, 1, 1, 9, 0, tzinfo=IST),
        datetime(2027, 1, 2, 0, 5, tzinfo=IST),
    ):
        with pytest.raises(RuntimeError, match="Cutover must run"):
            cutover._require_window(now)


def test_cutover_check_does_not_change_files_or_notify(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("test", encoding="utf-8")
    monkeypatch.setattr(cutover, "_preflight", lambda *args: ["original.yaml"])
    monkeypatch.setattr(cutover, "_atomic_copy", lambda *args: pytest.fail("unexpected write"))
    monkeypatch.setattr(cutover, "_notify_failure", lambda: pytest.fail("unexpected notification"))
    monkeypatch.setattr(sys, "argv", [
        "cutover", "--expected-image", "image", "--expected-image-id", "sha256:test",
        "--overlay", str(overlay), "--check",
    ])
    assert cutover.main() == 0


def test_preflight_stops_before_compose_when_ledger_is_unresolved(tmp_path, monkeypatch):
    calendar = tmp_path / "calendar.json"
    calendar.write_text("calendar", encoding="utf-8")
    overlay = tmp_path / "overlay.yaml"
    overlay.write_bytes(Path("deploy/compose.calendar-2027.override.yaml").read_bytes())
    config = tmp_path / "compose.yaml"
    config.write_text("services: {}", encoding="utf-8")
    monkeypatch.setattr(cutover, "ROOT", tmp_path)
    monkeypatch.setattr(cutover, "HASHES", {calendar: cutover._digest(calendar)})
    monkeypatch.setattr(cutover, "BACKUP", tmp_path / "backup.json")
    commands = []

    def run(*command):
        commands.append(command)
        if command[1] == "inspect":
            return f"image|sha256:test|running|{tmp_path}|{config}"
        if command[1] == "exec":
            raise RuntimeError("unresolved position")
        pytest.fail("Compose must not run with an unresolved position")

    monkeypatch.setattr(cutover, "_run", run)
    with pytest.raises(RuntimeError, match="unresolved position"):
        cutover._preflight("image", "sha256:test", overlay)
    assert commands[-1][1] == "exec"


def test_ledger_check_accepts_closed_trades_and_rejects_open_options(tmp_path):
    for mission in ("04", "05"):
        folder = tmp_path / f"mission{mission}"
        folder.mkdir()
        with sqlite3.connect(folder / f"mission{mission}.sqlite3") as db:
            db.execute("CREATE TABLE paper_trades (status TEXT NOT NULL)")
            db.execute("INSERT INTO paper_trades VALUES ('CLOSED_TARGET')")
            if mission == "05":
                db.execute("CREATE TABLE mission05_option_trades (status TEXT NOT NULL)")
                db.execute("INSERT INTO mission05_option_trades VALUES ('CLOSED')")
    script = cutover.LEDGER_CHECK.replace(
        "/var/lib/nexus-mobile/analysis/runs", tmp_path.as_posix()
    )
    exec(script, {})
    with sqlite3.connect(tmp_path / "mission05" / "mission05.sqlite3") as db:
        db.execute("INSERT INTO mission05_option_trades VALUES ('RECOVERY_REQUIRED')")
    with pytest.raises(RuntimeError, match="unresolved option positions"):
        exec(script, {})


def test_failed_rollover_restores_calendar_and_compose(tmp_path, monkeypatch):
    current = tmp_path / "current.json"
    approved = tmp_path / "approved.json"
    backup = tmp_path / "backup.json"
    overlay = tmp_path / "overlay.yaml"
    current.write_text("old", encoding="utf-8")
    approved.write_text("approved", encoding="utf-8")
    overlay.write_text("test", encoding="utf-8")
    monkeypatch.setattr(cutover, "CURRENT", current)
    monkeypatch.setattr(cutover, "APPROVED", approved)
    monkeypatch.setattr(cutover, "BACKUP", backup)
    monkeypatch.setattr(cutover, "_require_window", lambda now: None)
    monkeypatch.setattr(cutover, "_preflight", lambda *args: ["original.yaml"])
    commands = []

    def run(*command):
        commands.append(command)
        if str(overlay) in command:
            raise RuntimeError("simulated deployment failure")
        return ""

    alerts = []
    monkeypatch.setattr(cutover, "_run", run)
    monkeypatch.setattr(cutover, "_notify_failure", lambda: alerts.append(True))
    monkeypatch.setattr(sys, "argv", [
        "cutover", "--expected-image", "image", "--expected-image-id", "sha256:test",
        "--overlay", str(overlay),
    ])

    assert cutover.main() == 1
    assert current.read_text(encoding="utf-8") == "old"
    assert backup.read_text(encoding="utf-8") == "old"
    assert len(commands) == 2
    assert str(overlay) not in commands[-1]
    assert alerts == [True]
