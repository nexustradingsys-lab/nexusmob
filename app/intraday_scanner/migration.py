from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from app.config import settings

from .settings import ScannerPaths


_DAILY_SOURCE_MAP = (
    (Path("history"), Path("history")),
    (Path("analytics"), Path("analytics")),
    (Path("scan_diagnostics.csv"), Path("diagnostics/scan_diagnostics.csv")),
)
_INTRADAY_SOURCE_MAP = (
    (Path("intraday/history"), Path("history")),
    (Path("intraday/analytics"), Path("analytics")),
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _files_under(root: Path, relative: Path) -> list[Path]:
    source = root / relative
    if source.is_symlink() or not source.exists():
        return []
    if source.is_file():
        return [source]
    return sorted(path for path in source.rglob("*") if path.is_file() and not path.is_symlink())


def _run_identifiers(
    files: list[Path],
    destination_paths: dict[Path, Path] | None = None,
) -> dict[str, list[str]]:
    run_summaries: dict[str, list[str]] = {}
    summary_names = {"scan_summary.json", "intraday_scan_summary.json"}
    for path in files:
        if path.name not in summary_names:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        run_id = record.get("run_id") if isinstance(record, dict) else None
        if isinstance(run_id, str) and run_id:
            target = (destination_paths or {}).get(path, path)
            run_summaries.setdefault(run_id, []).append(str(target))
    return {
        run_id: sorted(set(run_paths))
        for run_id, run_paths in run_summaries.items()
        if len(set(run_paths)) > 1
    }


def _excluded_snapshots(source_root: Path) -> list[Path]:
    output = source_root / "output"
    snapshots = []
    for root in (output / "latest", output / "intraday" / "latest"):
        if root.is_dir() and not root.is_symlink():
            snapshots.extend(
                path for path in root.rglob("*")
                if path.is_file() and not path.is_symlink()
            )
    if output.is_dir() and not output.is_symlink():
        snapshots.extend(
            path for path in output.iterdir()
            if path.is_file() and (
                path.name in {"scan_summary.json", "scan_failures.csv", "scan_near_misses.csv"}
                or path.name.startswith("scan_results_")
            )
        )
    return sorted(set(snapshots))


def prepare_archive_migration(
    source_root: Path,
    paths: ScannerPaths,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Audit or idempotently import standalone archives without replacing files."""
    source_root = source_root.resolve()
    mappings = [
        (source_root / "output", paths.daily_archives / "legacy", _DAILY_SOURCE_MAP),
        (source_root / "output", paths.intraday_archives / "legacy", _INTRADAY_SOURCE_MAP),
    ]
    planned: list[tuple[Path, Path, str]] = []
    missing_sources: list[str] = []
    all_source_files: list[Path] = []

    for source_base, destination_base, mapping in mappings:
        for source_relative, destination_relative in mapping:
            source = source_base / source_relative
            found = _files_under(source_base, source_relative)
            if not found:
                missing_sources.append(str(source))
            for source_file in found:
                relative_file = source_file.relative_to(source)
                destination = destination_base / destination_relative / relative_file
                category = "intraday" if source_relative.parts[:1] == ("intraday",) else "daily"
                planned.append((source_file, destination, category))
                all_source_files.append(source_file)

    legacy_roots = (
        paths.daily_archives / "legacy",
        paths.intraday_archives / "legacy",
    )
    daily_files = [source for source, _, category in planned if category == "daily"]
    intraday_files = [source for source, _, category in planned if category == "intraday"]
    destination_paths = {source: destination for source, destination, _ in planned}
    existing_files = [
        path for root in legacy_roots if root.exists()
        for path in root.rglob("*") if path.is_file() and not path.is_symlink()
    ]
    daily_existing = [
        path for path in existing_files if path.is_relative_to(legacy_roots[0])
    ]
    intraday_existing = [
        path for path in existing_files if path.is_relative_to(legacy_roots[1])
    ]
    duplicate_runs = {
        "daily": _run_identifiers(
            daily_files + daily_existing,
            destination_paths,
        ),
        "intraday": _run_identifiers(
            intraday_files + intraday_existing,
            destination_paths,
        ),
    }
    destination_count_before = sum(
        1 for root in legacy_roots if root.exists()
        for file in root.rglob("*") if file.is_file() and not file.is_symlink()
    )
    actions: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    skipped_records = [
        {"source": str(snapshot), "reason": "latest_snapshot_excluded_from_history_import"}
        for snapshot in _excluded_snapshots(source_root)
    ]
    for source, destination, category in planned:
        item = {
            "category": category,
            "source": str(source),
            "destination": str(destination),
        }
        try:
            if destination.is_symlink():
                raise OSError("Destination is a symbolic link.")
            if destination.exists():
                if destination.is_file() and _sha256(source) == _sha256(destination):
                    item["action"] = "skip_identical"
                    skipped_records.append({
                        "source": str(source),
                        "reason": "already_imported_identical",
                    })
                else:
                    item["action"] = "conflict"
                    errors.append({**item, "reason": "Destination exists with different content."})
                actions.append(item)
                continue
            item["action"] = "copy" if apply else "would_copy"
            if apply:
                destination.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=f".{destination.name}.migration-",
                    dir=destination.parent,
                )
                os.close(descriptor)
                try:
                    shutil.copy2(source, temporary_name)
                    os.link(temporary_name, destination)
                finally:
                    if os.path.exists(temporary_name):
                        os.unlink(temporary_name)
            actions.append(item)
        except OSError as exc:
            item["action"] = "error"
            errors.append({**item, "reason": type(exc).__name__})
            actions.append(item)

    destination_count_actual = sum(
        1 for root in legacy_roots if root.exists()
        for file in root.rglob("*") if file.is_file() and not file.is_symlink()
    )
    destination_count_after = destination_count_actual if apply else (
        destination_count_before + sum(
            action["action"] == "would_copy" for action in actions
        )
    )

    return {
        "mode": "apply" if apply else "dry_run",
        "source_root": str(source_root),
        "source_count": len(all_source_files),
        "destination_count_before": destination_count_before,
        "destination_count_after": destination_count_after,
        "planned_count": sum(action["action"] == "would_copy" for action in actions),
        "copied_count": sum(action["action"] == "copy" for action in actions),
        "skipped_count": len(skipped_records),
        "skipped_records": skipped_records,
        "duplicate_run_ids": duplicate_runs,
        "missing_sources": missing_sources,
        "error_count": len(errors),
        "errors": errors,
        "actions": actions,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit/import standalone Kite scanner archives.")
    parser.add_argument("--source", type=Path, required=True, help="Standalone kite-scanner checkout.")
    parser.add_argument(
        "--analysis-runs",
        type=Path,
        default=settings.analysis_runs_path,
        help="Persistent ANALYSIS_RUNS_PATH destination.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Copy only missing files; existing files are never overwritten.",
    )
    args = parser.parse_args()
    report = prepare_archive_migration(
        args.source,
        ScannerPaths.from_env(args.analysis_runs),
        apply=args.apply,
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
