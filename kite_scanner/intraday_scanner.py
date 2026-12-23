from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import pandas as pd
from kiteconnect import KiteConnect
from .kite_client import build_instrument_maps
from .intraday_archive import archive_intraday_scan
import json

from .config import MA_LENGTH, STOCK_FILE
from .indicators import dwma, is_strict_body_crossover, to_heikin_ashi
from .intraday_config import (
    HISTORICAL_LOOKBACK_DAYS,
    INTRADAY_OUTPUT_DIR,
    MIN_COMBINED_CANDLES,
)


TZ = ZoneInfo("Asia/Kolkata")


def _ist_timestamp(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tz is None:
        return timestamp.tz_localize(TZ)
    return timestamp.tz_convert(TZ)


def load_symbols() -> list[str]:
    payload = json.loads(STOCK_FILE.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("Stock universe must be a JSON array.")
    symbols = list(dict.fromkeys(
        str(symbol).strip().upper()
        for symbol in payload
        if str(symbol).strip()
    ))
    if not symbols:
        raise ValueError("No symbols found.")
    return symbols


def current_ist(now: datetime | None = None) -> datetime:
    value = now or datetime.now(TZ)
    if value.tzinfo is None:
        return value.replace(tzinfo=TZ)
    return value.astimezone(TZ)


def latest_completed_candle(now: datetime) -> datetime:
    value = current_ist(now)
    boundary = value.replace(minute=(value.minute // 15) * 15, second=0, microsecond=0)
    return boundary - timedelta(minutes=15)


def market_status(now: datetime | None = None) -> dict[str, Any]:
    value = current_ist(now)
    weekday = value.weekday() < 5
    minutes = value.hour * 60 + value.minute
    within_hours = 9 * 60 + 15 <= minutes <= 15 * 60 + 30
    open_ = weekday and within_hours
    reason = None
    if not weekday:
        reason = "Weekend"
    elif minutes < 9 * 60 + 15:
        reason = "Pre-market"
    elif minutes > 15 * 60 + 30:
        reason = "Post-market"
    elif weekday:
        reason = "Exchange holiday or no confirmed current-date candles"
    return {
        "open": open_,
        "current_time": value,
        "scan_date": value.date().isoformat(),
        "latest_completed_candle": latest_completed_candle(value),
        "reason": reason,
    }


def normalize_current_day_candles(
    candles: list[dict[str, Any]],
    scan_date,
    now: datetime,
) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close"])
    frame = pd.DataFrame(candles)
    for column in ("open", "high", "low", "close"):
        if column not in frame.columns:
            raise ValueError(f"Missing {column} in intraday candles")
    dates = pd.to_datetime(frame["date"], errors="coerce")
    if getattr(dates.dt, "tz", None) is not None:
        dates = dates.dt.tz_convert(TZ)
    else:
        dates = dates.dt.tz_localize(TZ)
    dates = dates.dt.tz_localize(None)
    frame["date"] = dates
    frame = frame.loc[
        frame["date"].dt.date == pd.Timestamp(scan_date).date()
    ].copy()
    frame = frame.sort_values("date").drop_duplicates("date", keep="last")

    completed_boundary = latest_completed_candle(now).replace(tzinfo=None)
    frame = frame.loc[frame["date"] <= pd.Timestamp(completed_boundary)].copy()
    return frame.reset_index(drop=True)


def normalize_historical_candles(
    candles: list[dict[str, Any]],
    now: datetime,
) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close"])
    frame = pd.DataFrame(candles)
    for column in ("open", "high", "low", "close"):
        if column not in frame.columns:
            raise ValueError(f"Missing {column} in intraday candles")
    dates = pd.to_datetime(frame["date"], errors="coerce")
    if getattr(dates.dt, "tz", None) is not None:
        dates = dates.dt.tz_convert(TZ)
    else:
        dates = dates.dt.tz_localize(TZ)
    frame["date"] = dates.dt.tz_localize(None)
    for column in ("open", "high", "low", "close"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=["date", "open", "high", "low", "close"])
    frame = frame.sort_values("date").drop_duplicates("date", keep="last")
    completed_boundary = latest_completed_candle(now).replace(tzinfo=None)
    frame = frame.loc[frame["date"] <= pd.Timestamp(completed_boundary)].copy()
    return frame.reset_index(drop=True)


def calculate_intraday_signals(
    raw: pd.DataFrame,
    scan_date: str | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], pd.DataFrame]:
    ha = to_heikin_ashi(raw)
    ha["ma"] = dwma(ha["close"], MA_LENGTH)
    signals = []
    if scan_date is None:
        valid_dates = ha["date"].dropna()
        evaluation_date = valid_dates.max().date().isoformat() if not valid_dates.empty else None
    else:
        evaluation_date = scan_date
    completed_boundary = None
    if now is not None:
        completed_boundary = latest_completed_candle(now).replace(tzinfo=None)
    if evaluation_date is None:
        return signals, ha
    evaluation_date_value = pd.Timestamp(evaluation_date).date()
    for i in range(1, len(ha)):
        setup = ha.iloc[i - 1]
        confirmation = ha.iloc[i]
        if pd.isna(setup["ma"]) or pd.isna(confirmation["ma"]):
            continue
        setup_date = pd.Timestamp(setup["date"])
        if setup_date.tz is not None:
            setup_date = setup_date.tz_convert(TZ).tz_localize(None)
        confirmation_date = pd.Timestamp(confirmation["date"])
        if confirmation_date.tz is not None:
            confirmation_date = confirmation_date.tz_convert(TZ).tz_localize(None)
        if setup_date.date() != evaluation_date_value:
            continue
        if confirmation_date.date() != evaluation_date_value:
            continue
        if confirmation_date - setup_date != pd.Timedelta(minutes=15):
            continue
        if completed_boundary is not None:
            if setup_date > pd.Timestamp(completed_boundary):
                continue
            if confirmation_date > pd.Timestamp(completed_boundary):
                continue
        setup_timestamp = _ist_timestamp(setup_date)
        confirmation_timestamp = _ist_timestamp(confirmation_date)
        setup_open = float(setup["open"])
        setup_close = float(setup["close"])
        setup_ma = float(setup["ma"])
        confirmation_close = float(confirmation["close"])
        confirmation_high = float(confirmation["high"])
        confirmation_low = float(confirmation["low"])
        common = {
            "candle_time": confirmation_timestamp,
            "setup_candle_date": setup_timestamp.date().isoformat(),
            "setup_candle_time": setup_timestamp,
            "setup_ha_open": round(setup_open, 2),
            "setup_ha_high": round(float(setup["high"]), 2),
            "setup_ha_low": round(float(setup["low"]), 2),
            "setup_ha_close": round(setup_close, 2),
            "setup_dwma": round(setup_ma, 2),
            "confirmation_candle_date": confirmation_timestamp.date().isoformat(),
            "confirmation_candle_time": confirmation_timestamp,
            "confirmation_ha_open": round(float(confirmation["open"]), 2),
            "confirmation_ha_high": round(float(confirmation["high"]), 2),
            "confirmation_ha_low": round(float(confirmation["low"]), 2),
            "confirmation_ha_close": round(confirmation_close, 2),
            "confirmation_dwma": round(float(confirmation["ma"]), 2),
            "ha_open": round(float(confirmation["open"]), 2),
            "ha_close": round(confirmation_close, 2),
            "dwma": round(float(confirmation["ma"]), 2),
            "body_cross": True,
            "confirmation_basis": "HA_WICK",
        }

        if is_strict_body_crossover(setup_open, setup_close, setup_ma):
            setup_high = float(setup["high"])
            if confirmation_high > setup_high:
                difference_points = round(confirmation_high - setup_high, 2)
                difference_pct = (
                    round(difference_points / setup_high * 100, 2)
                    if setup_high != 0
                    else 0.0
                )
                signals.append({
                    **common,
                    "direction": "LONG",
                    "pct_above_ma": round(
                        (confirmation_close / float(confirmation["ma"]) - 1) * 100,
                        2,
                    ),
                    "breakout_points": difference_points,
                    "breakout_pct": difference_pct,
                    "confirmation_minus_setup_high_points": difference_points,
                    "confirmation_minus_setup_high_pct": difference_pct,
                    "confirmation_minus_setup_low_points": None,
                    "confirmation_minus_setup_low_pct": None,
                })

        if setup_open > setup_ma and setup_close < setup_ma:
            setup_low = float(setup["low"])
            if confirmation_low < setup_low:
                breakout_points = round(setup_low - confirmation_low, 2)
                breakout_pct = (
                    round(breakout_points / setup_low * 100, 2)
                    if setup_low != 0
                    else 0.0
                )
                signals.append({
                    **common,
                    "direction": "SHORT",
                    "pct_above_ma": round(
                        (confirmation_close / float(confirmation["ma"]) - 1) * 100,
                        2,
                    ),
                    "breakout_points": breakout_points,
                    "breakout_pct": breakout_pct,
                    "confirmation_minus_setup_high_points": None,
                    "confirmation_minus_setup_high_pct": None,
                    "confirmation_minus_setup_low_points": breakout_points,
                    "confirmation_minus_setup_low_pct": breakout_pct,
                })
    return signals, ha


def build_stock_summary(symbol: str, company_name: str, scan_date: str, signals: list[dict[str, Any]]) -> dict[str, Any]:
    latest = signals[-1]
    return {
        "scan_date": scan_date,
        "symbol": symbol,
        "company_name": company_name,
        "direction": latest["direction"],
        "total_signal_candles": len(signals),
        "long_signal_candles": sum(row["direction"] == "LONG" for row in signals),
        "short_signal_candles": sum(row["direction"] == "SHORT" for row in signals),
        "first_signal_time": signals[0]["candle_time"],
        "latest_signal_time": latest["candle_time"],
        "latest_ha_open": latest["confirmation_ha_open"],
        "latest_ha_high": latest["confirmation_ha_high"],
        "latest_ha_low": latest["confirmation_ha_low"],
        "latest_ha_close": latest["confirmation_ha_close"],
        "latest_dwma": latest["confirmation_dwma"],
        "latest_pct_above_ma": latest["pct_above_ma"],
        "setup_candle_date": latest["setup_candle_date"],
        "setup_candle_time": latest["setup_candle_time"],
        "setup_ha_open": latest["setup_ha_open"],
        "setup_ha_high": latest["setup_ha_high"],
        "setup_ha_low": latest["setup_ha_low"],
        "setup_ha_close": latest["setup_ha_close"],
        "setup_dwma": latest["setup_dwma"],
        "confirmation_candle_date": latest["confirmation_candle_date"],
        "confirmation_candle_time": latest["confirmation_candle_time"],
        "confirmation_ha_open": latest["confirmation_ha_open"],
        "confirmation_ha_high": latest["confirmation_ha_high"],
        "confirmation_ha_low": latest["confirmation_ha_low"],
        "confirmation_ha_close": latest["confirmation_ha_close"],
        "confirmation_dwma": latest["confirmation_dwma"],
        "confirmation_minus_setup_high_points": latest["confirmation_minus_setup_high_points"],
        "confirmation_minus_setup_high_pct": latest["confirmation_minus_setup_high_pct"],
        "confirmation_minus_setup_low_points": latest["confirmation_minus_setup_low_points"],
        "confirmation_minus_setup_low_pct": latest["confirmation_minus_setup_low_pct"],
        "breakout_points": latest["breakout_points"],
        "breakout_pct": latest["breakout_pct"],
        "confirmation_basis": latest.get("confirmation_basis"),
    }


def print_candidate_details(signals: list[dict[str, Any]]) -> None:
    if not signals:
        return
    print("\nTWO-CANDLE HEIKIN ASHI VERIFICATION")
    for signal in signals:
        print(f"\n{signal['company_name']} ({signal['symbol']}) - {signal['direction']}")
        print("SETUP CANDLE")
        print(f"  Date: {signal['setup_candle_date']}")
        print(
            "  Timestamp (IST): "
            f"{signal['setup_candle_time'].strftime('%Y-%m-%d %H:%M:%S %Z%z')}"
        )
        print(
            f"  HA Open: {signal['setup_ha_open']:.2f} | "
            f"HA High: {signal['setup_ha_high']:.2f} | "
            f"HA Low: {signal['setup_ha_low']:.2f} | "
            f"HA Close: {signal['setup_ha_close']:.2f} | "
            f"DWMA(10): {signal['setup_dwma']:.2f}"
        )
        print("CONFIRMATION CANDLE")
        print(f"  Date: {signal['confirmation_candle_date']}")
        print(
            "  Timestamp (IST): "
            f"{signal['confirmation_candle_time'].strftime('%Y-%m-%d %H:%M:%S %Z%z')}"
        )
        print(
            f"  HA Open: {signal['confirmation_ha_open']:.2f} | "
            f"HA High: {signal['confirmation_ha_high']:.2f} | "
            f"HA Low: {signal['confirmation_ha_low']:.2f} | "
            f"HA Close: {signal['confirmation_ha_close']:.2f} | "
            f"DWMA(10): {signal['confirmation_dwma']:.2f}"
        )
        print("BREAKOUT")
        if signal["direction"] == "SHORT":
            label = "Low" if signal.get("confirmation_basis") == "HA_WICK" else "Close"
            value = signal["confirmation_ha_low"] if label == "Low" else signal["confirmation_ha_close"]
            print(
                f"  Setup HA Low: {signal['setup_ha_low']:.2f} | "
                f"Confirmation HA {label}: {value:.2f} | "
                f"Breakout: {signal['breakout_points']:.2f} points "
                f"({signal['breakout_pct']:.2f}%)"
            )
        else:
            label = "High" if signal.get("confirmation_basis") == "HA_WICK" else "Close"
            value = signal["confirmation_ha_high"] if label == "High" else signal["confirmation_ha_close"]
            print(
                f"  Setup HA High: {signal['setup_ha_high']:.2f} | "
                f"Confirmation HA {label}: {value:.2f} | "
                f"Difference: {signal['confirmation_minus_setup_high_points']:.2f} "
                f"points ({signal['confirmation_minus_setup_high_pct']:.2f}%)"
            )


def diagnose_stock_history(
    symbol: str,
    fetched: list[dict[str, Any]],
    historical: pd.DataFrame,
    scan_date: str,
    now: datetime,
) -> dict[str, Any]:
    if historical.empty:
        ha_count = 0
        dwma_count = 0
        current = pd.DataFrame()
    else:
        ha = to_heikin_ashi(historical)
        indicator = ha.copy()
        indicator["ma"] = dwma(indicator["close"], MA_LENGTH)
        ha_count = int(indicator["open"].notna().sum())
        dwma_count = int(indicator["ma"].notna().sum())
        current = historical.loc[
            historical["date"].dt.date == pd.Timestamp(scan_date).date()
        ].copy()
        completed_boundary = latest_completed_candle(now).replace(tzinfo=None)
        current = current.loc[current["date"] <= pd.Timestamp(completed_boundary)].copy()

    before_today = int(
        historical["date"].dt.date.lt(pd.Timestamp(scan_date).date()).sum()
    ) if not historical.empty else 0
    if not current.empty:
        current_mask = (
            historical["date"].dt.date == pd.Timestamp(scan_date).date()
        )
    reason = "evaluable"
    if dwma_count == 0:
        reason = "no valid DWMA value"
    elif len(historical) < MIN_COMBINED_CANDLES:
        reason = (
            f"combined history {len(historical)} is below "
            f"minimum {MIN_COMBINED_CANDLES}"
        )
    elif current.empty:
        reason = "no completed current-day candles"
    return {
        "Symbol": symbol,
        "Total candles fetched": len(fetched),
        "Historical candles before today": before_today,
        "Current-day completed candles": len(current),
        "Combined candles available": len(historical),
        "Valid HA values": ha_count,
        "Valid DWMA values": dwma_count,
        "Minimum required history": MIN_COMBINED_CANDLES,
        "Insufficient-history reason": "none" if reason == "evaluable" else reason,
    }


def intraday_status(now: datetime | None = None) -> dict[str, Any]:
    status = market_status(now)
    status["latest_completed_candle"] = latest_completed_candle(status["current_time"])
    return status


def fetch_current_day_candles(
    kite: KiteConnect,
    instrument_token: int,
    now: datetime,
) -> list[dict[str, Any]]:
    value = current_ist(now)
    start = value - timedelta(days=HISTORICAL_LOOKBACK_DAYS)
    return list(kite.historical_data(
        instrument_token,
        start,
        value,
        "15minute",
    ))


def run_intraday_scan(
    kite: KiteConnect,
    now: datetime | None = None,
    *,
    instruments: list[dict[str, Any]] | None = None,
    symbols: list[str] | None = None,
    output_dir: Path | None = None,
    error_formatter: Callable[[BaseException], str] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    started_at = current_ist(now)
    status = market_status(started_at)
    print("15-MINUTE INTRADAY SCANNER")
    print(f"Market status: {'OPEN' if status['open'] else 'CLOSED'}")
    print(f"Current time: {started_at.strftime('%H:%M')} IST")
    print(f"Date: {status['scan_date']}")
    if not status["open"]:
        print(f"Market is closed ({status['reason']}). No intraday scan executed.")
        return {"executed": False, "reason": status["reason"], "status": status}

    if symbols is None:
        symbols = load_symbols()
    else:
        symbols = list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
        if not symbols or any(not symbol for symbol in symbols):
            raise ValueError("The scanner symbol list must not be empty.")
    token_map, company_name_map = build_instrument_maps(kite, instruments)
    detailed = []
    summaries = []
    failures = []
    insufficient = 0
    successfully_scanned = 0
    current_candle_count = 0
    historical_candle_count = 0
    successfully_evaluated = 0
    api_failures = 0
    diagnostics = []

    for symbol_index, symbol in enumerate(symbols):
        if progress_callback is not None:
            progress_callback({
                "completed_stocks": symbol_index,
                "total_stocks": len(symbols),
                "active_symbol": symbol,
            })
        token = token_map.get(symbol)
        if token is None:
            failures.append({"symbol": symbol, "failure_reason": "symbol not found"})
            continue
        try:
            fetched = fetch_current_day_candles(kite, token, started_at)
            historical = normalize_historical_candles(fetched, started_at)
            historical_candle_count += len(historical)
            if historical.empty:
                continue
            current = historical.loc[
                historical["date"].dt.date == pd.Timestamp(status["scan_date"]).date()
            ].copy()
            current_candle_count += len(current)
            successfully_scanned += 1
            stock_signals, indicator_frame = calculate_intraday_signals(
                historical,
                status["scan_date"],
                started_at,
            )
            dwma_valid = indicator_frame.loc[
                pd.to_datetime(indicator_frame["date"]).dt.date
                == pd.Timestamp(status["scan_date"]).date(),
                "ma",
            ].dropna()
            if len(historical) < MIN_COMBINED_CANDLES:
                insufficient += 1
            elif len(current) == 0:
                insufficient += 1
            elif dwma_valid.empty:
                insufficient += 1
                continue
            if len(diagnostics) < 3:
                diagnostics.append(diagnose_stock_history(
                    symbol,
                    fetched,
                    historical,
                    status["scan_date"],
                    started_at,
                ))
            if len(historical) < MIN_COMBINED_CANDLES or len(current) == 0 or dwma_valid.empty:
                continue
            successfully_evaluated += 1
            if not stock_signals:
                continue
            company_name = company_name_map.get(symbol, symbol)
            for signal in stock_signals:
                detailed.append({
                    "scan_date": status["scan_date"],
                    "symbol": symbol,
                    "company_name": company_name,
                    **signal,
                })
            summaries.append(build_stock_summary(
                symbol,
                company_name,
                status["scan_date"],
                stock_signals,
            ))
        except Exception as exc:
            api_failures += 1
            reason = (
                error_formatter(exc)
                if error_formatter is not None
                else str(exc) or exc.__class__.__name__
            )
            failures.append({"symbol": symbol, "failure_reason": reason})
    if progress_callback is not None:
        progress_callback({
            "completed_stocks": len(symbols),
            "total_stocks": len(symbols),
            "active_symbol": None,
        })

    if current_candle_count == 0:
        print("No current-date 15-minute candles fetched.")
        print("Intraday scan not executed.")
        return {
            "executed": False,
            "reason": "no_current_date_candles",
            "status": status,
            "diagnostics": diagnostics,
        }

    latest_completed = latest_completed_candle(started_at)
    summary = archive_intraday_scan(
        signals=detailed,
        stock_summary=summaries,
        failures=failures,
        total_universe=len(symbols),
        successfully_scanned=successfully_scanned,
        insufficient_history=insufficient,
        latest_completed_candle=latest_completed,
        scan_started_at=started_at,
        historical_candles_retrieved=historical_candle_count,
        current_day_completed_candles=current_candle_count,
        successfully_evaluated=successfully_evaluated,
        api_failures=api_failures,
        output_dir=output_dir if output_dir is not None else INTRADAY_OUTPUT_DIR,
    )
    print("\n15-MINUTE INTRADAY SCAN")
    print("Market status: OPEN")
    print(f"Scan date: {status['scan_date']}")
    print(f"Latest completed candle: {latest_completed.strftime('%H:%M')} IST")
    print(f"Universe size: {len(symbols)}")
    print(f"Successfully scanned: {successfully_scanned}")
    print(f"Failed stocks: {len(failures)}")
    print(f"API failures: {api_failures}")
    print(f"Insufficient intraday history: {insufficient}")
    print(f"Historical candles retrieved: {historical_candle_count}")
    print(f"Current-day completed candles: {current_candle_count}")
    print(f"Successfully evaluated stocks: {successfully_evaluated}")
    if diagnostics:
        print("\nINTRADAY HISTORY DIAGNOSTICS")
        print("Symbol | Total fetched | Before today | Current completed | Combined | Valid HA | Valid DWMA | Minimum combined | Reason")
        for diagnostic in diagnostics:
            print(
                f"{diagnostic['Symbol']} | "
                f"{diagnostic['Total candles fetched']} | "
                f"{diagnostic['Historical candles before today']} | "
                f"{diagnostic['Current-day completed candles']} | "
                f"{diagnostic['Combined candles available']} | "
                f"{diagnostic['Valid HA values']} | "
                f"{diagnostic['Valid DWMA values']} | "
                f"{diagnostic['Minimum required history']} | "
                f"{diagnostic['Insufficient-history reason']}"
            )
    print(f"Unique qualifying stocks: {summary['unique_signal_stocks']}")
    print(f"Total qualifying candles: {summary['total_signal_candles']}")
    if summaries:
        print("Qualifying stocks:")
        print("\n".join(row["symbol"] for row in sorted(summaries, key=lambda row: row["symbol"])))
        print_candidate_details(detailed)
    else:
        print("No qualifying 15-minute body crossover signals found.")
    print(f"Archived completed run: {summary['run_id']}")
    return {
        "executed": True,
        "summary": summary,
        "status": status,
        "diagnostics": diagnostics,
    }
