from __future__ import annotations

import csv
import json
from pathlib import Path

from app.intraday_scanner.migration import prepare_archive_migration
from app.intraday_scanner.settings import ScannerPaths


def _source_tree(root: Path) -> None:
    daily = root / "output" / "history" / "2026-11-20" / "run_001"
    intraday = root / "output" / "intraday" / "history" / "2026-11-20" / "run_004"
    analytics = root / "output" / "analytics"
    intra_analytics = root / "output" / "intraday" / "analytics"
    for directory in (daily, intraday, analytics, intra_analytics):
        directory.mkdir(parents=True)
    (daily / "scan_summary.json").write_text(json.dumps({
        "run_id": "2026-11-20_run_001",
        "scan_date": "2026-11-20",
        "scan_started_at": "2026-11-20T06:58:45.955172+05:30",
    }), encoding="utf-8")
    (daily / "scan_near_misses.csv").write_text(
        "scan_date,symbol,company_name\n2026-11-20,AAA,Alpha\n",
        encoding="utf-8",
    )
    (intraday / "intraday_scan_summary.json").write_text(json.dumps({
        "run_id": "2026-11-20_run_004",
        "scan_date": "2026-11-20",
    }), encoding="utf-8")
    (intraday / "intraday_signals.csv").write_text(
        "run_id,symbol,setup_candle_time,setup_ha_high,confirmation_candle_time,confirmation_ha_close\n"
        "2026-11-20_run_004,AAA,2026-11-20T09:30:00+05:30,102.2,2026-11-20T09:45:00+05:30,103.4\n",
        encoding="utf-8",
    )
    (analytics / "near_miss_history.csv").write_text(
        "run_id,scan_date,symbol\n2026-11-20_run_001,2026-11-20,AAA\n",
        encoding="utf-8",
    )
    (intra_analytics / "intraday_signal_history.csv").write_text(
        "run_id,symbol\n2026-11-20_run_004,AAA\n",
        encoding="utf-8",
    )
    (root / "output" / "scan_diagnostics.csv").write_text(
        "symbol,total_candles\nAAA,50\n",
        encoding="utf-8",
    )


def test_migration_dry_run_does_not_write_and_accounts_for_all_archive_types(tmp_path):
    source = tmp_path / "standalone"
    _source_tree(source)
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})

    report = prepare_archive_migration(source, paths)

    assert report["mode"] == "dry_run"
    assert report["source_count"] == 7
    assert report["planned_count"] == 7
    assert report["copied_count"] == 0
    assert report["error_count"] == 0
    assert report["duplicate_run_ids"] == {"daily": {}, "intraday": {}}
    assert not (paths.daily_archives / "legacy").exists()
    assert not (paths.intraday_archives / "legacy").exists()


def test_migration_is_idempotent_preserves_run_ids_and_candle_values(tmp_path):
    source = tmp_path / "standalone"
    _source_tree(source)
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})

    first = prepare_archive_migration(source, paths, apply=True)
    second = prepare_archive_migration(source, paths, apply=True)

    assert first["copied_count"] == 7
    assert first["error_count"] == 0
    assert second["copied_count"] == 0
    assert second["skipped_count"] == 7
    imported = (
        paths.intraday_archives / "legacy" / "history" / "2026-11-20" / "run_004"
        / "intraday_signals.csv"
    )
    with imported.open(encoding="utf-8", newline="") as file:
        row = next(csv.DictReader(file))
    assert row["run_id"] == "2026-11-20_run_004"
    assert row["setup_candle_time"] == "2026-11-20T09:30:00+05:30"
    assert row["confirmation_ha_close"] == "103.4"
    assert second["destination_count_after"] == 7


def test_migration_reports_duplicate_run_ids_and_never_overwrites_conflicts(tmp_path):
    source = tmp_path / "standalone"
    _source_tree(source)
    duplicate = source / "output" / "history" / "2026-11-20" / "run_002"
    duplicate.mkdir(parents=True)
    (duplicate / "scan_summary.json").write_text(
        '{"run_id":"2026-11-20_run_001","scan_date":"2026-11-20"}',
        encoding="utf-8",
    )
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    conflict = (
        paths.daily_archives / "legacy" / "history" / "2026-11-20" / "run_001"
        / "scan_summary.json"
    )
    conflict.parent.mkdir(parents=True)
    conflict.write_text('{"existing":"preserve"}', encoding="utf-8")
    prior_duplicate = (
        paths.daily_archives / "legacy" / "history" / "2026-11-20" / "run_009"
        / "scan_summary.json"
    )
    prior_duplicate.parent.mkdir(parents=True)
    prior_duplicate.write_text(
        '{"run_id":"2026-11-20_run_001","scan_date":"2026-11-20"}',
        encoding="utf-8",
    )

    report = prepare_archive_migration(source, paths, apply=True)

    assert len(report["duplicate_run_ids"]["daily"]["2026-11-20_run_001"]) == 3
    assert report["error_count"] == 1
    assert conflict.read_text(encoding="utf-8") == '{"existing":"preserve"}'
    assert prior_duplicate.read_text(encoding="utf-8").startswith('{"run_id"')
