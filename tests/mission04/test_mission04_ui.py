from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.mission04.database import Mission04Database
from app.mission04.models import (
    Direction,
    EvaluationResult,
    MarketRole,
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
from tests.mission04.conftest import (
    arm_session,
    make_entry_event,
    make_entry_snapshot,
    make_evaluation,
    make_exit_command,
    make_signal,
    make_session,
    make_system_event,
    make_trade,
)


class _KiteStatus:
    def status(self):
        return {
            "configured": True,
            "authenticated": False,
            "session_valid": False,
            "action_required": "LOGIN",
        }


def test_mission04_heading_and_strategy_description():
    assert "MISSION 04 — NIFTY 50 INTRABAR FUTURES ROVER" in MISSION04_UI_HTML
    assert "two paper futures lots" in MISSION04_UI_HTML
    assert "trails by 30 points after +50" in MISSION04_UI_HTML
    assert "one reversal is allowed by 12:45 IST" in MISSION04_UI_HTML
    assert "square off at 15:00 IST" in MISSION04_UI_HTML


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
    assert payload["engine_status"] == "NO ACTIVE WORKER LEASE"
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


def test_status_shows_intrabar_stop_rule_for_mission04_position(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = _KiteStatus()
    repository = Mission04Repository(Mission04Database(tmp_path / "mission04-ui.sqlite3"))
    monkeypatch.setattr(
        repository, "dashboard",
        lambda day: SimpleNamespace(
            session=replace(
                make_session(state=SessionState.POSITION_OPEN),
                strategy_version="mission04-intrabar-v1",
            ),
            active_trade=make_trade(),
        ),
    )
    app.state.mission04_repository = repository

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission04/status")

    assert response.status_code == 200
    assert response.json()["position"]["stop_loss"] == "Opposite HA/DWMA breakout"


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


def test_dashboard_displays_operator_confirmed_2027_calendar(tmp_path, monkeypatch):
    (tmp_path / "nse_trading_calendar_2027.json").write_text(
        Path("deploy/calendars/mission04-2027-operator-confirmed.json").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(mission04_ui, "_CALENDAR_DIR", tmp_path)
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = None
    app.state.mission04_repository = Mission04Repository(
        Mission04Database(tmp_path / "mission04-ui.sqlite3")
    )
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        payload = client.get("/api/mission04/status").json()
    assert payload["calendar"]["year_2027"]["type"] == "OPERATOR_CONFIRMED_NOT_NSE_VERIFIED"
    assert payload["calendar"]["year_2027"]["status"].startswith(
        "OPERATOR CONFIRMED NOT NSE VERIFIED"
    )
    assert payload["safety"]["provisional_calendar"] is False


def test_status_endpoint_without_repository_returns_unavailable():
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = None
    app.state.mission04_repository = None

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission04/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["engine_status"] == "UNAVAILABLE"
    assert payload["safety"]["worker_started"] is None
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
    repository.acquire_worker_lease("ui-test-worker", lease_duration=timedelta(minutes=5))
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
    assert payload["engine_status"] == "ACTIVE WORKER LEASE · LAST SESSION: ARMED"
    assert payload["safety"]["worker_started"] is True
    assert payload["today_signal_count"] == 0
    assert payload["last_trading_evaluation"] == now.isoformat()
    assert payload["last_successful_reminder_evaluation"] == reminder_completed_at.isoformat()


def test_status_tracks_only_unreleased_unexpired_worker_lease(tmp_path):
    now = datetime.now(timezone.utc)
    clock = [now]
    repository = Mission04Repository(
        Mission04Database(tmp_path / "mission04-ui-lease.sqlite3"),
        clock=lambda: clock[0],
    )
    repository.acquire_worker_lease(
        "reminder", lease_name="mission04-reminder-scheduler",
        lease_duration=timedelta(minutes=10),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.mission04_repository = repository

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/mission04/status").json()["engine_status"] == (
            "NO ACTIVE WORKER LEASE"
        )
        repository.acquire_worker_lease("worker", lease_duration=timedelta(minutes=5))
        payload = client.get("/api/mission04/status").json()
        assert payload["engine_status"] == "ACTIVE WORKER LEASE"
        assert payload["safety"]["worker_started"] is True

        clock[0] = now - timedelta(seconds=1)
        payload = client.get("/api/mission04/status").json()
        assert payload["engine_status"] == "UNAVAILABLE"
        assert payload["safety"]["worker_started"] is None

        clock[0] = now + timedelta(minutes=5)
        payload = client.get("/api/mission04/status").json()
        assert payload["engine_status"] == "NO ACTIVE WORKER LEASE"
        assert payload["safety"]["worker_started"] is False

        lease = repository.acquire_worker_lease("new-worker", lease_duration=timedelta(minutes=5))
        assert repository.release_worker_lease(lease)
        payload = client.get("/api/mission04/status").json()
        assert payload["engine_status"] == "NO ACTIVE WORKER LEASE"
        assert payload["safety"]["worker_started"] is False


def test_worker_lease_read_failure_is_unavailable_not_stopped(tmp_path, monkeypatch):
    repository = Mission04Repository(
        Mission04Database(tmp_path / "mission04-ui-lease-error.sqlite3")
    )
    monkeypatch.setattr(
        repository, "worker_lease_is_active", Mock(side_effect=sqlite3.OperationalError)
    )
    app = FastAPI()
    app.include_router(router)
    app.state.mission04_repository = repository

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        payload = client.get("/api/mission04/status").json()

    assert payload["engine_status"] == "UNAVAILABLE"
    assert payload["safety"]["worker_started"] is None


def test_status_reports_today_trade_gap_even_after_exit(tmp_path, monkeypatch):
    repository = Mission04Repository(
        Mission04Database(tmp_path / "mission04-ui-gap.sqlite3")
    )
    monkeypatch.setattr(
        repository, "get_trade_by_date", Mock(return_value=SimpleNamespace(trade_id="trade-1"))
    )
    has_gap = Mock(return_value=True)
    monkeypatch.setattr(repository, "trade_has_unverified_monitoring_gap", has_gap)
    app = FastAPI()
    app.include_router(router)
    app.state.mission04_repository = repository

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        payload = client.get("/api/mission04/status").json()

    assert payload["position"]["state"] is None
    assert payload["monitoring_gap_unverified"] is True
    has_gap.assert_called_once_with("trade-1")


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
@pytest.mark.parametrize("recorded_spot", [None, 25249.2])
def test_activity_groups_ist_dates_and_paginates_persisted_trade_details(repo, direction, recorded_spot):
    arm_session(repo)
    repo.persist_evaluation(make_evaluation(result=EvaluationResult(direction.value)))
    repo.persist_signal(make_signal(direction=direction))
    lease = repo.acquire_worker_lease("activity-test", lease_duration=timedelta(hours=2))
    trade = make_trade(direction=direction)
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    command = make_exit_command(trade)
    if recorded_spot is not None:
        command = replace(command, payload={"spot_cmp": recorded_spot})
    repo.record_paper_exit(command, lease=lease)
    repo.persist_system_event(replace(
        make_system_event(event_id="gap", idempotency_key="gap"),
        session_id=trade.session_id,
        event_type="FUTURES_MONITORING_GAP_UNVERIFIED",
        payload={"trade_id": trade.trade_id, "monitoring_gap_unverified": True},
    ))
    for event_id, occurred_at, session_id in (
        ("old", datetime(2026, 12, 19, 7, tzinfo=timezone.utc), None),
        ("before-midnight", datetime(2026, 12, 20, 18, 29, 59, 999999, tzinfo=timezone.utc), None),
        ("after-midnight", datetime(2026, 12, 20, 18, 30, tzinfo=timezone.utc), trade.session_id),
    ):
        repo.persist_system_event(replace(
            make_system_event(event_id=event_id, idempotency_key=event_id),
            occurred_at=occurred_at,
            session_id=session_id,
        ))
    app = FastAPI()
    app.include_router(router)
    app.state.mission04_repository = repo

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        first = client.get("/api/mission04/activity/days?limit=2").json()
        second = client.get(
            f"/api/mission04/activity/days?limit=2&offset={first['next_offset']}"
        ).json()
        assert first == {
            "days": ["2026-12-21", "2026-12-20"], "has_more": True, "next_offset": 2,
        }
        assert second == {"days": ["2026-12-19"], "has_more": False, "next_offset": 3}

        day = client.get("/api/mission04/activity/2026-12-20?limit=1").json()
        summary = day["trades"][0]
        assert summary["direction"] == direction.value
        assert summary["trading_date"] == "2026-12-20"
        assert summary["contract"] == trade.contract.tradingsymbol
        assert summary["quantity"] == trade.quantity
        assert summary["entry_price"] == trade.entry_price
        assert summary["entry_at"] == trade.entry_at.isoformat()
        assert summary["target_basis"] == "SPOT"
        assert summary["spot_entry_price"] == trade.spot_entry_price
        assert summary["target_price"] == trade.target_price
        assert summary["exit_price"] == trade.target_price
        assert summary["exit_reason"] == "TARGET"
        assert summary["gross_pnl"] == 6500
        assert len(summary["lots"]) == 1
        assert summary["lots"][0]["entry_spot_price"] == trade.spot_entry_price
        assert summary["lots"][0]["entry_futures_price"] == trade.entry_price
        assert summary["lots"][0]["exit_spot_price"] == recorded_spot
        assert summary["lots"][0]["exit_futures_price"] == trade.target_price
        assert summary["monitoring_gap_unverified"] is True
        events = day["events"]
        while day["has_more"]:
            day = client.get(
                f"/api/mission04/activity/2026-12-20?limit=1&offset={day['next_offset']}"
            ).json()
            events += day["events"]
        assert len(events) == 5
        assert events[0]["timestamp"] == "2026-12-20T18:29:59.999999Z"
        assert {event["type"] for event in events} >= {
            "PAPER_ENTRY", "PAPER_EXIT", "EXIT_CONDITION_OBSERVED",
            "FUTURES_MONITORING_GAP_UNVERIFIED",
        }
        next_day = client.get("/api/mission04/activity/2026-12-21").json()
        assert next_day["events"][0]["timestamp"] == "2026-12-20T18:30:00.000000Z"
        assert next_day["trades"][0]["trading_date"] == "2026-12-20"
        no_trade = client.get("/api/mission04/activity/2026-12-19").json()
        assert no_trade["trades"] == []
        assert len(no_trade["events"]) == 1
        assert client.get("/api/mission04/activity/days?limit=100").status_code == 422


@pytest.mark.parametrize(
    ("offset", "explicitly_missing", "expected"),
    [(timedelta(milliseconds=-100), False, 25231.5),
     (timedelta(seconds=-2), False, None),
     (timedelta(milliseconds=100), False, None),
     (timedelta(milliseconds=-100), True, None)],
)
def test_legacy_exit_spot_reference_uses_only_recorded_nearby_snapshot(
    repo, offset, explicitly_missing, expected,
):
    arm_session(repo)
    repo.persist_evaluation(make_evaluation(result=EvaluationResult.LONG))
    repo.persist_signal(make_signal(direction=Direction.LONG))
    lease = repo.acquire_worker_lease("activity-test", lease_duration=timedelta(hours=2))
    trade = make_trade(direction=Direction.LONG)
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    command = make_exit_command(trade)
    sampled = command.exit_at + offset
    repo.persist_market_snapshot(replace(
        make_entry_snapshot(trade), snapshot_id="legacy-exit-spot",
        idempotency_key="legacy-exit-spot", role=MarketRole.SPOT,
        instrument_token=256265, last_price=25231.5,
        sampled_at=sampled, source_at=sampled,
    ))
    if explicitly_missing:
        command = replace(command, payload={"spot_cmp": None, "spot_quote_status": "UNAVAILABLE"})
    repo.record_paper_exit(command, lease=lease)
    result = mission04_ui.activity_day(repo, trade.trading_date, offset=0, limit=50)
    assert result["trades"][0]["lots"][0]["exit_spot_price"] == expected


def test_activity_endpoints_fail_explicitly_and_require_private_client(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.state.mission04_repository = None
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/mission04/activity/days").status_code == 503
        assert client.get("/api/mission04/activity/2026-12-20").status_code == 503
        repository = Mission04Repository(Mission04Database(tmp_path / "activity-error.sqlite3"))
        app.state.mission04_repository = repository
        monkeypatch.setattr(repository, "activity_dates", Mock(side_effect=sqlite3.OperationalError))
        assert client.get("/api/mission04/activity/days").status_code == 503
        assert client.get("/api/mission04/activity/9999-12-31").status_code == 422
    with TestClient(app, client=("8.8.8.8", 50000)) as client:
        assert client.get("/api/mission04/activity/days").status_code == 403
        assert client.get("/api/mission04/activity/2026-12-20").status_code == 403


def test_activity_open_trade_does_not_invent_an_exit_or_pnl(entry_context, repo):
    _, _, lease, trade = entry_context
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    app = FastAPI()
    app.include_router(router)
    app.state.mission04_repository = repo

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        summary = client.get("/api/mission04/activity/2026-12-20").json()["trades"][0]

    assert summary["state"] == "OPEN"
    assert summary["exit_price"] is None
    assert summary["exit_at"] is None
    assert summary["exit_reason"] is None
    assert summary["gross_pnl"] is None
    assert summary["monitoring_gap_unverified"] is False


def test_mission04_page_renders_timestamps_in_ist():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Mission 04 UI.")

    program = r"""
process.env.TZ='America/New_York';
class Element {
  constructor(tag) {
    this.tag=tag; this.children=[]; this.dataset={}; this.listeners={};
    this.className=''; this._text=''; this._html=''; this.hidden=false; this.open=false;
  }
  set textContent(value) { this._text=String(value); this.children=[]; }
  get textContent() { return this._text+this.children.map(child=>child.textContent).join(''); }
  set innerHTML(value) { this._html=String(value); this.children=[]; if(this.tag==='li') unsafeEventHtml=true; }
  get innerHTML() { return this._html; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this._text=''; this.children=children; }
  addEventListener(name,callback) { this.listeners[name]=callback; }
  fire(name) { if(this.listeners[name]) this.listeners[name](); }
  querySelector(selector) {
    for(const child of this.children) {
      if(selector[0]==='.' ? child.className.split(' ').includes(selector.slice(1)) : child.tag===selector) return child;
      const nested=child.querySelector(selector);
      if(nested) return nested;
    }
    return null;
  }
}
const nodes=new Map();
const listeners={};
let unsafeEventHtml=false;
global.document={getElementById(id){
  if(!nodes.has(id)) nodes.set(id,new Element('div'));
  return nodes.get(id);
},createElement(tag){return new Element(tag);}};
global.window={addEventListener(name,callback){listeners[name]=callback;}};
let data={
  monitoring_gap_unverified:true,
  last_trading_evaluation:'2026-12-21T04:45:00.402871+00:00',
  last_successful_reminder_evaluation:'2026-12-21T03:40:06.041101+00:00',
  recent_signals:[{timestamp:'2026-12-21T09:55:03+05:30',direction:'LONG'}]
};
let dayRequests=0;
global.fetch=async url=>{
  let response;
  if(url.includes('/status')) response=data;
  else if(url.includes('/days?offset=0')) response={days:['2026-12-21','2026-12-20'],has_more:true,next_offset:2};
  else if(url.includes('/days?offset=2')) response={days:['2026-12-19'],has_more:false,next_offset:3};
  else if(url.includes('/2026-12-21?offset=0')) {
    dayRequests++;
    response={
      trades:[{trading_date:'2026-12-21',direction:'LONG',state:'CLOSED_TARGET',
        contract:'NIFTYFUT',quantity:65,entry_price:25000,entry_at:'2026-12-21T04:45:00Z',
        spot_entry_price:24900,target_price:25000,target_basis:'SPOT',
        exit_price:25100,exit_at:'2026-12-21T05:30:00Z',exit_reason:'TARGET',
        gross_pnl:6500,monitoring_gap_unverified:true},
        {trading_date:'2026-12-21',direction:'SHORT',state:'POSITION_OPEN',
         contract:'NIFTYFUT',quantity:130,target_basis:'SPOT',gross_pnl:3250,
         lots:[
           {lot_number:1,quantity:65,state:'CLOSED',entry_at:'2026-12-21T04:45:00Z',
            entry_spot_price:25400,entry_futures_price:25550,target_price:25350,
            exit_at:'2026-12-21T05:30:00Z',exit_spot_price:25349,
            exit_futures_price:25500,exit_reason:'TARGET_50',gross_pnl:3250},
           {lot_number:2,quantity:65,state:'OPEN',entry_at:'2026-12-21T04:45:00Z',
            entry_spot_price:25400,entry_futures_price:25550,target_price:25300,
            stop_loss:'Opposite HA/DWMA breakout',trailing_floor:25350,
            exit_at:null,exit_spot_price:null,exit_futures_price:null,exit_reason:null,gross_pnl:null}
         ]},
        {trading_date:'2026-12-21',direction:'LONG',state:'CLOSED_SQUARE_OFF',
         contract:'NIFTYFUT',quantity:65,target_basis:'SPOT',gross_pnl:0,
         lots:[{lot_number:1,quantity:65,state:'CLOSED',entry_at:'2026-12-21T04:45:00Z',
                entry_spot_price:25400,entry_futures_price:25550,target_price:25500,
                exit_at:'2026-12-21T09:30:00Z',exit_spot_price:null,
                exit_futures_price:25550,exit_reason:'SQUARE_OFF',gross_pnl:0}]}
      ],
      events:[{timestamp:'2026-12-20T20:00:00Z',type:'PAPER_ENTRY',direction:'LONG'}],
      has_more:true,next_offset:1
    };
  } else if(url.includes('/2026-12-21?offset=1')) {
    response={trades:[],events:[{timestamp:'2026-12-21T09:45:00',type:'<img onerror=alert(1)>'}],has_more:false,next_offset:2};
  } else if(url.includes('/2026-12-20?offset=0')) {
    response={trades:[],events:[],has_more:false,next_offset:0};
  } else throw new Error('Unexpected URL: '+url);
  return {ok:true,json:async()=>response};
};
__MISSION04_SCRIPT__
(async()=>{
  const settle=()=>new Promise(resolve=>setImmediate(resolve));
  await listeners['nexus:mission04-open']();
  const container=nodes.get('mission04-recent-events');
  const tile=container.children[0];
  const collapsed=!tile.open;
  tile.open=true; tile.fire('toggle'); await settle();
  const expanded=tile.textContent;
  tile.open=false; tile.fire('toggle');
  tile.open=true; tile.fire('toggle'); await settle();
  tile.querySelector('button').fire('click'); await settle();
  const eventText=tile.textContent;
  container.children[1].open=true; container.children[1].fire('toggle'); await settle();
  const emptyDay=container.children[1].textContent;
  nodes.get('mission04-older-days').fire('click'); await settle();
  const first={
    evaluation:nodes.get('mission04-last-trading-evaluation').textContent,
    reminder:nodes.get('mission04-last-reminder-evaluation').textContent,
    signals:nodes.get('mission04-recent-signals').innerHTML,
    gap:nodes.get('mission04-monitoring-gap').textContent,
    collapsed,expanded,eventText,emptyDay,dayRequests,unsafeEventHtml,
    dates:container.children.length,olderHidden:nodes.get('mission04-older-days').hidden
  };
  data={
    monitoring_gap_unverified:false,
    last_trading_evaluation:'not-a-date',
    last_successful_reminder_evaluation:null,
    recent_signals:[{timestamp:'2026-99-99T09:45:00Z',direction:'SHORT'}]
  };
  await listeners['nexus:mission04-open']();
  const invalid={
    evaluation:nodes.get('mission04-last-trading-evaluation').textContent,
    reminder:nodes.get('mission04-last-reminder-evaluation').textContent,
    signals:nodes.get('mission04-recent-signals').innerHTML,
    gap:nodes.get('mission04-monitoring-gap').textContent
  };
  console.log(JSON.stringify({first,invalid}));
})().catch(error=>{console.error(error);process.exit(1);});
""".replace("__MISSION04_SCRIPT__", MISSION04_UI_SCRIPT)
    result = subprocess.run(
        [node, "-e", program], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    rendered = json.loads(result.stdout)
    assert rendered["first"]["evaluation"] == "21 Dec 2026, 10:15:00 am IST"
    assert rendered["first"]["reminder"] == "21 Dec 2026, 9:10:06 am IST"
    assert rendered["first"]["collapsed"] is True
    assert "21 Dec 2026, 1:30:00 am IST" in rendered["first"]["expanded"]
    assert "NIFTYFUT" in rendered["first"]["expanded"]
    assert "Target (SPOT)" in rendered["first"]["expanded"]
    assert "6,500.00" in rendered["first"]["expanded"]
    assert "Lot 1 · CLOSED" in rendered["first"]["expanded"]
    assert "Lot 2 · OPEN" in rendered["first"]["expanded"]
    assert "Entry spot reference25400" in rendered["first"]["expanded"]
    assert "Entry futures price25550" in rendered["first"]["expanded"]
    assert "Exit spot reference25349" in rendered["first"]["expanded"]
    assert "Exit futures price25500" in rendered["first"]["expanded"]
    assert "Exit spot referenceUNAVAILABLE" in rendered["first"]["expanded"]
    assert "Exit spot referenceNOT EXITED" in rendered["first"]["expanded"]
    assert "Stop-lossOpposite HA/DWMA breakout" in rendered["first"]["expanded"]
    assert "Trailing stop (SPOT)25350" in rendered["first"]["expanded"]
    assert "UNVERIFIED MONITORING GAP" in rendered["first"]["expanded"]
    assert "UNAVAILABLE <img onerror=alert(1)>" in rendered["first"]["eventText"]
    assert rendered["first"]["unsafeEventHtml"] is False
    assert "No paper trade associated with this day." in rendered["first"]["emptyDay"]
    assert rendered["first"]["dayRequests"] == 1
    assert rendered["first"]["dates"] == 3
    assert rendered["first"]["olderHidden"] is True
    assert "21 Dec 2026, 9:55:03 am IST" in rendered["first"]["signals"]
    assert "UNVERIFIED GAP" in rendered["first"]["gap"]
    assert rendered["invalid"]["gap"] == "NO GAP RECORDED"
    assert rendered["invalid"]["evaluation"] == "UNAVAILABLE"
    assert rendered["invalid"]["reminder"] == "UNAVAILABLE"
    assert "UNAVAILABLE" in rendered["invalid"]["signals"]


def test_mission04_ui_is_read_only_and_has_no_trading_controls():
    assert "MISSION 04 — NIFTY 50 INTRABAR FUTURES ROVER" in MISSION04_UI_HTML
    assert "PAPER TRADING ONLY" in MISSION04_UI_HTML
    assert "No live broker orders" in MISSION04_UI_HTML
    assert 'id="mission04-calendar-safety"' in MISSION04_UI_HTML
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
