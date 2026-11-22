import importlib
import os
from pathlib import Path
import sys
from typing import Any, Callable

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError
from app.config import settings
from app.security import safe_error

from .settings import ScannerPaths


class ScannerIntegrationError(RuntimeError):
    pass


class ScannerAuthenticationError(ScannerIntegrationError):
    pass


def _safe_scanner_error(error: BaseException, auth_session: KiteAuthSession) -> str:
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


def _scanner_source_root() -> Path:
    configured = os.getenv("KITE_SCANNER_SOURCE_PATH")
    if configured:
        return Path(configured).resolve()
    return Path(__file__).resolve().parents[3] / "kite-scanner"


def _load_scanner_package():
    source_root = _scanner_source_root()
    overrides = {"KITE_SCANNER_LOAD_DOTENV": "0"}
    stock_file = source_root / "kite_scanner" / "stocks.json"
    if stock_file.is_file():
        overrides.setdefault("KITE_SCANNER_STOCK_FILE", str(stock_file))
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        try:
            package = importlib.import_module("kite_scanner")
        except ModuleNotFoundError as exc:
            if exc.name != "kite_scanner":
                raise
            if not (source_root / "kite_scanner" / "__init__.py").is_file():
                raise ScannerIntegrationError(
                    "The canonical Kite scanner package is not installed or configured."
                ) from None
            sys.path.insert(0, str(source_root))
            package = importlib.import_module("kite_scanner")
        importlib.import_module("kite_scanner.config")
        importlib.import_module("kite_scanner.intraday_scanner")
        return package
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _cached_nse_equities(
    provider: ZerodhaMarketDataProvider,
    symbols: list[str],
) -> list[dict[str, Any]]:
    symbol_set = set(symbols)
    master = getattr(provider, "instrument_master", None)
    if not isinstance(master, list) or not master:
        raise ScannerIntegrationError(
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


def run_authenticated_intraday_scan(
    auth_session: KiteAuthSession,
    provider: ZerodhaMarketDataProvider,
    *,
    now=None,
    symbols: list[str] | None = None,
    paths: ScannerPaths | None = None,
    output_dir: Path | None = None,
    kite_client: Any | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    storage = paths or ScannerPaths.from_env(settings.analysis_runs_path)
    storage.ensure_writable()
    scanner = _load_scanner_package()
    implementation = importlib.import_module("kite_scanner.intraday_scanner")
    scan_symbols = (
        implementation.load_symbols()
        if symbols is None
        else list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    )
    if not scan_symbols:
        raise ScannerIntegrationError("The scanner stock universe is empty.")

    if kite_client is None:
        try:
            kite_client = auth_session.create_kite_client(verify_profile=True)
        except KiteAuthenticationError:
            raise ScannerAuthenticationError(
                "The Nexus Kite session is missing or expired; authenticate through Nexus Mobile."
            ) from None

    cached_instruments = _cached_nse_equities(provider, scan_symbols)
    return scanner.run_intraday_scan(
        kite_client,
        now=now,
        instruments=cached_instruments,
        symbols=scan_symbols,
        output_dir=output_dir if output_dir is not None else storage.intraday_archives,
        error_formatter=lambda error: _safe_scanner_error(error, auth_session),
        progress_callback=progress_callback,
    )
