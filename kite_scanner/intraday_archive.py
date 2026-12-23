import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from .intraday_config import INTRADAY_OUTPUT_DIR


SIGNAL_COLUMNS = [
    "scan_date", "symbol", "company_name", "candle_time",
    "ha_open", "ha_close", "dwma", "pct_above_ma", "body_cross",
    "setup_candle_date", "setup_candle_time", "setup_ha_open", "setup_ha_high",
    "setup_ha_low", "setup_ha_close", "setup_dwma",
    "confirmation_candle_date", "confirmation_candle_time",
    "confirmation_ha_open", "confirmation_ha_high", "confirmation_ha_low",
    "confirmation_ha_close", "confirmation_dwma",
    "confirmation_minus_setup_high_points", "confirmation_minus_setup_high_pct",
    "direction", "breakout_points", "breakout_pct", "confirmation_basis",
    "confirmation_minus_setup_low_points", "confirmation_minus_setup_low_pct",
]
SUMMARY_COLUMNS = [
    "scan_date", "symbol", "company_name", "total_signal_candles",
    "first_signal_time", "latest_signal_time", "latest_ha_open", "latest_ha_high",
    "latest_ha_low", "latest_ha_close", "latest_dwma", "latest_pct_above_ma",
    "setup_candle_date", "setup_candle_time", "setup_ha_open", "setup_ha_high",
    "setup_ha_low", "setup_ha_close", "setup_dwma",
    "confirmation_candle_date", "confirmation_candle_time",
    "confirmation_ha_open", "confirmation_ha_high", "confirmation_ha_low",
    "confirmation_ha_close", "confirmation_dwma",
    "confirmation_minus_setup_high_points", "confirmation_minus_setup_high_pct",
    "direction", "breakout_points", "breakout_pct", "confirmation_basis",
    "confirmation_minus_setup_low_points", "confirmation_minus_setup_low_pct",
    "long_signal_candles", "short_signal_candles",
]
FAILURE_COLUMNS = ["symbol", "failure_reason"]
SIGNAL_HISTORY_COLUMNS = [
    "run_id", "scan_date", "symbol", "company_name", "candle_time",
    "ha_open", "ha_close", "dwma", "pct_above_ma",
    "setup_candle_date", "setup_candle_time", "setup_ha_open",
    "setup_ha_high", "setup_ha_low", "setup_ha_close", "setup_dwma",
    "confirmation_candle_date", "confirmation_candle_time",
    "confirmation_ha_open", "confirmation_ha_high", "confirmation_ha_low",
    "confirmation_ha_close", "confirmation_dwma",
    "confirmation_minus_setup_high_points", "confirmation_minus_setup_high_pct",
    "direction", "breakout_points", "breakout_pct", "confirmation_basis",
    "confirmation_minus_setup_low_points", "confirmation_minus_setup_low_pct",
]
SESSION_HISTORY_COLUMNS = [
    "run_id", "scan_date", "scan_time", "total_universe",
    "successfully_scanned", "failed_stocks", "insufficient_history",
    "unique_signal_stocks", "total_signal_candles", "latest_completed_candle",
    "long_signal_stocks", "short_signal_stocks",
    "long_signal_candles", "short_signal_candles",
]
TZ = ZoneInfo("Asia/Kolkata")


def empty_frame(columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(columns=columns)


def atomic_csv(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", suffix=".tmp",
        prefix=f".{path.name}.", dir=path.parent, delete=False,
    ) as handle:
        temp = Path(handle.name)
    try:
        frame.to_csv(temp, index=False)
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def atomic_json(payload: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".tmp",
        prefix=f".{path.name}.", dir=path.parent, delete=False,
    ) as handle:
        temp = Path(handle.name)
        json.dump(payload, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def read_or_empty(path: Path, columns: list[str]) -> pd.DataFrame:
    if not path.exists():
        return empty_frame(columns)
    frame = pd.read_csv(path)
    for column in columns:
        if column not in frame.columns:
            frame[column] = pd.NA
    if "direction" in columns:
        frame = normalize_legacy_directions(frame)
    return frame[columns]


def normalize_legacy_directions(frame: pd.DataFrame) -> pd.DataFrame:
    """Mark directionless archive rows LONG only when their Long rule is verifiable."""
    normalized = frame.copy()
    if "direction" not in normalized:
        normalized["direction"] = pd.NA
    if normalized.empty:
        return normalized
    required = {
        "setup_ha_open",
        "setup_dwma",
        "setup_ha_close",
        "setup_ha_high",
        "confirmation_ha_close",
        "setup_candle_time",
        "confirmation_candle_time",
    }
    if not required.issubset(normalized.columns):
        return normalized
    setup_open = pd.to_numeric(normalized["setup_ha_open"], errors="coerce")
    setup_ma = pd.to_numeric(normalized["setup_dwma"], errors="coerce")
    setup_close = pd.to_numeric(normalized["setup_ha_close"], errors="coerce")
    setup_high = pd.to_numeric(normalized["setup_ha_high"], errors="coerce")
    confirmation_close = pd.to_numeric(
        normalized["confirmation_ha_close"],
        errors="coerce",
    )
    setup_time = pd.to_datetime(normalized["setup_candle_time"], errors="coerce", utc=True)
    confirmation_time = pd.to_datetime(
        normalized["confirmation_candle_time"],
        errors="coerce",
        utc=True,
    )
    valid_long = (
        (setup_open < setup_ma)
        & (setup_close > setup_ma)
        & (confirmation_close > setup_high)
        & ((confirmation_time - setup_time) == pd.Timedelta(minutes=15))
        & (confirmation_time.dt.date == setup_time.dt.date)
    )
    missing_direction = normalized["direction"].isna() | normalized["direction"].eq("")
    normalized.loc[missing_direction & valid_long, "direction"] = "LONG"
    return normalized


def concat_archive_rows(existing: pd.DataFrame, new_rows: pd.DataFrame) -> pd.DataFrame:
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


def append_history(path: Path, columns: list[str], new_rows: pd.DataFrame, key_columns: list[str]) -> None:
    existing = read_or_empty(path, columns)
    combined = concat_archive_rows(existing, new_rows[columns])
    combined = combined.drop_duplicates(subset=key_columns, keep="first")
    atomic_csv(combined[columns], path)


def archive_intraday_scan(
    signals: list[dict[str, Any]],
    stock_summary: list[dict[str, Any]],
    failures: list[dict[str, Any]],
    total_universe: int,
    successfully_scanned: int,
    insufficient_history: int,
    latest_completed_candle: datetime,
    scan_started_at: datetime,
    historical_candles_retrieved: int = 0,
    current_day_completed_candles: int = 0,
    successfully_evaluated: int = 0,
    api_failures: int = 0,
    output_dir: Path = INTRADAY_OUTPUT_DIR,
) -> dict[str, Any]:
    completed_at = datetime.now(TZ)
    scan_date = completed_at.date().isoformat()
    day_dir = output_dir / "history" / scan_date
    day_dir.mkdir(parents=True, exist_ok=True)
    existing = [
        int(path.name.removeprefix("run_"))
        for path in day_dir.glob("run_*")
        if path.is_dir() and path.name.removeprefix("run_").isdigit()
    ]
    run_number = max(existing, default=0) + 1
    run_id = f"{scan_date}_run_{run_number:03d}"

    signal_frame = pd.DataFrame(signals, columns=SIGNAL_COLUMNS)
    summary_frame = pd.DataFrame(stock_summary, columns=SUMMARY_COLUMNS)
    failure_frame = pd.DataFrame(failures, columns=FAILURE_COLUMNS)
    if not signal_frame.empty:
        signal_frame = signal_frame.sort_values(["candle_time", "symbol"], ignore_index=True)
    if not summary_frame.empty:
        summary_frame = summary_frame.sort_values("latest_signal_time", ascending=False, ignore_index=True)

    summary = {
        "run_id": run_id,
        "scan_date": scan_date,
        "scan_time": completed_at.isoformat(),
        "scan_started_at": scan_started_at.astimezone(TZ).isoformat(),
        "scan_completed_at": completed_at.isoformat(),
        "total_universe": total_universe,
        "successfully_scanned": successfully_scanned,
        "failed_stocks": len(failures),
        "insufficient_history": insufficient_history,
        "unique_signal_stocks": summary_frame["symbol"].nunique() if not summary_frame.empty else 0,
        "total_signal_candles": len(signal_frame),
        "long_signal_stocks": (
            signal_frame.loc[signal_frame["direction"] == "LONG", "symbol"].nunique()
            if not signal_frame.empty else 0
        ),
        "short_signal_stocks": (
            signal_frame.loc[signal_frame["direction"] == "SHORT", "symbol"].nunique()
            if not signal_frame.empty else 0
        ),
        "long_signal_candles": (
            int(signal_frame["direction"].eq("LONG").sum())
            if not signal_frame.empty else 0
        ),
        "short_signal_candles": (
            int(signal_frame["direction"].eq("SHORT").sum())
            if not signal_frame.empty else 0
        ),
        "latest_completed_candle": latest_completed_candle.isoformat(),
        "historical_candles_retrieved": historical_candles_retrieved,
        "current_day_completed_candles": current_day_completed_candles,
        "successfully_evaluated": successfully_evaluated,
        "api_failures": api_failures,
    }

    while True:
        run_dir = day_dir / f"run_{run_number:03d}"
        run_id = f"{scan_date}_run_{run_number:03d}"
        summary["run_id"] = run_id
        if run_dir.exists():
            run_number += 1
            continue
        with tempfile.TemporaryDirectory(prefix=".intraday-run-", dir=day_dir) as temporary:
            stage = Path(temporary)
            atomic_csv(signal_frame, stage / "intraday_signals.csv")
            atomic_csv(summary_frame, stage / "intraday_stock_summary.csv")
            atomic_csv(failure_frame, stage / "intraday_failures.csv")
            atomic_json(summary, stage / "intraday_scan_summary.json")
            try:
                os.rename(stage, run_dir)
                break
            except FileExistsError:
                run_number += 1

    latest = output_dir / "latest"
    atomic_csv(signal_frame, latest / "intraday_signals.csv")
    atomic_csv(summary_frame, latest / "intraday_stock_summary.csv")
    atomic_csv(failure_frame, latest / "intraday_failures.csv")
    atomic_json(summary, latest / "intraday_scan_summary.json")

    signal_history = pd.DataFrame(
        [{
            "run_id": run_id,
            "scan_date": scan_date,
            "symbol": row["symbol"],
            "company_name": row["company_name"],
            "candle_time": row["candle_time"],
            "ha_open": row["ha_open"],
            "ha_close": row["ha_close"],
            "dwma": row["dwma"],
            "pct_above_ma": row["pct_above_ma"],
            "setup_candle_date": row["setup_candle_date"],
            "setup_candle_time": row["setup_candle_time"],
            "setup_ha_open": row["setup_ha_open"],
            "setup_ha_high": row["setup_ha_high"],
            "setup_ha_low": row["setup_ha_low"],
            "setup_ha_close": row["setup_ha_close"],
            "setup_dwma": row["setup_dwma"],
            "confirmation_candle_date": row["confirmation_candle_date"],
            "confirmation_candle_time": row["confirmation_candle_time"],
            "confirmation_ha_open": row["confirmation_ha_open"],
            "confirmation_ha_high": row["confirmation_ha_high"],
            "confirmation_ha_low": row["confirmation_ha_low"],
            "confirmation_ha_close": row["confirmation_ha_close"],
            "confirmation_dwma": row["confirmation_dwma"],
            "confirmation_minus_setup_high_points": row["confirmation_minus_setup_high_points"],
            "confirmation_minus_setup_high_pct": row["confirmation_minus_setup_high_pct"],
            "direction": row["direction"],
            "breakout_points": row["breakout_points"],
            "breakout_pct": row["breakout_pct"],
            "confirmation_basis": row.get("confirmation_basis"),
            "confirmation_minus_setup_low_points": row["confirmation_minus_setup_low_points"],
            "confirmation_minus_setup_low_pct": row["confirmation_minus_setup_low_pct"],
        } for row in signals],
        columns=SIGNAL_HISTORY_COLUMNS,
    )
    session_history = pd.DataFrame([{
        "run_id": run_id,
        "scan_date": scan_date,
        "scan_time": completed_at.isoformat(),
        "total_universe": total_universe,
        "successfully_scanned": successfully_scanned,
        "failed_stocks": len(failures),
        "insufficient_history": insufficient_history,
        "unique_signal_stocks": summary["unique_signal_stocks"],
        "total_signal_candles": len(signal_frame),
        "latest_completed_candle": latest_completed_candle.isoformat(),
        "long_signal_stocks": summary["long_signal_stocks"],
        "short_signal_stocks": summary["short_signal_stocks"],
        "long_signal_candles": summary["long_signal_candles"],
        "short_signal_candles": summary["short_signal_candles"],
    }], columns=SESSION_HISTORY_COLUMNS)

    analytics = output_dir / "analytics"
    append_history(
        analytics / "intraday_signal_history.csv",
        SIGNAL_HISTORY_COLUMNS,
        signal_history,
        ["run_id", "symbol", "candle_time"],
    )
    append_history(
        analytics / "intraday_session_history.csv",
        SESSION_HISTORY_COLUMNS,
        session_history,
        ["run_id"],
    )
    return summary
