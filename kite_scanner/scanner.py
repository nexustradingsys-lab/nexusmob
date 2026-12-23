import json
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
from kiteconnect import KiteConnect

from .config import BUCKETS, OUTPUT_DIR, REQUESTS_PER_SEC, STOCK_FILE
from .indicators import classify_setup
from .kite_client import build_instrument_maps, fetch_daily
from .scan_archive import archive_completed_scan


def load_symbols(path: Path = STOCK_FILE) -> list[str]:
    if not path.is_file():
        raise FileNotFoundError(
            f"Stock universe not found: {path}. "
            "Expected a JSON array containing the stock symbols."
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"{path} must contain a JSON array of stock symbols.")
    symbols = (
        str(symbol).strip().upper()
        for symbol in payload
        if str(symbol).strip()
    )
    unique_symbols = list(dict.fromkeys(symbols))
    if not unique_symbols:
        raise ValueError(f"No symbols found in {path}.")
    return unique_symbols


def write_outputs(
    results: list[dict],
    failures: list[dict],
    output_dir: Path = OUTPUT_DIR,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    result_frame = pd.DataFrame(results)

    result_columns = [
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
    for bucket_name in BUCKETS:
        frame = (
            result_frame[result_frame["Bucket"] == bucket_name].copy()
            if not result_frame.empty
            else pd.DataFrame(columns=result_columns)
        )
        if "Fall percentage" in frame.columns:
            frame = frame.sort_values("Fall percentage", ascending=False)
        for column in result_columns:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame[result_columns].to_csv(
            output_dir / f"scan_results_{bucket_name}.csv",
            index=False,
        )

    failure_frame = pd.DataFrame(failures)
    if failure_frame.empty:
        failure_frame = pd.DataFrame(columns=["Symbol", "Failure reason"])
    failure_frame.to_csv(output_dir / "scan_failures.csv", index=False)


def run_scan(
    kite: KiteConnect,
    *,
    output_dir: Path = OUTPUT_DIR,
    symbols: list[str] | None = None,
    instruments: list[dict] | None = None,
) -> tuple[list[dict], list[dict], int]:
    scan_started_at = datetime.now(ZoneInfo("Asia/Kolkata"))
    symbols = load_symbols() if symbols is None else list(dict.fromkeys(symbols))
    token_map, company_name_map = build_instrument_maps(kite, instruments)
    results: list[dict] = []
    near_misses: list[dict] = []
    failures: list[dict] = []
    candle_dates: list[pd.Timestamp] = []
    delay = 1 / REQUESTS_PER_SEC

    print(
        f"Scanning {len(symbols)} NSE symbols: "
        "latest 50 daily candles; current-date candle included when available."
    )
    for index, symbol in enumerate(symbols, 1):
        instrument_token: Optional[int] = token_map.get(symbol)
        if instrument_token is None:
            failures.append({"Symbol": symbol, "Failure reason": "symbol not found"})
            print(f"[{index}/{len(symbols)}] FAILED {symbol}: symbol not found")
            continue
        try:
            candles = fetch_daily(kite, instrument_token)
            if not candles.empty:
                candle_dates.extend(pd.to_datetime(candles["date"]).tolist())
            hit, near_miss = classify_setup(candles) if not candles.empty else (None, None)
            if hit:
                results.append({"Symbol": symbol, **hit})
                print(f"[{index}/{len(symbols)}] SIGNAL {symbol}")
            elif near_miss:
                near_misses.append({
                    "Symbol": symbol,
                    "Company Name": company_name_map.get(symbol, symbol),
                    **near_miss,
                })
                print(f"[{index}/{len(symbols)}] NEAR-MISS {symbol}")
            else:
                print(f"[{index}/{len(symbols)}] {symbol}")
        except Exception as exc:
            reason = str(exc) or exc.__class__.__name__
            failures.append({"Symbol": symbol, "Failure reason": reason})
            print(f"[{index}/{len(symbols)}] FAILED {symbol}: {reason}")
        time.sleep(delay)

    data_start_date = min(candle_dates).date().isoformat() if candle_dates else None
    data_end_date = max(candle_dates).date().isoformat() if candle_dates else None
    summary = archive_completed_scan(
        results=results,
        near_misses=near_misses,
        failures=failures,
        total_universe=len(symbols),
        scan_started_at=scan_started_at,
        data_start_date=data_start_date,
        data_end_date=data_end_date,
        output_dir=output_dir,
    )
    print("\nNEAR-MISS WATCHLIST — WATCHLIST ONLY — NOT TRADING SIGNALS")
    print("Symbol | Streak | Fall % | HA Open | HA Close | DWMA | Signal Date")
    for near_miss in sorted(
        near_misses,
        key=lambda item: (
            item["Downtrend candles"],
            item["Fall percentage"],
        ),
        reverse=True,
    ):
        print(
            f"{near_miss['Symbol']} | {near_miss['Downtrend candles']} | "
            f"{near_miss['Fall percentage']}% | {near_miss['HA Open']} | "
            f"{near_miss['HA Close']} | {near_miss['DWMA']} | "
            f"{near_miss['Signal date']}"
        )
    if not near_misses:
        print("No near-misses.")
    print(f"Near-miss watchlist entries: {summary['near_miss_count']}")
    print(f"Archived completed run: {summary['run_id']}")
    return results, failures, len(symbols)
