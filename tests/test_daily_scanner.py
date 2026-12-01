from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.zerodha import KiteAuthenticationError
from app.daily_scanner.adapter import (
    DailyScannerAuthenticationError,
    daily_market_status,
    load_daily_symbols,
)
from app.daily_scanner.service import (
    DailyScannerService,
    DailyScannerMarketClosedError,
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


def test_canonical_daily_package_loads_and_stock_universe_has_210_symbols():
    symbols = load_daily_symbols()
    assert len(symbols) == 210
    assert len(set(symbols)) == 210


def test_daily_market_status_closes_before_close_and_allows_after_close():
    before = daily_market_status(datetime(2026, 11, 26, 15, 29, tzinfo=IST))
    after = daily_market_status(OPEN_TIME)
    weekend = daily_market_status(datetime(2026, 11, 29, 16, 0, tzinfo=IST))
    assert before["open"] is False
    assert after["open"] is True
    assert weekend["open"] is False


def test_daily_service_executes_separately_and_archives_expected_fields(tmp_path):
    seen = {}

    def fake_runner(auth, provider, *, now, symbols, paths, output_dir, kite_client):
        seen["symbols"] = symbols
        seen["output_dir"] = output_dir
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
    assert seen["output_dir"] == paths.daily_archives
    assert paths.daily_archives != paths.intraday_archives
    assert service.lock_path != paths.run_state / "scanner.lock"
    assert service.history(limit=20, offset=0)["total"] == 1


def test_daily_service_rejects_market_closed_and_expired_session(tmp_path):
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    provider = type("Provider", (), {"instrument_master": []})()
    service = DailyScannerService(paths, scan_runner=lambda *args, **kwargs: {}, clock=lambda: OPEN_TIME)

    with pytest.raises(DailyScannerMarketClosedError):
        service.start(FakeAuth(), provider, now=datetime(2026, 11, 26, 12, 0, tzinfo=IST))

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
    assert "nexus:daily-open" in MOBILE_HTML
