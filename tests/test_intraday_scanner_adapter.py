from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

from app import intraday_scanner
from app.auth import zerodha
from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError, KiteSessionStore
from app.config import Settings
from app.intraday_scanner.adapter import (
    ScannerAuthenticationError,
    _cached_nse_equities,
    _load_scanner_implementation,
    run_authenticated_intraday_scan,
)
from app.intraday_scanner.service import (
    ScannerMarketClosedError,
    ScannerService,
)
from app.intraday_scanner.settings import ScannerPaths


def _settings(session_path: Path) -> Settings:
    return Settings(
        "nexus-api-key",
        "nexus-api-secret",
        "bootstrap-token",
        Path("archive"),
        "INFO",
        "127.0.0.1",
        8000,
        5,
        1,
        session_path,
    )


def _instrument(symbol, *, exchange="NSE", segment="NSE", instrument_type="EQ"):
    return {
        "tradingsymbol": symbol,
        "name": f"{symbol} Company",
        "exchange": exchange,
        "segment": segment,
        "instrument_type": instrument_type,
        "instrument_token": 123,
    }


def test_canonical_scanner_package_loads_in_clean_python_process():
    project_root = Path(__file__).resolve().parents[1]
    scanner_root = Path(
        os.getenv("KITE_SCANNER_SOURCE_PATH")
        or project_root.parent / "kite-scanner"
    ).resolve()
    script = """
import json
from pathlib import Path
from app.intraday_scanner.adapter import _load_scanner_package

_load_scanner_package()
import kite_scanner.config as config
import kite_scanner.intraday_scanner as scanner

assert callable(scanner.load_symbols)
assert callable(scanner.run_intraday_scan)
assert config.STOCK_FILE.is_file()
assert config.STOCK_FILE.resolve() == (
    Path(scanner.__file__).resolve().parent / "stocks.json"
)
symbols = scanner.load_symbols()
assert symbols
print(json.dumps({
    "module": str(Path(scanner.__file__).resolve()),
    "stock_file": str(config.STOCK_FILE.resolve()),
    "symbol_count": len(symbols),
}))
"""
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(project_root)
    environment["KITE_SCANNER_SOURCE_PATH"] = str(scanner_root)
    environment.pop("KITE_SCANNER_STOCK_FILE", None)
    environment.pop("KITE_SCANNER_LOAD_DOTENV", None)

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    output = json.loads(result.stdout)

    assert Path(output["module"]).resolve() == (
        scanner_root / "kite_scanner" / "intraday_scanner.py"
    ).resolve()
    assert Path(output["stock_file"]).resolve() == (
        scanner_root / "kite_scanner" / "stocks.json"
    ).resolve()
    assert output["symbol_count"] > 0


def test_cached_instrument_selection_requires_exact_nse_equity():
    provider = type("Provider", (), {
        "instrument_master": [
            _instrument("AAA", exchange="BSE", segment="BSE"),
            _instrument("AAA", instrument_type="FUT"),
            _instrument("AAAB"),
            _instrument("AAA"),
        ]
    })()

    selected = _cached_nse_equities(provider, ["AAA"])

    assert [row["tradingsymbol"] for row in selected] == ["AAA"]
    assert selected[0]["exchange"] == "NSE"
    assert selected[0]["segment"] == "NSE"
    assert selected[0]["instrument_type"] == "EQ"


def test_scan_reuses_nexus_session_and_cached_master_without_reloading_instruments(
    tmp_path,
    monkeypatch,
):
    seen = {}

    class FakeKite:
        def __init__(self, api_key, timeout=None):
            seen["api_key"] = api_key

        def set_access_token(self, token):
            seen["access_token"] = token

        def profile(self):
            seen["profile_verified"] = True
            return {"user_id": "test"}

    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    auth = KiteAuthSession(_settings(tmp_path / "auth" / "session.json"))
    KiteSessionStore(auth.config.auth_session_path).replace({
        "version": 1,
        "access_token": "persisted-mobile-token",
    })
    provider = type("Provider", (), {
        "instrument_master": [
            _instrument("AAA", exchange="BSE", segment="BSE"),
            _instrument("AAAB"),
            _instrument("AAA"),
        ]
    })()
    paths = ScannerPaths.from_env(tmp_path / "analysis")
    implementation = _load_scanner_implementation()

    def fake_scan(kite, **kwargs):
        seen["kite"] = kite
        seen["kwargs"] = kwargs
        return {
            "executed": True,
            "summary": {"unique_signal_stocks": 0},
            "credentials": None,
        }

    monkeypatch.setattr(
        implementation,
        "load_symbols",
        lambda: pytest.fail("The provided symbol list must not be reloaded."),
    )
    monkeypatch.setattr(implementation, "run_intraday_scan", fake_scan)

    result = run_authenticated_intraday_scan(
        auth,
        provider,
        symbols=["AAA"],
        paths=paths,
    )

    assert result["executed"] is True
    assert seen["profile_verified"] is True
    assert seen["access_token"] == "persisted-mobile-token"
    assert seen["kwargs"]["instruments"] == [provider.instrument_master[-1]]
    assert seen["kwargs"]["symbols"] == ["AAA"]
    assert seen["kwargs"]["output_dir"] == paths.intraday_archives
    sanitized = seen["kwargs"]["error_formatter"](
        RuntimeError(
            "persisted-mobile-token nexus-api-secret nexus-api-key bootstrap-token"
        )
    )
    assert "persisted-mobile-token" not in sanitized
    assert "nexus-api-secret" not in sanitized
    assert "nexus-api-key" not in sanitized
    assert "bootstrap-token" not in sanitized
    assert "persisted-mobile-token" not in repr(result)
    assert "nexus-api-secret" not in repr(result)


def test_service_loads_symbols_once_through_the_adapter(tmp_path, monkeypatch):
    calls = []

    def load_symbols():
        calls.append(True)
        return ["AAA"]

    monkeypatch.setattr(
        "app.intraday_scanner.service.load_scanner_symbols",
        load_symbols,
    )
    monkeypatch.setattr(
        "app.intraday_scanner.service.scanner_market_status",
        lambda now: {"open": False, "reason": "test"},
    )

    class FakeAuth:
        def create_kite_client(self, *, verify_profile):
            assert verify_profile is True
            return object()

    service = ScannerService(
        ScannerPaths.from_env(tmp_path / "analysis", {}),
        scan_runner=lambda *args, **kwargs: pytest.fail(
            "A closed market must not start a scan."
        ),
    )

    with pytest.raises(ScannerMarketClosedError):
        service.start(FakeAuth(), object())

    assert calls == [True]


def test_public_package_interface_runs_intraday_scanner_with_cached_inputs(tmp_path):
    package = intraday_scanner.adapter._load_scanner_package()
    tz = ZoneInfo("Asia/Kolkata")
    candles = []
    for day, count in (("2026-11-19", 19), ("2026-11-20", 7)):
        start = datetime.fromisoformat(f"{day}T09:15:00").replace(tzinfo=tz)
        for index in range(count):
            timestamp = start + timedelta(minutes=15 * index)
            candles.append({
                "date": timestamp,
                "open": 100.0,
                "high": 102.0,
                "low": 98.0,
                "close": 100.0,
                "volume": 100,
            })

    class FakeKite:
        def historical_data(self, token, start, end, interval):
            assert token == 123
            assert interval == "15minute"
            return candles

    result = package.run_intraday_scan(
        FakeKite(),
        now=datetime(2026, 11, 20, 11, 0, tzinfo=tz),
        instruments=[_instrument("AAA")],
        symbols=["AAA"],
        output_dir=tmp_path,
    )

    assert result["executed"] is True
    assert result["summary"]["total_universe"] == 1
    assert result["summary"]["successfully_scanned"] == 1
    assert result["summary"]["successfully_evaluated"] == 1
    assert result["summary"]["historical_candles_retrieved"] == 26
    assert (tmp_path / "latest" / "intraday_signals.csv").is_file()
    assert (tmp_path / "analytics" / "intraday_session_history.csv").is_file()


def test_expired_nexus_session_returns_safe_login_guidance(tmp_path):
    class ExpiredAuth:
        def create_kite_client(self, *, verify_profile):
            assert verify_profile is True
            raise KiteAuthenticationError(
                "expired-secret-token nexus-api-secret"
            )

    provider = type("Provider", (), {
        "instrument_master": [_instrument("AAA")]
    })()
    paths = ScannerPaths.from_env(tmp_path / "analysis")

    with pytest.raises(ScannerAuthenticationError) as error:
        run_authenticated_intraday_scan(
            ExpiredAuth(),
            provider,
            symbols=["AAA"],
            paths=paths,
        )

    assert str(error.value) == (
        "The Nexus Kite session is missing or expired; authenticate through Nexus Mobile."
    )
    assert "expired-secret-token" not in str(error.value)
    assert "nexus-api-secret" not in str(error.value)


def test_scanner_paths_are_persistent_scoped_and_writable(tmp_path):
    analysis_root = tmp_path / "persistent-analysis"
    paths = ScannerPaths.from_env(analysis_root)

    paths.ensure_writable()

    for path in (paths.daily_archives, paths.intraday_archives, paths.run_state, paths.logs):
        assert path.is_dir()
        assert path.is_relative_to(analysis_root.resolve())


def test_scanner_paths_reject_ephemeral_or_external_overrides(tmp_path):
    analysis_root = tmp_path / "persistent-analysis"
    with pytest.raises(ValueError, match="under ANALYSIS_RUNS_PATH"):
        ScannerPaths.from_env(
            analysis_root,
            {"KITE_SCANNER_INTRADAY_ARCHIVE_PATH": str(tmp_path / "ephemeral")},
        )


def test_scanner_storage_permission_failure_is_reported(tmp_path, monkeypatch):
    paths = ScannerPaths.from_env(tmp_path / "persistent-analysis", {})

    def deny_write(*args, **kwargs):
        raise PermissionError("write denied")

    monkeypatch.setattr("app.intraday_scanner.settings.tempfile.NamedTemporaryFile", deny_write)

    with pytest.raises(PermissionError, match="write denied"):
        paths.ensure_writable()
