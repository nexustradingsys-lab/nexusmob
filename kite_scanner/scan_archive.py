import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from .config import BUCKETS, OUTPUT_DIR


SIGNAL_COLUMNS = [
    "run_id",
    "scan_date",
    "symbol",
    "bucket",
    "downtrend_candles",
    "fall_pct",
    "signal_date",
    "ha_open",
    "ha_close",
    "dwma",
    "pct_above_ma",
]
NEAR_MISS_COLUMNS = [
    "run_id",
    "scan_date",
    "symbol",
    "company_name",
    "downtrend_candles",
    "fall_pct",
    "signal_date",
    "ha_open",
    "ha_close",
    "dwma",
    "pct_above_ma",
]
SESSION_COLUMNS = [
    "run_id",
    "scan_date",
    "total_universe",
    "successfully_scanned",
    "failed_stocks",
    "total_signals",
    "short_7_9_count",
    "medium_10_15_count",
    "long_16_plus_count",
    "near_miss_count",
]
FAILURE_COLUMNS = ["Symbol", "Failure reason"]
NEAR_REPORT_COLUMNS = [
    "scan_date",
    "symbol",
    "company_name",
    "downtrend_candles",
    "fall_pct",
    "signal_date",
    "ha_open",
    "ha_close",
    "dwma",
    "pct_above_ma",
    "body_cross",
]
RESULT_REPORT_COLUMNS = [
    "Symbol",
    "Bucket",
    "Downtrend candles",
    "Fall percentage",
    "Signal date",
    "HA Open",
    "HA Close",
    "DWMA",
    "Percentage above MA",
    "Body crossover",
]
TIMEZONE = ZoneInfo("Asia/Kolkata")


def _atomic_csv(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            suffix=".tmp",
            prefix=f".{path.name}.",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
        frame.to_csv(temporary_path, index=False)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _atomic_json(payload: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".tmp",
            prefix=f".{path.name}.",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _report_frames(
    results: list[dict],
    near_misses: list[dict],
    failures: list[dict],
    scan_date: str,
) -> dict[str, pd.DataFrame]:
    result_frame = pd.DataFrame(results)
    frames: dict[str, pd.DataFrame] = {}
    for bucket_name in BUCKETS:
        selected = (
            result_frame[result_frame["Bucket"] == bucket_name].copy()
            if not result_frame.empty
            else pd.DataFrame(columns=RESULT_REPORT_COLUMNS)
        )
        for column in RESULT_REPORT_COLUMNS:
            if column not in selected.columns:
                selected[column] = pd.NA
        if not selected.empty:
            selected = selected.sort_values("Fall percentage", ascending=False)
        frames[f"scan_results_{bucket_name}.csv"] = selected[RESULT_REPORT_COLUMNS]

    near_rows = [
        {
            "scan_date": scan_date,
            "symbol": item["Symbol"],
            "company_name": item.get("Company Name") or item["Symbol"],
            "downtrend_candles": item["Downtrend candles"],
            "fall_pct": item["Fall percentage"],
            "signal_date": item["Signal date"],
            "ha_open": item["HA Open"],
            "ha_close": item["HA Close"],
            "dwma": item["DWMA"],
            "pct_above_ma": item["Percentage above MA"],
            "body_cross": item["Body crossover"],
        }
        for item in near_misses
    ]
    near_frame = pd.DataFrame(near_rows, columns=NEAR_REPORT_COLUMNS)
    if not near_frame.empty:
        near_frame = near_frame.sort_values(
            ["downtrend_candles", "fall_pct"],
            ascending=[False, False],
        )
    frames["scan_near_misses.csv"] = near_frame

    failure_frame = pd.DataFrame(failures)
    for column in FAILURE_COLUMNS:
        if column not in failure_frame.columns:
            failure_frame[column] = pd.NA
    frames["scan_failures.csv"] = failure_frame[FAILURE_COLUMNS]
    return frames


def _read_history(path: Path, columns: list[str]) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=columns)
    frame = pd.read_csv(path)
    for column in columns:
        if column not in frame.columns:
            frame[column] = pd.NA
    return frame[columns]


def _concat_archive_rows(existing: pd.DataFrame, new_rows: pd.DataFrame) -> pd.DataFrame:
    if existing.empty:
        combined = new_rows.copy()
        for column in combined.columns:
            dtype = combined[column].dtype
            if pd.api.types.is_integer_dtype(dtype) or pd.api.types.is_bool_dtype(dtype):
                combined[column] = combined[column].astype(object)
        return combined
    if new_rows.empty:
        return existing.copy()

    left = existing.copy()
    right = new_rows.copy()
    preserve_object = []
    for column in left.columns.intersection(right.columns):
        left_all_na = left[column].isna().all()
        right_all_na = right[column].isna().all()
        if left_all_na and not right_all_na:
            if left[column].dtype == object and (
                pd.api.types.is_integer_dtype(right[column].dtype)
                or pd.api.types.is_bool_dtype(right[column].dtype)
            ):
                preserve_object.append(column)
            left = left.drop(columns=column)
        elif right_all_na and not left_all_na:
            if right[column].dtype == object and (
                pd.api.types.is_integer_dtype(left[column].dtype)
                or pd.api.types.is_bool_dtype(left[column].dtype)
            ):
                preserve_object.append(column)
            right = right.drop(columns=column)
    combined = pd.concat([left, right], ignore_index=True)
    for column in preserve_object:
        combined[column] = combined[column].astype(object)
    return combined


def _analytics_rows(
    run_id: str,
    scan_date: str,
    results: list[dict],
    near_misses: list[dict],
    summary: dict[str, Any],
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    signals = pd.DataFrame(
        [
            {
                "run_id": run_id,
                "scan_date": scan_date,
                "symbol": row["Symbol"],
                "bucket": row["Bucket"],
                "downtrend_candles": row["Downtrend candles"],
                "fall_pct": row["Fall percentage"],
                "signal_date": row["Signal date"],
                "ha_open": row["HA Open"],
                "ha_close": row["HA Close"],
                "dwma": row["DWMA"],
                "pct_above_ma": row["Percentage above MA"],
            }
            for row in results
        ],
        columns=SIGNAL_COLUMNS,
    ).drop_duplicates(["run_id", "symbol"], keep="first")
    near = pd.DataFrame(
        [
            {
                "run_id": run_id,
                "scan_date": scan_date,
                "symbol": row["Symbol"],
                "company_name": row.get("Company Name") or row["Symbol"],
                "downtrend_candles": row["Downtrend candles"],
                "fall_pct": row["Fall percentage"],
                "signal_date": row["Signal date"],
                "ha_open": row["HA Open"],
                "ha_close": row["HA Close"],
                "dwma": row["DWMA"],
                "pct_above_ma": row["Percentage above MA"],
            }
            for row in near_misses
        ],
        columns=NEAR_MISS_COLUMNS,
    ).drop_duplicates(["run_id", "symbol"], keep="first")
    sessions = pd.DataFrame(
        [
            {
                "run_id": run_id,
                "scan_date": scan_date,
                "total_universe": summary["total_universe"],
                "successfully_scanned": summary["successfully_scanned"],
                "failed_stocks": summary["failed_stocks"],
                "total_signals": summary["total_signals"],
                "short_7_9_count": summary["short_7_9_count"],
                "medium_10_15_count": summary["medium_10_15_count"],
                "long_16_plus_count": summary["long_16_plus_count"],
                "near_miss_count": summary["near_miss_count"],
            }
        ],
        columns=SESSION_COLUMNS,
    )
    return signals, near, sessions


def _append_analytics(
    analytics_dir: Path,
    run_id: str,
    signal_rows: pd.DataFrame,
    near_rows: pd.DataFrame,
    session_rows: pd.DataFrame,
) -> None:
    analytics_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "signals": analytics_dir / "signal_history.csv",
        "near": analytics_dir / "near_miss_history.csv",
        "sessions": analytics_dir / "session_history.csv",
    }
    existing_sessions = _read_history(paths["sessions"], SESSION_COLUMNS)
    if existing_sessions["run_id"].astype(str).eq(run_id).any():
        return

    frames = {
        "signals": _read_history(paths["signals"], SIGNAL_COLUMNS),
        "near": _read_history(paths["near"], NEAR_MISS_COLUMNS),
        "sessions": existing_sessions,
    }
    rows = {
        "signals": signal_rows,
        "near": near_rows,
        "sessions": session_rows,
    }
    columns = {
        "signals": SIGNAL_COLUMNS,
        "near": NEAR_MISS_COLUMNS,
        "sessions": SESSION_COLUMNS,
    }
    for key in frames:
        combined = _concat_archive_rows(frames[key], rows[key])
        combined = combined.drop_duplicates(
            subset=["run_id", "symbol"] if key != "sessions" else ["run_id"],
            keep="first",
        )
        _atomic_csv(combined[columns[key]], paths[key])


def archive_completed_scan(
    results: list[dict],
    near_misses: list[dict],
    failures: list[dict],
    total_universe: int,
    scan_started_at: datetime,
    data_start_date: str | None,
    data_end_date: str | None,
    output_dir: Path = OUTPUT_DIR,
) -> dict[str, Any]:
    completed_at = datetime.now(TIMEZONE)
    scan_date = completed_at.date().isoformat()
    day_dir = output_dir / "history" / scan_date
    day_dir.mkdir(parents=True, exist_ok=True)
    existing_run_numbers = [
        int(path.name.removeprefix("run_"))
        for path in day_dir.glob("run_*")
        if path.is_dir() and path.name.removeprefix("run_").isdigit()
    ]
    next_number = max(existing_run_numbers, default=0) + 1

    bucket_counts = {
        bucket_name: sum(1 for row in results if row["Bucket"] == bucket_name)
        for bucket_name in BUCKETS
    }
    run_id = f"{scan_date}_run_{next_number:03d}"
    summary: dict[str, Any] = {
        "run_id": run_id,
        "scan_date": scan_date,
        "scan_started_at": scan_started_at.astimezone(TIMEZONE).isoformat(),
        "scan_completed_at": completed_at.isoformat(),
        "total_universe": total_universe,
        "successfully_scanned": total_universe - len(failures),
        "failed_stocks": len(failures),
        "total_signals": len(results),
        "short_7_9_count": bucket_counts["short_7_9"],
        "medium_10_15_count": bucket_counts["medium_10_15"],
        "long_16_plus_count": bucket_counts["long_16_plus"],
        "near_miss_count": len(near_misses),
        "data_start_date": data_start_date,
        "data_end_date": data_end_date,
    }
    frames = _report_frames(results, near_misses, failures, scan_date)

    with tempfile.TemporaryDirectory(prefix=".scan-run-", dir=day_dir) as temporary:
        stage_dir = Path(temporary)
        for name, frame in frames.items():
            _atomic_csv(frame, stage_dir / name)
        _atomic_json(summary, stage_dir / "scan_summary.json")

        while True:
            run_id = f"{scan_date}_run_{next_number:03d}"
            archive_dir = day_dir / f"run_{next_number:03d}"
            if archive_dir.exists():
                next_number += 1
                continue
            summary["run_id"] = run_id
            _atomic_json(summary, stage_dir / "scan_summary.json")
            try:
                os.rename(stage_dir, archive_dir)
                break
            except FileExistsError:
                next_number += 1

    latest_dir = output_dir / "latest"
    for name, frame in frames.items():
        _atomic_csv(frame, latest_dir / name)
        # Retain the original scanner's output paths for existing workflows.
        _atomic_csv(frame, output_dir / name)
    _atomic_json(summary, latest_dir / "scan_summary.json")
    _atomic_json({"run_id": run_id, "archive": str(archive_dir)}, latest_dir / "latest_run.json")

    signal_rows, near_rows, session_rows = _analytics_rows(
        run_id,
        scan_date,
        results,
        near_misses,
        summary,
    )
    _append_analytics(
        output_dir / "analytics",
        run_id,
        signal_rows,
        near_rows,
        session_rows,
    )
    return summary
