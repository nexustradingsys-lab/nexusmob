from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.mission04.models import Direction, EvaluationResult, SessionState
from app.mission04.repository import RepositoryError
from app.mission05.database import Mission05Database
from app.mission05.option_ledger import OptionEntry, OptionLedger
from app.mission05.option_market_data import OptionQuote
from app.mission05.option_selection import OptionContract
from app.mission05.repository import Mission05Repository
from tests.mission05.test_mission05_persistence import _evaluation, _session, _signal


IST = ZoneInfo("Asia/Kolkata")


def _setup(tmp_path):
    now = datetime(2026, 12, 22, 14, 11, tzinfo=IST)
    repo = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite"), clock=lambda: now)
    session = repo.create_session(_session())
    lease = repo.acquire_worker_lease("test", lease_name="mission05", lease_duration=timedelta(minutes=5))
    session = repo.update_session_state(
        session.session_id, expected_version=session.version, new_state=SessionState.WAITING_AUTH,
        updated_at=now - timedelta(minutes=2), lease=lease,
    )
    repo.update_session_state(
        session.session_id, expected_version=session.version, new_state=SessionState.ARMED,
        auth_epoch="auth", auth_baseline_at=now - timedelta(minutes=1),
        updated_at=now - timedelta(minutes=1), lease=lease,
    )
    signal = _signal()
    repo.persist_evaluation(_evaluation(signal))
    repo.persist_signal(signal)
    return repo, OptionLedger(repo), lease, signal, now


def _quote(now, direction=Direction.LONG, price="100"):
    contract = OptionContract(
        "NIFTY-TEST", 100, datetime(2026, 12, 29).date(), 25000,
        "CE" if direction is Direction.LONG else "PE", 65, Decimal("0.05"),
    )
    return OptionQuote(contract, Decimal(price), now, now)


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_two_bought_option_lots_alert_and_pnl(tmp_path, direction):
    repo, ledger, lease, signal, now = _setup(tmp_path)
    if direction is Direction.SHORT:
        signal = replace(signal, direction=direction)
        with repo.database.transaction() as connection:
            connection.execute("DELETE FROM signals")
            connection.execute("DELETE FROM scan_evaluations")
        repo.persist_evaluation(replace(_evaluation(signal), result=EvaluationResult.SHORT))
        repo.persist_signal(signal)
    entry = OptionEntry(signal.signal_id, signal.session_id, now.date(), direction,
                        Decimal("25000"), _quote(now, direction), now)
    trade = ledger.enter(entry, lease=lease)
    assert len(trade.lots) == 2
    with pytest.raises(RepositoryError, match="limit"):
        ledger.enter(entry, lease=lease)
    exit_at = now + timedelta(seconds=1)
    target_spot = Decimal("25050") if direction is Direction.LONG else Decimal("24950")
    ledger.exit(trade, lot_numbers=(1,), quote=_quote(exit_at, direction, "120"),
                spot=target_spot, at=exit_at, observed_at=exit_at,
                reason="TARGET_50", lease=lease)
    trade = ledger.get(trade.trade_id)
    assert trade.lots[0].reason == "TARGET_50"
    assert trade.lots[1].exit_at is None
    exit_at += timedelta(seconds=1)
    trailing_spot = Decimal("25020") if direction is Direction.LONG else Decimal("24980")
    ledger.exit(trade, lot_numbers=(2,), quote=_quote(exit_at, direction, "110"),
                spot=trailing_spot, at=exit_at, reason="TRAILING_30", lease=lease)
    trade = ledger.get(trade.trade_id)
    assert trade.status == "CLOSED"
    alerts = repo.pending_lot_alerts(limit=10)
    exit_alerts = [e.payload for e in alerts if e.event_type == "PAPER_LOT_EXIT"]
    assert sorted(Decimal(p["gross_pnl"]) for p in exit_alerts) == [Decimal("650"), Decimal("1300")]
    assert all(p["instrument_kind"] == "OPTION" for p in exit_alerts)
    repo.database.integrity_check()


def test_entry_authentication_can_refresh_only_before_a_trade(tmp_path):
    repo, ledger, lease, signal, now = _setup(tmp_path)
    session = repo.get_session(signal.session_id)
    refreshed = repo.refresh_entry_authentication(
        session, auth_epoch="new-auth", auth_baseline_at=now - timedelta(seconds=1),
        updated_at=now, lease=lease,
    )
    assert refreshed.auth_epoch == "new-auth"
    assert refreshed.auth_baseline_at == now - timedelta(seconds=1)
    entry = OptionEntry(signal.signal_id, signal.session_id, now.date(), Direction.LONG,
                        Decimal("25000"), _quote(now), now)
    ledger.enter(entry, lease=lease)
    with pytest.raises(RepositoryError):
        repo.refresh_entry_authentication(
            repo.get_session(signal.session_id), auth_epoch="third-auth",
            auth_baseline_at=now, updated_at=now, lease=lease,
        )
