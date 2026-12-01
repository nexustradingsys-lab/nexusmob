import importlib
import os
from datetime import datetime
from pathlib import Path
import sys
from typing import Any
from zoneinfo import ZoneInfo

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError
from app.config import settings
from app.security import safe_error

from app.intraday_scanner.settings import ScannerPaths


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
    _, implementation, _ = _load_daily_scanner_package()
    symbols = implementation.load_symbols()
    if not isinstance(symbols, list) or not symbols:
        raise DailyScannerIntegrationError("The daily scanner stock universe is empty.")
    return list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()))


def daily_market_status(now: datetime) -> dict[str, Any]:
    value = now
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    else:
        value = value.astimezone(ZoneInfo("Asia/Kolkata"))
    minutes = value.hour * 60 + value.minute
    weekday = value.weekday() < 5
    open_ = weekday and minutes >= 15 * 60 + 30
    reason = None
    if not weekday:
        reason = "Weekend"
    elif minutes < 15 * 60 + 30:
        reason = "Daily scanner is available after the 15:30 IST market close."
    return {
        "open": open_,
        "current_time": value,
        "scan_date": value.date().isoformat(),
        "reason": reason,
    }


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
    target_output = output_dir if output_dir is not None else paths.daily_archives
    target_output.mkdir(parents=True, exist_ok=True)
    package = importlib.import_module("kite_scanner")
    results, failures, universe_size = package.run_daily_scan(
        kite_client,
        output_dir=target_output,
        symbols=scan_symbols,
        instruments=cached_instruments,
    )
    summary_path = target_output / "latest" / "scan_summary.json"
    summary = {}
    if summary_path.is_file():
        import json
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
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
