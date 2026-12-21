import importlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Callable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError
from app.config import settings
from app.security import safe_error

from app.intraday_scanner.settings import ScannerPaths


IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN_MINUTES = 9 * 60 + 15
MARKET_CLOSE_MINUTES = 15 * 60 + 30
_DAILY_SCAN_LOCK = threading.Lock()
DAILY_STOCK_FILE = Path(__file__).with_name("stocks.json")
CONFIRMED_SIGNAL_COLUMNS = [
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
    "Breakout candle date",
    "Breakout HA Open",
    "Breakout HA Close",
    "Breakout DWMA",
    "Confirmation candle date",
    "Confirmation candle timestamp",
    "Confirmation HA Close",
    "Previous breakout candle HA close",
    "Confirmation result",
]


class DailyScannerIntegrationError(RuntimeError):
    pass


class DailyScannerAuthenticationError(DailyScannerIntegrationError):
    pass


def _safe_daily_error(error: BaseException, auth_session: KiteAuthSession) -> str:
    message = safe_error(error)
    secrets = (
        auth_session.config.kite_api_key,
        auth_session.config.kite_api_secret,
        auth_session.config.kite_access_token,
        auth_session.get_access_token() or "",
    )
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[REDACTED]")
    return message or type(error).__name__


def _daily_source_root() -> Path:
    configured = os.getenv("KITE_SCANNER_SOURCE_PATH")
    if configured:
        source_root = Path(configured).expanduser().resolve()
        if not (source_root / "kite_scanner" / "__init__.py").is_file():
            raise DailyScannerIntegrationError(
                "KITE_SCANNER_SOURCE_PATH must contain the canonical kite_scanner package."
            )
        return source_root

    project_root = Path(__file__).resolve().parents[2]
    if (project_root / "kite_scanner" / "__init__.py").is_file():
        return project_root
    return project_root.parent / "kite-scanner"


def _load_daily_scanner_package():
    source_root = _daily_source_root()
    package_root = source_root / "kite_scanner"
    stock_file = package_root / "stocks.json"
    overrides = {"KITE_SCANNER_LOAD_DOTENV": "0"}
    if stock_file.is_file():
        overrides["KITE_SCANNER_STOCK_FILE"] = str(stock_file)
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        if package_root.is_dir() and str(source_root) not in sys.path:
            sys.path.insert(0, str(source_root))
        package = importlib.import_module("kite_scanner")
        config = importlib.import_module("kite_scanner.config")
        implementation = importlib.import_module("kite_scanner.scanner")
        if not callable(getattr(implementation, "run_scan", None)):
            raise DailyScannerIntegrationError(
                "The canonical daily scanner entry point is unavailable."
            )
        if not callable(getattr(implementation, "load_symbols", None)):
            raise DailyScannerIntegrationError(
                "The canonical daily scanner symbol loader is unavailable."
            )
        stock_file = getattr(config, "STOCK_FILE", None)
        if not isinstance(stock_file, (str, os.PathLike)) or not Path(stock_file).is_file():
            raise DailyScannerIntegrationError(
                "The canonical Kite scanner stock universe is unavailable."
            )
        implementation_file = getattr(implementation, "__file__", None)
        if not implementation_file:
            raise DailyScannerIntegrationError(
                "The canonical daily scanner implementation has no source file."
            )
        implementation_path = Path(implementation_file).resolve()
        if not implementation_path.is_relative_to(package_root.resolve()):
            raise DailyScannerIntegrationError(
                "The Kite daily scanner implementation did not resolve from the canonical package."
            )
        return package, implementation, config
    except ModuleNotFoundError as exc:
        if exc.name == "kite_scanner":
            raise DailyScannerIntegrationError(
                "The canonical Kite scanner package is not installed or configured."
            ) from None
        raise
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def load_daily_symbols() -> list[str]:
    try:
        payload = json.loads(DAILY_STOCK_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise DailyScannerIntegrationError(
            "The Nexus daily scanner stock universe is missing or invalid."
        ) from None
    if not isinstance(payload, list) or any(
        not isinstance(symbol, str) or not symbol.strip()
        for symbol in payload
    ):
        raise DailyScannerIntegrationError(
            "The Nexus daily scanner stock universe must be a non-empty JSON array of symbols."
        )
    symbols = [symbol.strip().upper() for symbol in payload]
    unique_symbols = list(dict.fromkeys(symbols))
    if not unique_symbols:
        raise DailyScannerIntegrationError("The Nexus daily scanner stock universe is empty.")
    return unique_symbols


def select_completed_daily_candles(candles: pd.DataFrame, now: datetime) -> pd.DataFrame:
    if candles.empty or not {"date", "open", "high", "low", "close"}.issubset(candles.columns):
        return candles.iloc[0:0].copy()

    local_now = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
    current_time = pd.Timestamp(local_now)
    frame = candles.copy()

    def local_timestamp(value: Any) -> pd.Timestamp:
        try:
            stamp = pd.Timestamp(value)
            if pd.isna(stamp):
                return pd.NaT
            return stamp.tz_localize(IST) if stamp.tzinfo is None else stamp.tz_convert(IST)
        except (TypeError, ValueError, OverflowError):
            return pd.NaT

    timestamps = frame["date"].map(local_timestamp)
    frame["date"] = timestamps.map(
        lambda stamp: stamp.normalize().tz_localize(None) if not pd.isna(stamp) else pd.NaT
    )
    prices = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
    valid_prices = pd.Series(
        np.isfinite(prices.to_numpy(dtype=float, na_value=np.nan)).all(axis=1),
        index=frame.index,
    )
    today = pd.Timestamp(local_now.date())
    current_session_complete = (
        local_now.weekday() < 5
        and (local_now.hour * 60 + local_now.minute) >= MARKET_CLOSE_MINUTES
    )
    not_future_dated = timestamps.map(
        lambda stamp: not pd.isna(stamp) and stamp <= current_time
    )
    completed = frame["date"].notna() & valid_prices & not_future_dated & (frame["date"] < today)
    if current_session_complete:
        completed |= frame["date"].eq(today) & valid_prices
        completed &= not_future_dated
    return (
        frame.loc[completed]
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )


def daily_market_status(now: datetime) -> dict[str, Any]:
    value = now
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    else:
        value = value.astimezone(IST)
    minutes = value.hour * 60 + value.minute
    open_ = value.weekday() < 5 and MARKET_OPEN_MINUTES <= minutes < MARKET_CLOSE_MINUTES
    reason = None
    if value.weekday() >= 5:
        reason = "Weekend"
    elif minutes < MARKET_OPEN_MINUTES:
        reason = "Before NSE market hours"
    elif minutes >= MARKET_CLOSE_MINUTES:
        reason = "After NSE market hours"
    return {
        "open": open_,
        "current_time": value,
        "scan_date": value.date().isoformat(),
        "reason": reason,
    }


def qualify_daily_confirmation(indicator_frame: pd.DataFrame) -> dict[str, Any] | None:
    required = {"date", "open", "high", "close", "ma"}
    if len(indicator_frame) < 2 or not required.issubset(indicator_frame.columns):
        return None

    setup = indicator_frame.iloc[-2]
    confirmation = indicator_frame.iloc[-1]
    try:
        setup_date = pd.Timestamp(setup["date"])
        confirmation_date = pd.Timestamp(confirmation["date"])
        if setup_date.tzinfo is not None:
            setup_date = setup_date.tz_convert(IST).tz_localize(None)
        if confirmation_date.tzinfo is not None:
            confirmation_date = confirmation_date.tz_convert(IST).tz_localize(None)
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        pd.isna(setup_date)
        or pd.isna(confirmation_date)
        or confirmation_date <= setup_date
    ):
        return None

    values = (
        setup["open"],
        setup["high"],
        setup["close"],
        setup["ma"],
        confirmation["close"],
        confirmation["ma"],
    )
    try:
        setup_open, setup_high, setup_close, setup_ma, confirmation_close, confirmation_ma = (
            float(value) for value in values
        )
    except (TypeError, ValueError):
        return None
    numeric_values = (
        setup_open,
        setup_high,
        setup_close,
        setup_ma,
        confirmation_close,
        confirmation_ma,
    )
    if not np.isfinite(numeric_values).all():
        return None

    indicators = importlib.import_module("kite_scanner.indicators")
    if not indicators.is_strict_body_crossover(setup_open, setup_close, setup_ma):
        return None
    if confirmation_close <= setup_high:
        return None

    return {
        "Breakout candle date": setup_date.date().isoformat(),
        "Breakout HA Open": round(setup_open, 2),
        "Breakout HA Close": round(setup_close, 2),
        "Breakout DWMA": round(setup_ma, 2),
        "Confirmation candle date": confirmation_date.date().isoformat(),
        "Confirmation candle timestamp": confirmation_date.isoformat(),
        "Confirmation HA Close": round(confirmation_close, 2),
        "Previous breakout candle HA close": round(setup_close, 2),
        "Confirmation result": True,
    }


def classify_daily_setup(
    raw: pd.DataFrame,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if raw.empty:
        return None, None

    indicators = importlib.import_module("kite_scanner.indicators")
    config = importlib.import_module("kite_scanner.config")
    if len(raw) < config.CANDLE_COUNT:
        return None, None

    frame = indicators.to_heikin_ashi(raw)
    frame["ma"] = indicators.dwma(frame["close"], config.MA_LENGTH)
    signal = qualify_daily_confirmation(frame)
    if signal is None:
        return None, None

    setup_index = len(frame) - 2
    streak = 0
    for index in range(setup_index - 1, -1, -1):
        row = frame.iloc[index]
        if pd.isna(row["ma"]) or row["close"] > row["ma"]:
            break
        streak += 1

    legacy_bucket = indicators.bucket_for(streak)
    confirmation = frame.iloc[-1]
    window = frame.iloc[max(0, setup_index - streak - 1):setup_index]
    peak = float(window["high"].max()) if not window.empty else 0.0
    trough = float(window["low"].min()) if not window.empty else 0.0
    fall_percentage = round((peak - trough) / peak * 100, 2) if peak > 0 else 0.0
    confirmation_close = float(confirmation["close"])
    confirmation_ma = float(confirmation["ma"])
    signal.update({
        "Bucket": legacy_bucket,
        "Downtrend candles": streak,
        "Fall percentage": fall_percentage,
        "Signal date": signal["Confirmation candle date"],
        "HA Open": round(float(confirmation["open"]), 2),
        "HA Close": round(confirmation_close, 2),
        "DWMA": round(confirmation_ma, 2),
        "Percentage above MA": round((confirmation_close / confirmation_ma - 1) * 100, 2),
        "Body crossover": True,
    })
    return signal, None


def _write_confirmed_signal_report(
    output_dir: Path,
    results: list[dict[str, Any]],
    summary: dict[str, Any],
) -> None:
    frame = pd.DataFrame(results).reindex(columns=CONFIRMED_SIGNAL_COLUMNS)
    def report_timestamp(value: Any) -> str:
        if pd.isna(value) or value == "":
            return ""
        stamp = pd.Timestamp(value)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize(IST)
        else:
            stamp = stamp.tz_convert(IST)
        return stamp.isoformat()

    frame["Confirmation candle timestamp"] = frame["Confirmation candle timestamp"].map(
        report_timestamp
    )
    destinations = [
        output_dir / "latest" / "scan_results_confirmed.csv",
        output_dir / "scan_results_confirmed.csv",
    ]
    run_id = str(summary.get("run_id", ""))
    run_match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})_run_(\d+)", run_id)
    if run_match:
        scan_date, run_number = run_match.groups()
        try:
            datetime.strptime(scan_date, "%Y-%m-%d")
        except ValueError:
            pass
        else:
            archive = output_dir / "history" / scan_date / f"run_{int(run_number):03d}"
            if archive.is_dir():
                destinations.append(archive / "scan_results_confirmed.csv")

    for destination in destinations:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                suffix=".tmp",
                prefix=f".{destination.name}.",
                dir=destination.parent,
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
            frame.to_csv(temporary_path, index=False)
            os.replace(temporary_path, destination)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()


def _cached_nse_equities(
    provider: ZerodhaMarketDataProvider,
    symbols: list[str],
) -> list[dict[str, Any]]:
    symbol_set = set(symbols)
    master = getattr(provider, "instrument_master", None)
    if not isinstance(master, list) or not master:
        raise DailyScannerIntegrationError(
            "The cached NSE instrument master is unavailable; reconnect Kite in Nexus Mobile."
        )
    return [
        instrument
        for instrument in master
        if isinstance(instrument, dict)
        and instrument.get("tradingsymbol") in symbol_set
        and instrument.get("exchange") == "NSE"
        and instrument.get("segment") == "NSE"
        and instrument.get("instrument_type") == "EQ"
    ]


def run_authenticated_daily_scan(
    auth_session: KiteAuthSession,
    provider: ZerodhaMarketDataProvider,
    *,
    now: datetime,
    symbols: list[str] | None = None,
    paths: ScannerPaths,
    output_dir: Path | None = None,
    kite_client: Any | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    paths.ensure_writable()
    _, implementation, _ = _load_daily_scanner_package()
    scan_symbols = (
        load_daily_symbols()
        if symbols is None
        else list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    )
    if not scan_symbols:
        raise DailyScannerIntegrationError("The daily scanner stock universe is empty.")

    if kite_client is None:
        try:
            kite_client = auth_session.create_kite_client(verify_profile=True)
        except KiteAuthenticationError:
            raise DailyScannerAuthenticationError(
                "The Nexus Kite session is missing or expired; authenticate through Nexus Mobile."
            ) from None

    cached_instruments = _cached_nse_equities(provider, scan_symbols)
    symbol_indices = {symbol: index for index, symbol in enumerate(scan_symbols)}
    symbol_by_token = {
        instrument["instrument_token"]: instrument["tradingsymbol"]
        for instrument in cached_instruments
        if instrument.get("instrument_token") is not None
        and instrument.get("tradingsymbol") in symbol_indices
    }
    target_output = output_dir if output_dir is not None else paths.daily_archives
    target_output.mkdir(parents=True, exist_ok=True)
    package = importlib.import_module("kite_scanner")
    kite_client_module = importlib.import_module("kite_scanner.kite_client")
    with _DAILY_SCAN_LOCK:
        original_fetch_daily = implementation.fetch_daily
        original_classify_setup = implementation.classify_setup
        original_candle_count = kite_client_module.CANDLE_COUNT
        completed_stocks = 0

        def publish_progress(completed: int, active_symbol: str | None) -> None:
            nonlocal completed_stocks
            completed_stocks = max(completed_stocks, completed)
            if progress_callback is not None:
                progress_callback({
                    "completed_stocks": completed_stocks,
                    "total_stocks": len(scan_symbols),
                    "active_symbol": active_symbol,
                })

        def fetch_completed_daily(kite: Any, instrument_token: int) -> pd.DataFrame:
            symbol = symbol_by_token.get(instrument_token)
            symbol_index = symbol_indices.get(symbol) if symbol is not None else None
            if symbol_index is not None:
                publish_progress(symbol_index, symbol)
            try:
                candles = original_fetch_daily(kite, instrument_token)
                return select_completed_daily_candles(candles, now).tail(
                    original_candle_count
                ).reset_index(drop=True)
            finally:
                if symbol_index is not None:
                    publish_progress(symbol_index + 1, None)

        try:
            # Fetch the full available 90-day window before filtering, then retain
            # the canonical strategy's original 50-candle input.
            kite_client_module.CANDLE_COUNT = max(
                original_candle_count + 1,
                kite_client_module.HISTORY_DAYS,
            )
            implementation.fetch_daily = fetch_completed_daily
            implementation.classify_setup = classify_daily_setup
            results, failures, universe_size = package.run_daily_scan(
                kite_client,
                output_dir=target_output,
                symbols=scan_symbols,
                instruments=cached_instruments,
            )
            if completed_stocks < len(scan_symbols):
                publish_progress(len(scan_symbols), None)
        finally:
            implementation.fetch_daily = original_fetch_daily
            implementation.classify_setup = original_classify_setup
            kite_client_module.CANDLE_COUNT = original_candle_count
    summary_path = target_output / "latest" / "scan_summary.json"
    summary = {}
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    _write_confirmed_signal_report(target_output, results, summary)
    summary.setdefault("total_universe", universe_size)
    summary.setdefault("successfully_scanned", universe_size - len(failures))
    summary.setdefault("failed_stocks", len(failures))
    summary.setdefault("total_signals", len(results))
    summary.setdefault("near_miss_count", 0)
    summary.setdefault("results", results)
    summary.setdefault("failures", failures)
    return {
        "executed": True,
        "summary": summary,
        "status": daily_market_status(now),
    }
