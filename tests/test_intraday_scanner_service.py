from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from zoneinfo import ZoneInfo
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd
import pytest

from app.auth.zerodha import KiteAuthenticationError
from app.intraday_scanner.adapter import ScannerAuthenticationError
from app.intraday_scanner.service import (
    ScannerMarketClosedError,
    ScannerRunLockedError,
    ScannerRunNotFoundError,
    ScannerService,
    _atomic_json,
    _file_lock,
)
from app.intraday_scanner.settings import ScannerPaths
from app.routes.intraday_scanner import router


IST = ZoneInfo("Asia/Kolkata")
OPEN_TIME = datetime(2026, 11, 20, 11, 0, tzinfo=IST)
SETUP_CONFIRMATION = {
    "setup_candle_date": "2026-11-20",
    "setup_candle_time": "2026-11-20T09:30:00+05:30",
    "setup_ha_open": 99.1,
    "setup_ha_high": 102.2,
    "setup_ha_low": 98.4,
    "setup_ha_close": 101.7,
    "setup_dwma": 100.2,
    "confirmation_candle_date": "2026-11-20",
    "confirmation_candle_time": "2026-11-20T09:45:00+05:30",
    "confirmation_ha_open": 100.5,
    "confirmation_ha_high": 104.1,
    "confirmation_ha_low": 99.9,
    "confirmation_ha_close": 103.4,
    "confirmation_dwma": 100.7,
    "confirmation_minus_setup_high_points": 1.9,
    "confirmation_minus_setup_high_pct": 1.86,
    "direction": "LONG",
    "breakout_points": 1.9,
    "breakout_pct": 1.86,
    "confirmation_basis": "HA_WICK",
    "confirmation_minus_setup_low_points": None,
    "confirmation_minus_setup_low_pct": None,
}


class FakeAuth:
    def __init__(self, *, expired: bool = False):
        self.expired = expired
        self.client = object()

    def create_kite_client(self, *, verify_profile: bool):
        assert verify_profile is True
        if self.expired:
            raise KiteAuthenticationError("secret-token must not be returned")
        return self.client


class FakeScannerRunner:
    def __init__(
        self,
        *,
        candidates: list[dict] | None = None,
        pairs: list[dict] | None = None,
        api_failures: int = 0,
        block: tuple | None = None,
    ):
        self.candidates = candidates or []
        self.pairs = pairs if pairs is not None else (
            [dict(SETUP_CONFIRMATION, scan_date="2026-11-20", symbol="AAA",
                  company_name="Alpha Company", candle_time=SETUP_CONFIRMATION["confirmation_candle_time"])]
            if self.candidates else []
        )
        self.api_failures = api_failures
        self.block = block
        self.calls = 0

    def __call__(
        self,
        auth_session,
        provider,
        *,
        now,
        symbols,
        paths,
        output_dir,
        kite_client,
        progress_callback,
    ):
        self.calls += 1
        assert kite_client is auth_session.client
        if self.block:
            entered, release = self.block
            entered.set()
            assert release.wait(5)
        if progress_callback:
            progress_callback({
                "completed_stocks": len(symbols),
                "total_stocks": len(symbols),
                "active_symbol": None,
            })
        failed = self.api_failures > 0
        scanned = len(symbols) - self.api_failures
        failures = (
            [{"symbol": "AAA", "failure_reason": "Kite request failed"}]
            if failed else []
        )
        canonical_id = f"{now.date().isoformat()}_run_001"
        summary = {
            "run_id": canonical_id,
            "scan_date": now.date().isoformat(),
            "scan_started_at": now.isoformat(),
            "scan_completed_at": now.isoformat(),
            "total_universe": len(symbols),
            "successfully_scanned": scanned,
            "failed_stocks": len(failures),
            "insufficient_history": 3,
            "unique_signal_stocks": len(self.candidates),
            "total_signal_candles": len(self.pairs),
            "successfully_evaluated": scanned - 3,
            "api_failures": self.api_failures,
            "long_signal_stocks": len({
                row["symbol"] for row in self.candidates
                if row.get("direction") == "LONG"
            }),
            "short_signal_stocks": len({
                row["symbol"] for row in self.candidates
                if row.get("direction") == "SHORT"
            }),
            "long_signal_candles": sum(
                row.get("direction") == "LONG" for row in self.pairs
            ),
            "short_signal_candles": sum(
                row.get("direction") == "SHORT" for row in self.pairs
            ),
        }
        archive_dir = output_dir / "history" / summary["scan_date"] / "run_001"
        archive_dir.mkdir(parents=True, exist_ok=True)
        candidate_columns = list(dict.fromkeys([
            "scan_date", "symbol", "company_name", "total_signal_candles",
            "latest_signal_time", "setup_candle_time", "confirmation_candle_time",
            *SETUP_CONFIRMATION.keys(),
        ]))
        pair_columns = [
            "scan_date", "symbol", "company_name", "candle_time",
            *SETUP_CONFIRMATION.keys(),
        ]
        pd.DataFrame(self.candidates, columns=candidate_columns).to_csv(
            archive_dir / "intraday_stock_summary.csv", index=False
        )
        pd.DataFrame(self.pairs, columns=pair_columns).to_csv(
            archive_dir / "intraday_signals.csv", index=False
        )
        pd.DataFrame(failures, columns=["symbol", "failure_reason"]).to_csv(
            archive_dir / "intraday_failures.csv", index=False
        )
        return {
            "executed": True,
            "summary": summary,
            "status": {"open": True, "scan_date": summary["scan_date"]},
            "diagnostics": [
                {"Symbol": symbol, "Total candles fetched": 27}
                for symbol in symbols[:3]
            ],
        }


def _candidate():
    return {
        **SETUP_CONFIRMATION,
        "scan_date": "2026-11-20",
        "symbol": "AAA",
        "company_name": "Alpha Company",
        "total_signal_candles": 1,
        "latest_signal_time": SETUP_CONFIRMATION["confirmation_candle_time"],
        "setup_candle_time": SETUP_CONFIRMATION["setup_candle_time"],
        "confirmation_candle_time": SETUP_CONFIRMATION["confirmation_candle_time"],
    }


def _service(tmp_path: Path, runner, *, clock=OPEN_TIME) -> ScannerService:
    return ScannerService(
        ScannerPaths.from_env(tmp_path / "analysis", {}),
        scan_runner=runner,
        clock=lambda: clock,
    )


def _wait_for(service: ScannerService, run_id: str, expected: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        record = service.get_run(run_id)
        if record["status"] == expected:
            return record
        time.sleep(0.01)
    raise AssertionError(f"Run {run_id} did not reach {expected}.")


def _wait_for_lock_release(service: ScannerService) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with _file_lock(service.lock_path):
                return
        except ScannerRunLockedError:
            time.sleep(0.01)
    raise AssertionError("Scanner worker did not release its run lock.")


def test_background_run_persists_archive_and_exact_candle_pair(tmp_path):
    runner = FakeScannerRunner(candidates=[_candidate()])
    service = _service(tmp_path, runner)

    started = service.start(FakeAuth(), object())
    assert started["status"] == "RUNNING"
    record = _wait_for(service, started["run_id"], "COMPLETED")

    assert record["universe_size"] == 210
    assert record["successfully_evaluated"] == 207
    assert record["qualifying_stock_count"] == 1
    assert record["qualifying_candle_pair_count"] == 1
    assert record["long_signal_stocks"] == 1
    assert record["short_signal_stocks"] == 0
    assert record["long_signal_candles"] == 1
    assert record["short_signal_candles"] == 0
    assert record["candidates"][0]["direction"] == "LONG"
    assert record["candle_pairs"][0]["direction"] == "LONG"
    assert record["candidates"][0]["confirmation_basis"] == "HA_WICK"
    assert record["candle_pairs"][0]["confirmation_basis"] == "HA_WICK"
    assert record["candle_pairs"][0]["setup_candle_time"] == SETUP_CONFIRMATION["setup_candle_time"]
    assert record["candle_pairs"][0]["setup_ha_open"] == SETUP_CONFIRMATION["setup_ha_open"]
    assert record["candle_pairs"][0]["setup_dwma"] == SETUP_CONFIRMATION["setup_dwma"]
    assert record["candle_pairs"][0]["confirmation_candle_time"] == SETUP_CONFIRMATION["confirmation_candle_time"]
    assert record["candle_pairs"][0]["confirmation_ha_close"] == SETUP_CONFIRMATION["confirmation_ha_close"]
    assert record["candle_pairs"][0]["confirmation_dwma"] == SETUP_CONFIRMATION["confirmation_dwma"]
    assert service.latest()["run_id"] == started["run_id"]
    assert service.get_run(started["run_id"]) == record
    assert service.history(limit=1, offset=0)["runs"][0]["run_id"] == started["run_id"]


def test_duplicate_runs_return_active_run_and_hold_cross_process_lock(tmp_path):
    entered, release = threading.Event(), threading.Event()
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    first = ScannerService(paths, scan_runner=FakeScannerRunner(block=(entered, release)), clock=lambda: OPEN_TIME)
    closed_time = datetime(2026, 11, 21, 11, 0, tzinfo=IST)
    second = ScannerService(paths, scan_runner=FakeScannerRunner(), clock=lambda: closed_time)
    auth = FakeAuth()
    started = first.start(auth, object())
    assert entered.wait(2)

    duplicate = second.start(auth, object())

    assert duplicate["run_id"] == started["run_id"]
    assert duplicate["already_running"] is True
    release.set()
    _wait_for(first, started["run_id"], "COMPLETED")


def test_cross_process_lock_prevents_concurrent_acquisition(tmp_path):
    lock_path = tmp_path / "scanner.lock"
    ready = tmp_path / "lock-held"
    release = tmp_path / "release-lock"
    code = (
        "from pathlib import Path; import sys, time; "
        "from app.intraday_scanner.service import _file_lock; "
        "lock, ready, release = map(Path, sys.argv[1:]); "
        "ctx = _file_lock(lock); ctx.__enter__(); ready.touch(); "
        "while_wait = True\n"
        "while while_wait and not release.exists(): time.sleep(0.01)\n"
        "ctx.__exit__(None, None, None)"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path), str(ready), str(release)],
        env=environment,
        cwd=Path(__file__).resolve().parents[1],
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not ready.exists():
            time.sleep(0.01)
        assert ready.exists()
        with pytest.raises(ScannerRunLockedError):
            with _file_lock(lock_path):
                raise AssertionError("lock unexpectedly acquired")
    finally:
        release.touch()
        process.wait(timeout=5)
    assert process.returncode == 0


def test_stale_lock_and_interrupted_run_are_recovered_on_restart(tmp_path):
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    runs_dir = paths.run_state / "runs"
    runs_dir.mkdir(parents=True)
    paths.run_state.mkdir(parents=True, exist_ok=True)
    (paths.run_state / "scanner.lock").touch()
    run_id = "a" * 32
    _atomic_json(runs_dir / f"{run_id}.json", {
        "run_id": run_id,
        "status": "RUNNING",
        "started_at": OPEN_TIME.isoformat(),
        "finished_at": None,
        "progress": {"completed_stocks": 15, "total_stocks": 210},
    })

    service = ScannerService(paths, scan_runner=FakeScannerRunner(), clock=lambda: OPEN_TIME)

    record = service.get_run(run_id)
    assert record["status"] == "FAILED"
    assert record["finished_at"] == OPEN_TIME.isoformat()
    assert "Application stopped" in record["failure_reason"]


def test_authentication_expiry_is_safe_and_does_not_create_run(tmp_path):
    service = _service(tmp_path, FakeScannerRunner())

    with pytest.raises(ScannerAuthenticationError):
        service.start(FakeAuth(expired=True), object())

    assert service.history(limit=10, offset=0)["total"] == 0


def test_market_closed_does_not_start_or_archive_a_run(tmp_path):
    closed_time = datetime(2026, 11, 21, 11, 0, tzinfo=IST)
    service = _service(tmp_path, FakeScannerRunner(), clock=closed_time)

    with pytest.raises(ScannerMarketClosedError):
        service.start(FakeAuth(), object())

    assert service.history(limit=10, offset=0)["total"] == 0


def test_no_candidate_scan_is_completed_and_persisted(tmp_path):
    service = _service(tmp_path, FakeScannerRunner())

    started = service.start(FakeAuth(), object())
    record = _wait_for(service, started["run_id"], "COMPLETED")

    assert record["qualifying_stock_count"] == 0
    assert record["qualifying_candle_pair_count"] == 0
    assert record["candidates"] == []
    assert record["candle_pairs"] == []
    assert service.latest()["run_id"] == started["run_id"]


def test_api_failures_mark_run_failed_without_replacing_previous_success(tmp_path):
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    service = ScannerService(paths, scan_runner=FakeScannerRunner(), clock=lambda: OPEN_TIME)
    first = service.start(FakeAuth(), object())
    _wait_for(service, first["run_id"], "COMPLETED")
    _wait_for_lock_release(service)
    latest_before = service.latest()["run_id"]
    service.scan_runner = FakeScannerRunner(api_failures=1)

    second = service.start(FakeAuth(), object())
    failed = _wait_for(service, second["run_id"], "FAILED")

    assert failed["api_failures"] == 1
    assert failed["failure_reason"] == "The scan finished with missing or failed universe data."
    assert service.latest()["run_id"] == latest_before


def test_history_pagination_and_missing_run(tmp_path):
    service = _service(tmp_path, FakeScannerRunner())
    started = service.start(FakeAuth(), object())
    _wait_for(service, started["run_id"], "COMPLETED")

    page = service.history(limit=1, offset=0)

    assert page["total"] == 1
    assert page["runs"][0]["run_id"] == started["run_id"]
    with pytest.raises(ScannerRunNotFoundError):
        service.get_run("invalid")


def _api_app(service, auth):
    app = FastAPI()
    app.include_router(router)
    app.state.intraday_scanner_service = service
    app.state.kite_auth = auth
    app.state.kite_provider = object()
    return app


def _configure_private_client(
    monkeypatch,
    *,
    proxies="127.0.0.1",
):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", proxies)


def test_api_endpoints_start_status_latest_history_and_detail(tmp_path, monkeypatch):
    _configure_private_client(monkeypatch)
    service = _service(tmp_path, FakeScannerRunner(candidates=[_candidate()]))
    with TestClient(_api_app(service, FakeAuth()), client=("127.0.0.1", 50000)) as client:
        response = client.post("/api/intraday-scanner/run")
        assert response.status_code == 200
        run_id = response.json()["run_id"]
        _wait_for(service, run_id, "COMPLETED")

        assert client.get("/api/intraday-scanner/status").json()["current_run"]["status"] == "COMPLETED"
        latest = client.get("/api/intraday-scanner/latest")
        assert latest.status_code == 200
        assert latest.json()["candle_pairs"][0]["setup_ha_high"] == SETUP_CONFIRMATION["setup_ha_high"]
        assert latest.json()["candle_pairs"][0]["direction"] == "LONG"
        assert client.get("/api/intraday-scanner/history?limit=1").json()["total"] == 1
        assert client.get(f"/api/intraday-scanner/history/{run_id}").json()["run_id"] == run_id


def test_legacy_api_records_infer_only_verified_long_candidates(tmp_path):
    service = _service(tmp_path, FakeScannerRunner())
    verified_long = {
        key: value for key, value in SETUP_CONFIRMATION.items()
        if key != "direction"
    }
    unclassified = {
        "symbol": "UNKNOWN",
        "setup_ha_open": None,
        "setup_candle_time": None,
        "confirmation_candle_time": None,
    }
    run_id = "a" * 32
    service._write_record({
        "run_id": run_id,
        "status": "COMPLETED",
        "started_at": OPEN_TIME.isoformat(),
        "candidates": [verified_long, unclassified],
        "candle_pairs": [verified_long, unclassified],
    })

    record = service.get_run(run_id)

    assert record["candidates"][0]["direction"] == "LONG"
    assert record["candle_pairs"][0]["direction"] == "LONG"
    assert record["candidates"][1]["direction"] is None
    assert record["candle_pairs"][1]["direction"] is None


def test_api_auth_expiry_market_closed_and_remote_access_are_safe(tmp_path, monkeypatch):
    _configure_private_client(monkeypatch)
    service = _service(tmp_path, FakeScannerRunner())
    expired_app = _api_app(service, FakeAuth(expired=True))

    with TestClient(expired_app, client=("127.0.0.1", 50000)) as client:
        response = client.post("/api/intraday-scanner/run")
    assert response.status_code == 401
    assert "secret-token" not in response.text

    closed_service = _service(
        tmp_path / "closed",
        FakeScannerRunner(),
        clock=datetime(2026, 11, 21, 11, 0, tzinfo=IST),
    )
    with TestClient(_api_app(closed_service, FakeAuth()), client=("127.0.0.1", 50000)) as client:
        response = client.post("/api/intraday-scanner/run")
    assert response.status_code == 409
    assert closed_service.history(limit=1, offset=0)["total"] == 0

    with TestClient(_api_app(service, FakeAuth()), client=("8.8.8.8", 50000)) as client:
        response = client.post("/api/intraday-scanner/run")
    assert response.status_code == 403


def test_scanner_authorization_rejects_public_clients_on_all_endpoints(tmp_path, monkeypatch):
    _configure_private_client(monkeypatch)
    runner = FakeScannerRunner()
    service = _service(tmp_path, runner)

    with TestClient(_api_app(service, FakeAuth()), client=("8.8.8.8", 50000)) as client:
        responses = [
            client.post("/api/intraday-scanner/run"),
            client.get("/api/intraday-scanner/status"),
            client.get("/api/intraday-scanner/latest"),
            client.get("/api/intraday-scanner/history"),
            client.get("/api/intraday-scanner/history/test-run-id"),
        ]

    assert [response.status_code for response in responses] == [403] * 5
    assert runner.calls == 0
    assert service.history(limit=10, offset=0)["total"] == 0


def test_trusted_tailscale_proxy_can_access_scanner_without_identity_headers(tmp_path, monkeypatch):
    _configure_private_client(monkeypatch, proxies="100.77.238.66")
    service = _service(tmp_path, FakeScannerRunner())

    with TestClient(_api_app(service, FakeAuth()), client=("100.77.238.66", 50000)) as client:
        response = client.get("/api/intraday-scanner/status")

    assert response.status_code == 200


def test_scanner_authorization_fails_closed_for_invalid_proxy_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "not-an-ip")
    service = _service(tmp_path, FakeScannerRunner())

    with TestClient(_api_app(service, FakeAuth()), client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/intraday-scanner/status")

    assert response.status_code == 503


def test_api_responses_never_include_credentials_or_exception_details(tmp_path, monkeypatch):
    _configure_private_client(monkeypatch)
    service = _service(tmp_path, FakeScannerRunner())

    with TestClient(_api_app(service, FakeAuth(expired=True)), client=("127.0.0.1", 50000)) as client:
        response = client.post("/api/intraday-scanner/run")

    payload = response.json()
    assert "secret-token" not in json.dumps(payload)
    assert "Traceback" not in response.text
