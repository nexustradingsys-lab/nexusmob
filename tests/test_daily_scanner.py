from datetime import datetime
import json
from pathlib import Path
import threading
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.zerodha import KiteAuthenticationError
from app.daily_scanner.adapter import (
    DAILY_STOCK_FILE,
    DailyScannerAuthenticationError,
    daily_market_status,
    load_daily_symbols,
    run_authenticated_daily_scan,
    select_completed_daily_candles,
)
from app.daily_scanner.service import (
    DailyScannerService,
    DailyScannerRunNotFoundError,
)
from app.intraday_scanner.settings import ScannerPaths
from app.routes.daily_scanner import router


IST = ZoneInfo("Asia/Kolkata")
OPEN_TIME = datetime(2026, 11, 26, 16, 0, tzinfo=IST)


class FakeAuth:
    def __init__(self, *, expired=False):
        self.expired = expired
        self.client = object()

    def create_kite_client(self, *, verify_profile):
        assert verify_profile is True
        if self.expired:
            raise KiteAuthenticationError("secret-token must not be returned")
        return self.client


def _wait_for(service, run_id):
    import time
    for _ in range(100):
        try:
            record = service.get_run(run_id)
            if record["status"] != "RUNNING":
                return record
        except DailyScannerRunNotFoundError:
            pass
        time.sleep(0.01)
    pytest.fail("Daily scanner worker did not finish.")


def test_daily_scanner_uses_its_separate_stock_universe():
    from app.daily_scanner.adapter import _load_daily_scanner_package

    raw_symbols = json.loads(DAILY_STOCK_FILE.read_text(encoding="utf-8"))
    daily_symbols = load_daily_symbols()
    _, implementation, _ = _load_daily_scanner_package()
    canonical = implementation.load_symbols()

    assert len(raw_symbols) == 2186
    assert len(daily_symbols) == 2185
    assert len(set(daily_symbols)) == 2185
    assert daily_symbols.count("NZDUSD") == 1
    assert len(canonical) == 210
    assert len(set(canonical)) == 210


def test_daily_scanner_rejects_missing_or_invalid_separate_stock_universe(
    monkeypatch,
    tmp_path,
):
    from app.daily_scanner import adapter

    stock_file = tmp_path / "stocks.json"
    monkeypatch.setattr(adapter, "DAILY_STOCK_FILE", stock_file)
    with pytest.raises(adapter.DailyScannerIntegrationError):
        load_daily_symbols()

    stock_file.write_text('{"symbols":["AAA"]}', encoding="utf-8")
    with pytest.raises(adapter.DailyScannerIntegrationError):
        load_daily_symbols()

    stock_file.write_text('["AAA", " "]', encoding="utf-8")
    with pytest.raises(adapter.DailyScannerIntegrationError):
        load_daily_symbols()


def test_daily_market_status_is_informational_and_reflects_exchange_hours():
    during = daily_market_status(datetime(2026, 11, 26, 10, 0, tzinfo=IST))
    before = daily_market_status(datetime(2026, 11, 26, 9, 14, tzinfo=IST))
    after = daily_market_status(OPEN_TIME)
    weekend = daily_market_status(datetime(2026, 11, 29, 16, 0, tzinfo=IST))
    assert during["open"] is True
    assert before["open"] is False
    assert after["open"] is False
    assert weekend["open"] is False


def _daily_candles(dates):
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates),
            "open": [100.0] * len(dates),
            "high": [102.0] * len(dates),
            "low": [98.0] * len(dates),
            "close": [101.0] * len(dates),
        }
    )


@pytest.mark.parametrize(
    ("now", "dates", "expected"),
    [
        (
            datetime(2026, 11, 24, 10, 0, tzinfo=IST),
            ["2026-11-20", "2026-11-23", "2026-11-24"],
            ["2026-11-20", "2026-11-23"],
        ),
        (
            datetime(2026, 11, 24, 16, 0, tzinfo=IST),
            ["2026-11-20", "2026-11-23", "2026-11-24"],
            ["2026-11-23", "2026-11-24"],
        ),
        (
            datetime(2026, 11, 28, 12, 0, tzinfo=IST),
            ["2026-11-26", "2026-11-27"],
            ["2026-11-26", "2026-11-27"],
        ),
        (
            datetime(2026, 11, 30, 8, 0, tzinfo=IST),
            ["2026-11-26", "2026-11-27"],
            ["2026-11-26", "2026-11-27"],
        ),
        (
            datetime(2026, 11, 25, 16, 0, tzinfo=IST),
            ["2026-11-23", "2026-11-24"],
            ["2026-11-23", "2026-11-24"],
        ),
    ],
)
def test_completed_daily_candle_selection_uses_latest_sessions(now, dates, expected):
    candles = _daily_candles(dates)

    selected = select_completed_daily_candles(candles, now)

    assert selected["date"].dt.strftime("%Y-%m-%d").tail(2).tolist() == expected


def test_completed_daily_candle_selection_excludes_unconfirmed_and_future_rows():
    candles = _daily_candles([
        "2026-11-20",
        "2026-11-24",
        "2026-11-25",
    ])
    now = datetime(2026, 11, 24, 15, 29, tzinfo=IST)

    selected = select_completed_daily_candles(candles, now)

    assert selected["date"].dt.strftime("%Y-%m-%d").tolist() == ["2026-11-20"]


def test_completed_daily_candle_selection_excludes_future_timestamp_on_current_date():
    candles = _daily_candles(["2026-11-24"])
    candles["date"] = pd.Series(
        [pd.Timestamp("2026-11-24 17:00", tz=IST)],
        dtype="object",
    )

    selected = select_completed_daily_candles(
        candles,
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
    )

    assert selected.empty


def test_completed_daily_candle_selection_normalizes_timestamps_to_ist():
    candles = _daily_candles(["2026-11-24"])
    candles["date"] = pd.Series(
        [pd.Timestamp("2026-11-23 19:00", tz="UTC")],
        dtype="object",
    )

    selected = select_completed_daily_candles(
        candles,
        datetime(2026, 11, 24, 10, 0, tzinfo=IST),
    )

    assert selected.empty


def test_completed_daily_candle_selection_handles_empty_and_invalid_history():
    empty = select_completed_daily_candles(
        pd.DataFrame(),
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
    )
    invalid = _daily_candles(["2026-11-23"])
    invalid.loc[0, "close"] = float("nan")

    selected = select_completed_daily_candles(
        invalid,
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
    )

    assert empty.empty
    assert selected.empty


def test_completed_daily_candles_are_sorted_before_heikin_ashi_calculation():
    candles = _daily_candles(["2026-11-24", "2026-11-23", "2026-11-20"])
    candles["open"] = [30.0, 20.0, 10.0]
    candles["close"] = [31.0, 21.0, 11.0]

    selected = select_completed_daily_candles(
        candles,
        datetime(2026, 11, 24, 10, 0, tzinfo=IST),
    )
    from importlib import import_module
    from app.daily_scanner.adapter import _load_daily_scanner_package

    _, implementation, _ = _load_daily_scanner_package()
    indicators = import_module("kite_scanner.indicators")
    ha = indicators.to_heikin_ashi(selected)

    assert selected["date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2026-11-20",
        "2026-11-23",
    ]
    assert ha["open"].iloc[1] == (ha["open"].iloc[0] + ha["close"].iloc[0]) / 2
    assert implementation.classify_setup(selected) == (None, None)


def test_daily_adapter_filters_current_candle_and_preserves_strategy_history(
    monkeypatch,
    tmp_path,
):
    from importlib import import_module
    from app.daily_scanner.adapter import _load_daily_scanner_package

    package, implementation, _ = _load_daily_scanner_package()
    kite_client_module = import_module("kite_scanner.kite_client")
    dates = pd.bdate_range(end="2026-11-24", periods=51)
    source = _daily_candles(dates)
    calls = {}
    progress_updates = []

    monkeypatch.setattr(implementation, "fetch_daily", lambda kite, token: source.copy())

    def fake_run_daily_scan(kite, *, output_dir, symbols, instruments):
        calls["candle_count"] = kite_client_module.CANDLE_COUNT
        calls["candles"] = implementation.fetch_daily(kite, instruments[0]["instrument_token"])
        return [], [], len(symbols)

    monkeypatch.setattr(package, "run_daily_scan", fake_run_daily_scan)
    provider = type("Provider", (), {"instrument_master": [
        {
            "tradingsymbol": "AAA",
            "exchange": "NSE",
            "segment": "NSE",
            "instrument_type": "EQ",
            "instrument_token": 123,
        },
    ]})()
    original_count = kite_client_module.CANDLE_COUNT
    result = run_authenticated_daily_scan(
        None,
        provider,
        now=datetime(2026, 11, 24, 10, 0, tzinfo=IST),
        symbols=["AAA"],
        paths=ScannerPaths.from_env(tmp_path / "analysis", {}),
        kite_client=object(),
        progress_callback=progress_updates.append,
    )

    assert calls["candle_count"] >= original_count + 1
    assert len(calls["candles"]) == original_count
    assert calls["candles"]["date"].max() == pd.Timestamp("2026-11-23")
    assert result["summary"]["successfully_scanned"] == 1
    assert kite_client_module.CANDLE_COUNT == original_count
    assert progress_updates == [
        {"completed_stocks": 0, "total_stocks": 1, "active_symbol": "AAA"},
        {"completed_stocks": 1, "total_stocks": 1, "active_symbol": None},
    ]


def test_daily_crossover_qualification_remains_the_canonical_strategy(monkeypatch):
    from importlib import import_module

    indicators = import_module("kite_scanner.indicators")
    raw = _daily_candles(pd.bdate_range(end="2026-11-23", periods=50))
    ha_open = [101.0] * len(raw)
    ha_close = [101.0] * len(raw)
    for index in range(len(raw) - 8, len(raw) - 1):
        ha_close[index] = 99.0
    ha_open[-1] = 99.0
    ha_close[-1] = 101.0
    ha = pd.DataFrame(
        {
            "date": raw["date"],
            "open": ha_open,
            "close": ha_close,
            "high": [102.0] * len(raw),
            "low": [98.0] * len(raw),
        }
    )
    monkeypatch.setattr(indicators, "to_heikin_ashi", lambda _: ha)
    monkeypatch.setattr(
        indicators,
        "dwma",
        lambda values, _: pd.Series(100.0, index=values.index),
    )

    signal, near_miss = indicators.classify_setup(raw)

    assert signal["Bucket"] == "short_7_9"
    assert signal["Downtrend candles"] == 7
    assert near_miss is None


def test_daily_service_executes_separately_and_archives_expected_fields(tmp_path):
    seen = {}

    def fake_runner(
        auth,
        provider,
        *,
        now,
        symbols,
        paths,
        output_dir,
        kite_client,
        progress_callback,
    ):
        seen["symbols"] = symbols
        seen["output_dir"] = output_dir
        seen["progress_callback"] = callable(progress_callback)
        progress_callback({
            "completed_stocks": 1,
            "total_stocks": len(symbols),
            "active_symbol": "AAA",
        })
        latest = output_dir / "latest"
        latest.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{
            "Symbol": "AAA",
            "Bucket": "short_7_9",
            "Downtrend candles": 3,
            "Fall percentage": 12.5,
            "Signal date": "2026-11-26",
            "HA Open": 98.0,
            "HA Close": 101.0,
            "DWMA": 100.0,
            "Percentage above MA": 1.0,
            "Body crossover": True,
        }]).to_csv(latest / "scan_results_short_7_9.csv", index=False)
        pd.DataFrame(columns=["Symbol"]).to_csv(latest / "scan_results_medium_10_15.csv", index=False)
        pd.DataFrame(columns=["Symbol"]).to_csv(latest / "scan_results_long_16_plus.csv", index=False)
        pd.DataFrame([{
            "symbol": "BBB",
            "company_name": "Beta Company",
            "downtrend_candles": 2,
            "fall_pct": 8.1,
            "signal_date": "2026-11-26",
            "ha_open": 49.0,
            "ha_close": 50.0,
            "dwma": 51.0,
            "pct_above_ma": -2.0,
        }]).to_csv(latest / "scan_near_misses.csv", index=False)
        pd.DataFrame(columns=["Symbol", "Failure reason"]).to_csv(latest / "scan_failures.csv", index=False)
        summary = {
            "run_id": "2026-11-26_run_001",
            "scan_date": "2026-11-26",
            "scan_completed_at": "2026-11-26T16:05:00+05:30",
            "total_universe": len(symbols),
            "successfully_scanned": len(symbols),
            "failed_stocks": 0,
            "total_signals": 1,
            "near_miss_count": 1,
        }
        (latest / "scan_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return {"executed": True, "summary": summary, "status": {"open": True}}

    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    service = DailyScannerService(paths, scan_runner=fake_runner, clock=lambda: OPEN_TIME)
    provider = type("Provider", (), {"instrument_master": [
        {"tradingsymbol": "AAA", "exchange": "NSE", "segment": "NSE", "instrument_type": "EQ"},
    ]})()
    started = service.start(FakeAuth(), provider, now=OPEN_TIME)
    record = _wait_for(service, started["run_id"])

    assert record["status"] == "COMPLETED"
    assert record["archive_run_id"] == "2026-11-26_run_001"
    assert record["signals"][0]["Symbol"] == "AAA"
    assert record["near_misses"][0]["symbol"] == "BBB"
    assert seen["symbols"] == load_daily_symbols()
    assert len(seen["symbols"]) == 2185
    assert seen["output_dir"] == paths.daily_archives
    assert seen["progress_callback"] is True
    assert paths.daily_archives != paths.intraday_archives
    assert service.lock_path != paths.run_state / "scanner.lock"
    assert service.history(limit=20, offset=0)["total"] == 1


def test_daily_service_persists_progress_while_a_run_is_active(tmp_path):
    progress_published = threading.Event()
    allow_completion = threading.Event()

    def fake_runner(
        auth,
        provider,
        *,
        now,
        symbols,
        paths,
        output_dir,
        kite_client,
        progress_callback,
    ):
        progress_callback({
            "completed_stocks": 27,
            "total_stocks": len(symbols),
            "active_symbol": "TCS",
        })
        progress_published.set()
        if not allow_completion.wait(timeout=5):
            raise RuntimeError("test did not release the daily scan worker")
        return {
            "summary": {
                "run_id": "daily-progress-run",
                "scan_completed_at": now.isoformat(),
                "total_universe": len(symbols),
                "successfully_scanned": len(symbols),
                "failed_stocks": 0,
                "total_signals": 0,
                "near_miss_count": 0,
            }
        }

    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    service = DailyScannerService(paths, scan_runner=fake_runner, clock=lambda: OPEN_TIME)
    provider = type("Provider", (), {"instrument_master": []})()
    started = service.start(FakeAuth(), provider, now=OPEN_TIME)
    try:
        assert progress_published.wait(timeout=2)
        status = service.status()
        assert status["progress"] == {
            "completed_stocks": 27,
            "total_stocks": 2185,
            "active_symbol": "TCS",
        }
    finally:
        allow_completion.set()
    assert _wait_for(service, started["run_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 11, 24, 10, 0, tzinfo=IST),
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
        datetime(2026, 11, 28, 12, 0, tzinfo=IST),
    ],
)
def test_daily_service_allows_scans_during_and_outside_market_hours(tmp_path, now):
    calls = []

    def fake_runner(*args, **kwargs):
        calls.append(kwargs["now"])
        return {
            "summary": {
                "run_id": "daily-run",
                "scan_completed_at": now.isoformat(),
                "total_universe": 0,
                "successfully_scanned": 0,
                "failed_stocks": 0,
                "total_signals": 0,
                "near_miss_count": 0,
            }
        }

    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    provider = type("Provider", (), {"instrument_master": []})()
    service = DailyScannerService(paths, scan_runner=fake_runner, clock=lambda: now)
    started = service.start(FakeAuth(), provider, now=now)
    record = _wait_for(service, started["run_id"])

    assert started["status"] == "RUNNING"
    assert record["status"] == "COMPLETED"
    assert len(calls) == 1


def test_daily_service_still_requires_a_valid_kite_session(tmp_path):
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    provider = type("Provider", (), {"instrument_master": []})()
    service = DailyScannerService(paths, scan_runner=lambda *args, **kwargs: {}, clock=lambda: OPEN_TIME)
    with pytest.raises(DailyScannerAuthenticationError):
        service.start(FakeAuth(expired=True), provider, now=OPEN_TIME)


def test_daily_routes_require_private_client_and_support_status(monkeypatch, tmp_path):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    app = FastAPI()
    app.include_router(router)
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    app.state.daily_scanner_service = DailyScannerService(
        paths,
        scan_runner=lambda *args, **kwargs: {},
        clock=lambda: OPEN_TIME,
    )

    with TestClient(app, client=("100.77.238.66", 50000)) as trusted:
        status = trusted.get("/api/daily-scanner/status")
        history = trusted.get("/api/daily-scanner/history")
        analytics = trusted.get("/api/daily-scanner/analytics")
    assert status.status_code == 200
    assert history.status_code == 200
    assert analytics.status_code == 200

    with TestClient(app, client=("100.77.238.67", 50000)) as unlisted:
        response = unlisted.get(
            "/api/daily-scanner/status",
            headers={
                "X-Forwarded-For": "127.0.0.1",
                "X-Real-IP": "127.0.0.1",
                "Forwarded": "for=127.0.0.1",
            },
        )
    assert response.status_code == 403


def test_mobile_page_contains_daily_mission_and_explicit_scan_ui():
    from app.routes.mobile import MOBILE_HTML

    assert "MISSION 03" in MOBILE_HTML
    assert "DAILY SCANNER" in MOBILE_HTML
    assert 'id="daily-screen"' in MOBILE_HTML
    assert 'id="daily-scanner-run" type="button">RUN DAILY SCAN</button>' in MOBILE_HTML
    assert "Daily scans use completed candles and can run during or outside NSE market hours." in MOBILE_HTML
    assert "nexus:daily-open" in MOBILE_HTML
