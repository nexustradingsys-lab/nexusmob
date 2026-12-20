from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.requests import Request

from app.auth import mission04_operator
from app.auth.private_client import private_auth_client
from app.auth.zerodha import KiteAuthSession
from app.config import Settings
from app.acquisition.kite import ZerodhaMarketDataProvider
from app.main import request_logging
from app.mission04.kite_market_data import (
    KiteReadOnlyMarketDataAdapter,
    _KiteReadOnlyClientView,
)
from app.mission04.market_data_diagnostic import MarketDataDiagnosticResult
from app.routes import mission04_diagnostic


_OPERATOR_TOKEN = "synthetic-operator-token-" + ("x" * 32)
_KITE_KEY = "synthetic-kite-key"
_KITE_SECRET = "synthetic-kite-secret"
_ACCESS_TOKEN = "synthetic-access-token"


def _app(tmp_path: Path) -> FastAPI:
    app = FastAPI()
    app.middleware("http")(request_logging)
    app.include_router(mission04_diagnostic.router)
    app.state.kite_auth = KiteAuthSession(
        Settings(
            "",
            "",
            "",
            Path("archive"),
            "INFO",
            "127.0.0.1",
            8000,
            5,
            1,
            tmp_path / "session.json",
        )
    )
    provider = ZerodhaMarketDataProvider(
        SimpleNamespace(
            instruments=lambda: [
                {
                    "exchange": "NSE",
                    "segment": "INDICES",
                    "instrument_type": "EQ",
                    "tradingsymbol": "NIFTY 50",
                    "instrument_token": 256265,
                }
            ]
        )
    )
    provider.refresh_instruments()
    app.state.kite_provider = provider
    return app


def _configure_operator(monkeypatch, token: str = _OPERATOR_TOKEN) -> None:
    monkeypatch.setattr(mission04_diagnostic, "_DIAGNOSTIC_LOCK", asyncio.Lock())
    monkeypatch.setattr(mission04_diagnostic, "_last_diagnostic_started_at", None)
    monkeypatch.setattr(
        mission04_operator,
        "settings",
        SimpleNamespace(mission04_diagnostic_operator_token=token),
    )
    monkeypatch.setattr(
        mission04_diagnostic,
        "settings",
        SimpleNamespace(
            kite_api_key=_KITE_KEY,
            kite_api_secret=_KITE_SECRET,
            kite_access_token=_ACCESS_TOKEN,
            mission04_diagnostic_operator_token=token,
            request_timeout_seconds=10,
        ),
    )


def _configure_runtime(monkeypatch, tmp_path: Path) -> None:
    calendar_path = tmp_path / "calendar.json"
    calendar_path.write_text("{}", encoding="utf-8")
    values = {
        "MISSION04_CALENDAR_PATH": str(calendar_path),
        "MISSION04_CALENDAR_MAX_AGE_SECONDS": "604800",
        "MISSION04_MASTER_MAX_AGE_SECONDS": "3600",
        "MISSION04_QUOTE_MAX_AGE_SECONDS": "30",
        "MISSION04_QUOTE_CLOCK_SKEW_SECONDS": "1",
        "MISSION04_REGULAR_SESSION_SOURCE_REFERENCE": "synthetic test source",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MISSION04_CANDLE_TIMESTAMP_SEMANTICS", raising=False)
    monkeypatch.delenv("MISSION04_NAIVE_TIMESTAMP_TIMEZONE", raising=False)


def test_runtime_configuration_missing_required_value_fails_closed(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    monkeypatch.delenv("MISSION04_CALENDAR_PATH")

    with pytest.raises(mission04_diagnostic.DiagnosticConfigurationError):
        mission04_diagnostic._runtime_configuration()


def test_runtime_configuration_rejects_invalid_values(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    monkeypatch.setenv("MISSION04_QUOTE_MAX_AGE_SECONDS", "invalid")

    with pytest.raises(
        mission04_diagnostic.DiagnosticConfigurationError,
        match="MISSION04_QUOTE_MAX_AGE_SECONDS",
    ):
        mission04_diagnostic._runtime_configuration()


def test_runtime_configuration_uses_verified_candle_open_semantics(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)

    runtime = mission04_diagnostic._runtime_configuration()

    assert runtime.policy.candle_timestamp_semantics.value == "CANDLE_OPEN"
    assert runtime.policy.naive_timestamp_timezone is None


def test_runtime_configuration_never_extends_calendar_freshness_past_seven_days(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    monkeypatch.setenv("MISSION04_CALENDAR_MAX_AGE_SECONDS", "604801")

    with pytest.raises(
        mission04_diagnostic.DiagnosticConfigurationError,
        match="cannot exceed seven days",
    ):
        mission04_diagnostic._runtime_configuration()


def _diagnostic_result() -> MarketDataDiagnosticResult:
    return MarketDataDiagnosticResult(
        status="VALIDATED",
        live_validation_requested=True,
        authentication_ready=True,
        instrument_master_status="FRESH",
        spot_identity={"tradingsymbol": "NIFTY 50", "instrument_token": 256},
        futures_identity={"tradingsymbol": "SYNTH-NIFTY-MONTHLY"},
        tick_size_policy_status="MATCHED",
        latest_completed_spot_candle=None,
        candle_timestamp_interpretation="UNVERIFIED",
        futures_quote=None,
        candidate_signal=None,
        candle_validation=None,
        errors=(_OPERATOR_TOKEN, _KITE_KEY, _KITE_SECRET, _ACCESS_TOKEN),
    )


def _record_unexpected_call(called, *args, **kwargs):
    called.append((args, kwargs))
    return _diagnostic_result()


def _return_diagnostic(*args, **kwargs):
    assert args
    assert kwargs
    return _diagnostic_result()


def _record_diagnostic_call(called, *args, **kwargs):
    assert args
    assert kwargs
    called.append(True)
    return _diagnostic_result()


def test_diagnostic_requires_operator_token_in_addition_to_private_network(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    called = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: _record_unexpected_call(called, *args, **kwargs),
    )

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        missing = client.post("/api/mission04/market-data/diagnostic")
        incorrect = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": "Bearer incorrect"},
        )
        malformed = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": "Basic not-a-bearer"},
        )
        duplicate = client.post(
            "/api/mission04/market-data/diagnostic",
            headers=[
                ("Authorization", f"Bearer {_OPERATOR_TOKEN}"),
                ("Authorization", "Bearer conflicting-token"),
            ],
        )

    assert missing.status_code == 401
    assert incorrect.status_code == 401
    assert malformed.status_code == 401
    assert duplicate.status_code == 401
    assert called == []


def test_error_responses_are_no_store_and_do_not_echo_request_headers(
    monkeypatch, tmp_path, caplog
):
    _configure_operator(monkeypatch)
    caplog.set_level(logging.INFO, logger="nexus_mobile.request")
    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"X-Request-ID": _OPERATOR_TOKEN},
        )

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-request-id"] != _OPERATOR_TOKEN
    assert _OPERATOR_TOKEN not in response.text
    assert _OPERATOR_TOKEN not in caplog.text


def test_diagnostic_rejects_non_private_clients_before_processing(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    called = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: _record_unexpected_call(called, *args, **kwargs),
    )

    with TestClient(_app(tmp_path), client=("8.8.8.8", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={
                "Authorization": f"Bearer {_OPERATOR_TOKEN}",
                "X-Forwarded-For": "127.0.0.1",
                "X-Real-IP": "127.0.0.1",
            },
        )

    assert response.status_code == 403
    assert called == []


def test_private_proxy_trust_is_explicit_and_forwarded_headers_are_not_used(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.64.0.2")
    called = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: _record_unexpected_call(called, *args, **kwargs),
    )

    with TestClient(_app(tmp_path), client=("100.64.0.2", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={
                "Authorization": f"Bearer {_OPERATOR_TOKEN}",
                "X-Forwarded-For": "100.100.10.20",
            },
        )

    assert response.status_code == 503
    assert called == []


def test_malformed_proxy_allowlist_fails_closed(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "not-an-ip")

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 503


def test_missing_client_address_fails_closed(monkeypatch):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    request = Request({"type": "http", "headers": [], "client": None})

    with pytest.raises(HTTPException) as error:
        private_auth_client(request)

    assert error.value.status_code == 403


def test_ipv6_loopback_is_accepted_by_private_network_guard(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        _return_diagnostic,
    )

    with TestClient(_app(tmp_path), client=("::1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 200


def test_ipv4_private_client_is_accepted_by_private_network_guard(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        _return_diagnostic,
    )

    with TestClient(_app(tmp_path), client=("10.4.5.6", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 200


def test_unconfigured_operator_token_disables_route(monkeypatch, tmp_path):
    _configure_operator(monkeypatch, token="")
    called = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: _record_unexpected_call(called, *args, **kwargs),
    )

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 503
    assert called == []


def test_short_operator_token_disables_route(monkeypatch, tmp_path):
    _configure_operator(monkeypatch, token="x" * 31)

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {'x' * 31}"},
        )

    assert response.status_code == 503


def test_unbounded_kite_timeout_disables_diagnostic(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    mission04_diagnostic.settings.request_timeout_seconds = 16
    calls = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: _record_diagnostic_call(
            calls, *args, **kwargs
        ),
    )

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 503
    assert calls == []


def test_explicit_post_returns_redacted_report_without_extra_input(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    calls = []

    def run(adapter, calendar, **kwargs):
        assert isinstance(adapter, KiteReadOnlyMarketDataAdapter)
        assert adapter._prepared_master is not None
        assert adapter._prepared_master.prepared_registry is not None
        assert calendar is not None
        assert kwargs["authentication_baseline_at"] == kwargs["checked_at"]
        calls.append(True)
        return _diagnostic_result()

    monkeypatch.setattr(mission04_diagnostic, "run_market_data_diagnostic", run)

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )
        query_response = client.post(
            "/api/mission04/market-data/diagnostic?instrument_token=123",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )
        body_response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
            json={"url": "https://invalid.example", "instrument_token": 123},
        )
        oversized_response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
            content=b"x" * 1_000_000,
        )
        get_response = client.get("/api/mission04/market-data/diagnostic")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["stage_timings_ms"]["snapshot_acquisition"] >= 0
    assert response.json()["spot_identity"]["tradingsymbol"] == "NIFTY 50"
    body = response.text
    for secret in (_OPERATOR_TOKEN, _KITE_KEY, _KITE_SECRET, _ACCESS_TOKEN):
        assert secret not in body
    assert query_response.status_code == 422
    assert body_response.status_code == 422
    assert oversized_response.status_code == 422
    assert get_response.status_code == 405
    assert calls == [True]


def test_diagnostic_fails_closed_when_shared_master_snapshot_is_empty(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    app = _app(tmp_path)
    app.state.kite_provider = SimpleNamespace(
        snapshot_prepared_mission04_master=lambda: None
    )
    calls = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: calls.append(True),
    )

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 503
    assert "shared Kite instrument-master snapshot" in response.json()["detail"]
    assert calls == []


def test_diagnostic_fails_closed_when_shared_master_snapshot_is_incomplete(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    app = _app(tmp_path)
    app.state.kite_provider = SimpleNamespace(
        snapshot_prepared_mission04_master=lambda: object()
    )
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )
    assert response.status_code == 503
    assert "incomplete" in response.json()["detail"]


def test_diagnostic_fails_closed_without_shared_master_provider(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    app = _app(tmp_path)
    app.state.kite_provider = None
    calls = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: calls.append(True),
    )

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert response.status_code == 503
    assert "shared Kite instrument-master provider" in response.json()["detail"]
    assert calls == []


def test_diagnostic_requests_are_rate_limited(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(
        mission04_diagnostic,
        "run_market_data_diagnostic",
        lambda *args, **kwargs: _record_diagnostic_call(
            calls, *args, **kwargs
        ),
    )

    with TestClient(_app(tmp_path), client=("127.0.0.1", 50000)) as client:
        first = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )
        second = client.post(
            "/api/mission04/market-data/diagnostic",
            headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
        )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["retry-after"]
    assert calls == [True]


def test_concurrent_diagnostic_request_is_rejected(monkeypatch, tmp_path):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    app = _app(tmp_path)
    calls = []
    started = threading.Event()
    release = threading.Event()

    def run(*_args, **_kwargs):
        assert _args
        assert _kwargs
        calls.append(True)
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("Synthetic diagnostic test timed out.")
        return _diagnostic_result()

    monkeypatch.setattr(
        mission04_diagnostic, "run_market_data_diagnostic", run
    )

    async def concurrent_requests():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            first_request = asyncio.create_task(
                client.post(
                    "/api/mission04/market-data/diagnostic",
                    headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                )
            )
            assert await asyncio.to_thread(started.wait, 2)
            try:
                second_response = await client.post(
                    "/api/mission04/market-data/diagnostic",
                    headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                )
            finally:
                release.set()
            first_response = await first_request
            return first_response, second_response

    first_response, second_response = asyncio.run(concurrent_requests())

    assert first_response.status_code == 200
    assert second_response.status_code == 429
    assert len(calls) == 1


def test_diagnostic_deadline_returns_gateway_timeout_and_keeps_lock_until_done(
    monkeypatch, tmp_path
):
    _configure_operator(monkeypatch)
    _configure_runtime(monkeypatch, tmp_path)
    app = _app(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(
        mission04_diagnostic, "_DIAGNOSTIC_DEADLINE_SECONDS", 0.05
    )
    monkeypatch.setattr(
        mission04_diagnostic, "_MIN_DIAGNOSTIC_INTERVAL_SECONDS", 0.0
    )

    async def delayed_run(function, *args, **kwargs):
        assert function is mission04_diagnostic.run_market_data_diagnostic
        assert args
        assert kwargs
        started.set()
        await release.wait()
        return _diagnostic_result()

    monkeypatch.setattr(
        mission04_diagnostic, "run_in_threadpool", delayed_run
    )

    async def run_requests():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            first_response = await client.post(
                "/api/mission04/market-data/diagnostic",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
            )
            assert started.is_set()
            assert mission04_diagnostic._DIAGNOSTIC_LOCK.locked()
            second_response = await client.post(
                "/api/mission04/market-data/diagnostic",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
            )
            release.set()
            release_deadline = time.monotonic() + 1
            while time.monotonic() < release_deadline:
                if not mission04_diagnostic._DIAGNOSTIC_LOCK.locked():
                    break
                await asyncio.sleep(0.01)
            return first_response, second_response

    first_response, second_response = asyncio.run(run_requests())

    assert first_response.status_code == 504
    assert "deadline" in first_response.json()["detail"]
    assert second_response.status_code == 429
    assert not mission04_diagnostic._DIAGNOSTIC_LOCK.locked()


def test_route_has_no_automatic_or_user_supplied_market_data_inputs():
    route = next(
        route
        for route in mission04_diagnostic.router.routes
        if route.path == "/api/mission04/market-data/diagnostic"
    )

    assert route.methods == {"POST"}
    assert route.dependant.query_params == []
    assert route.dependant.body_params == []


def test_read_only_kite_view_exposes_only_market_data_methods():
    exposed = {
        name
        for name, value in vars(_KiteReadOnlyClientView).items()
        if callable(value) and not name.startswith("_")
    }

    assert exposed == {"instruments", "historical_data", "ltp"}
