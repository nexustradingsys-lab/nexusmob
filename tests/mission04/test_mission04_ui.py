from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.mission04.database import Mission04Database
from app.mission04.models import (
    EvaluationResult,
    ScanEvaluation,
    SessionState,
    TradingSession,
)
from app.mission04.repository import Mission04Repository
from app.routes import mission04_ui
from app.routes.mission04_ui import (
    MISSION04_STYLES,
    MISSION04_UI_HTML,
    MISSION04_UI_SCRIPT,
    router,
)


class _KiteStatus:
    def status(self):
        return {
            "configured": True,
            "authenticated": False,
            "session_valid": False,
            "action_required": "LOGIN",
        }


def test_status_endpoint_renders_redacted_unavailable_state(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = _KiteStatus()
    app.state.mission04_repository = Mission04Repository(
        Mission04Database(tmp_path / "mission04-ui.sqlite3")
    )

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission04/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["engine_status"] == "NOT STARTED"
    assert payload["paper_mode"] == "PAPER TRADING ONLY"
    assert payload["kite"] == {
        "configured": True,
        "authenticated": False,
        "session_valid": False,
    }
    assert payload["position"]["entry_price"] is None
    assert payload["position"]["stop_loss"] is None
    assert payload["position"]["target"] is None
    assert payload["position"]["pnl"] is None
    assert payload["today_signal_count"] is None
    assert payload["scan_evaluation_status"] == "NO_SCAN"
    assert payload["last_trading_evaluation"] is None
    assert payload["last_successful_reminder_evaluation"] is None
    assert payload["recent_signals"] == []
    assert payload["recent_events"] == []
    assert payload["reminder_status"] is None
    assert payload["calendar"]["year_2026"]["designation"] == "CURRENT YEAR"
    assert payload["calendar"]["year_2026"]["source_classification"] == (
        "HISTORICAL_NSE_OFFICIAL_OPERATOR_INSTRUCTED_REMAINDER"
    )
    assert payload["calendar"]["year_2026"]["operator_confirmation"] == {
        "date": "2026-12-21",
        "classification": "OPERATOR_CONFIRMED",
        "reason": "Operator explicitly confirmed December 21, 2026 as a market-open day.",
    }
    assert payload["calendar"]["type"] == (
        "HISTORICAL_NSE_OFFICIAL_OPERATOR_INSTRUCTED_REMAINDER"
    )
    assert payload["calendar"]["year_2027"]["status"] == (
        "PROVISIONAL - READY FOR FUTURE-YEAR USE"
    )
    assert payload["calendar"]["trading_eligibility"]["date"]
    assert payload["safety"] == {
        "paper_only": True,
        "live_orders": False,
        "provisional_calendar": True,
        "worker_started": False,
    }
    serialized = response.text
    for secret_marker in (
        "telegram_bot_token",
        "telegram_chat_id",
        "access_token",
        "request_token",
        "bot_token",
        "kite_api_secret",
    ):
        assert secret_marker not in serialized


def test_dashboard_calendar_helper_reports_requested_open_and_closed_dates():
    artifact = json.loads(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        )
    )
    checked_at = datetime.fromisoformat(artifact["verified_at"]) + timedelta(minutes=1)
    assert artifact["source_classification"] == (
        mission04_ui._CALENDAR_2026_SOURCE_CLASSIFICATION
    )
    expected = {
        datetime(2026, 12, 21).date(): ("OPEN", False),
        datetime(2026, 12, 24).date(): ("OPEN", False),
        datetime(2026, 12, 25).date(): ("CLOSED", False),
        datetime(2026, 12, 28).date(): ("OPEN", False),
        datetime(2027, 1, 26).date(): ("CLOSED", True),
        datetime(2027, 1, 27).date(): ("OPEN", True),
    }

    for trading_date, (status, provisional) in expected.items():
        result = mission04_ui._calendar_result(trading_date, checked_at)
        assert result is not None
        assert result.status.value == status
        assert result.provisional is provisional

    confirmed = mission04_ui._calendar_result(
        datetime(2026, 12, 21).date(),
        checked_at,
    )
    assert confirmed is not None
    assert confirmed.verification_classification == "OPERATOR_CONFIRMED"
    assert confirmed.verification_reason == (
        "Operator explicitly confirmed December 21, 2026 as a market-open day."
    )


def test_status_endpoint_without_repository_returns_unavailable():
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = None
    app.state.mission04_repository = None

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission04/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["kite"]["authenticated"] is False
    assert payload["position"]["entry_price"] is None
    assert payload["today_signal_count"] is None
    assert payload["scan_evaluation_status"] == "UNAVAILABLE"
    assert payload["recent_signals"] == []
    assert payload["recent_events"] == []


def test_status_distinguishes_scanned_zero_and_separates_evaluation_timestamps(
    tmp_path, monkeypatch
):
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = _KiteStatus()
    repository = Mission04Repository(
        Mission04Database(tmp_path / "mission04-ui-scanned.sqlite3")
    )
    now = datetime.now(timezone.utc)
    today = now.astimezone(mission04_ui.IST).date()
    session_id = "mission04-ui-session"

    repository.create_session(
        TradingSession(
            session_id=session_id,
            trading_date=today,
            state=SessionState.CALENDAR_CHECK,
            calendar_version="test",
            auth_epoch=None,
            auth_baseline_at=None,
            last_entry_candle_close_at=None,
            strategy_version="dwma10-v1",
            started_at=None,
            finished_at=None,
            reason=None,
            version=0,
            created_at=now,
            updated_at=now,
        )
    )
    waiting = repository.update_session_state(
        session_id,
        expected_version=0,
        new_state=SessionState.WAITING_AUTH,
        updated_at=now,
    )
    repository.update_session_state(
        session_id,
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=now,
        auth_epoch="auth-epoch",
        auth_baseline_at=now,
    )

    repository.persist_evaluation(
        ScanEvaluation(
            evaluation_id="mission04-ui-evaluation",
            session_id=session_id,
            candle_b_close_at=now,
            strategy_version="dwma10-v1",
            result=EvaluationResult.NO_SIGNAL,
            evaluation_data={"qualified": False},
            created_at=now,
        )
    )
    reminder_completed_at = now + timedelta(seconds=1)
    reminder_task = SimpleNamespace(
        status=SimpleNamespace(value="SUCCEEDED"),
        completed_at=reminder_completed_at,
    )
    monkeypatch.setattr(
        repository,
        "scheduler_task",
        Mock(return_value=reminder_task),
    )
    app.state.mission04_repository = repository

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        payload = client.get("/api/mission04/status").json()

    assert payload["scan_evaluation_status"] == "AVAILABLE"
    assert payload["today_signal_count"] == 0
    assert payload["last_trading_evaluation"] == now.isoformat()
    assert payload["last_successful_reminder_evaluation"] == reminder_completed_at.isoformat()


def test_mission04_ui_is_read_only_and_has_no_trading_controls():
    assert "MISSION 04 — NIFTY 50 DWMA ROVER" in MISSION04_UI_HTML
    assert "PAPER TRADING ONLY" in MISSION04_UI_HTML
    assert "No live broker orders" in MISSION04_UI_HTML
    assert "Provisional 2027 calendar" in MISSION04_UI_HTML
    assert "id=\"mission04-rover-screen\"" in MISSION04_UI_HTML
    assert "fetch('/api/mission04/status'" in MISSION04_UI_SCRIPT
    assert "mission04-calendar-2026" in MISSION04_UI_SCRIPT
    assert "mission04-calendar-2027" in MISSION04_UI_SCRIPT
    assert "calendar2026.source_classification" in MISSION04_UI_SCRIPT
    assert "calendar2026.operator_confirmation" in MISSION04_UI_SCRIPT
    assert "mission04-trading-eligibility" in MISSION04_UI_SCRIPT
    assert "NO SCAN YET" in MISSION04_UI_SCRIPT
    assert "mission04-last-reminder-evaluation" in MISSION04_UI_SCRIPT
    assert "method:'POST'" not in MISSION04_UI_SCRIPT
    assert "place_order" not in MISSION04_UI_SCRIPT
    assert "start worker" not in MISSION04_UI_SCRIPT.lower()
    assert "MISSION04_UI_HTML" not in MISSION04_STYLES
