from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from app.mission04.database import Mission04Database
from app.mission04.models import (
    Direction,
    EvaluationResult,
    ScanEvaluation,
    SessionState,
    Signal,
    TradingSession,
)
from app.mission04.repository import RepositoryError
from app.mission05.database import Mission05Database, Mission05DatabaseError
from app.mission05.entry_engine import STRATEGY_VERSION
from app.mission05.models import IntrabarSignal
from app.mission05.repository import Mission05Repository


BASE = datetime(2026, 12, 22, 8, 30, tzinfo=timezone.utc)


def _session() -> TradingSession:
    return TradingSession(
        session_id="session",
        trading_date=BASE.date(),
        state=SessionState.CALENDAR_CHECK,
        calendar_version=None,
        auth_epoch=None,
        auth_baseline_at=None,
        last_entry_candle_close_at=None,
        strategy_version=STRATEGY_VERSION,
        started_at=None,
        finished_at=None,
        reason=None,
        version=0,
        created_at=BASE,
        updated_at=BASE,
    )


def _signal() -> IntrabarSignal:
    return IntrabarSignal(
        signal_id="signal",
        evaluation_id="evaluation",
        session_id="session",
        direction=Direction.LONG,
        candle_a_open_at=BASE - timedelta(minutes=15),
        candle_b_open_at=BASE,
        opportunity_at=BASE + timedelta(minutes=11),
        strategy_version=STRATEGY_VERSION,
        values={"spot_price": 25392.35, "breakout_level": 25391.30},
        created_at=BASE + timedelta(minutes=11),
    )


def _evaluation(signal: IntrabarSignal) -> ScanEvaluation:
    return ScanEvaluation(
        evaluation_id=signal.evaluation_id,
        session_id=signal.session_id,
        candle_b_close_at=signal.candle_b_open_at + timedelta(minutes=15),
        strategy_version=signal.strategy_version,
        result=EvaluationResult.LONG,
        evaluation_data=signal.values,
        created_at=signal.created_at,
    )


def test_intrabar_signal_persists_and_reloads_independently(tmp_path):
    database = Mission05Database(tmp_path / "mission05.sqlite3")
    repo = Mission05Repository(database, clock=lambda: BASE + timedelta(minutes=11))
    repo.create_session(_session())
    signal = _signal()
    assert repo.persist_evaluation(_evaluation(signal))
    assert repo.persist_signal(signal)
    assert not repo.persist_signal(signal)
    assert repo.get_signal(signal.signal_id) == signal
    assert repo.recent_signals() == (signal,)
    assert Mission05Repository(Mission05Database(database.path)).get_signal(signal.signal_id) == signal


def test_mission04_ledger_and_signal_rules_remain_separate(tmp_path):
    database = Mission04Database(tmp_path / "mission04.sqlite3")
    with pytest.raises(Mission05DatabaseError):
        Mission05Database(database.path)
    with pytest.raises(TypeError):
        Mission05Repository(database)
    signal = _signal()
    with pytest.raises(ValueError, match="15-minute close"):
        Signal(**signal.__dict__)
    with pytest.raises(ValueError, match="within candle B"):
        replace(signal, opportunity_at=signal.candle_b_open_at + timedelta(minutes=15))


def test_intrabar_ledger_rejects_mismatched_evaluation(tmp_path):
    repo = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite3"))
    repo.create_session(_session())
    signal = _signal()
    repo.persist_evaluation(replace(_evaluation(signal), evaluation_data={"spot_price": 1}))
    with pytest.raises(RepositoryError, match="does not match"):
        repo.persist_signal(signal)
    assert repo.get_signal(signal.signal_id) is None


def test_database_rejects_close_timestamp_even_for_raw_inserts(tmp_path):
    database = Mission05Database(tmp_path / "mission05.sqlite3")
    repo = Mission05Repository(database)
    repo.create_session(_session())
    signal = _signal()
    repo.persist_evaluation(_evaluation(signal))
    repo.persist_signal(signal)
    with pytest.raises(sqlite3.IntegrityError):
        with database.transaction() as connection:
            connection.execute(
                "UPDATE signals SET opportunity_at = ? WHERE signal_id = ?",
                ("2026-12-22T08:45:00.000000Z", signal.signal_id),
            )


def test_new_live_observation_after_restart_can_be_recorded_in_same_bar(tmp_path):
    database = Mission05Database(tmp_path / "mission05.sqlite3")
    repo = Mission05Repository(database)
    repo.create_session(_session())
    first = _signal()
    repo.persist_evaluation(_evaluation(first))
    repo.persist_signal(first)
    resumed = Mission05Repository(Mission05Database(database.path))
    later = replace(
        first,
        signal_id="signal-after-restart",
        evaluation_id="evaluation-after-restart",
        opportunity_at=first.opportunity_at + timedelta(seconds=1),
        created_at=first.created_at + timedelta(seconds=1),
    )
    assert resumed.persist_evaluation(_evaluation(later))
    assert resumed.persist_signal(later)
    assert {signal.signal_id for signal in resumed.recent_signals()} == {
        first.signal_id, later.signal_id,
    }


def test_schema_seven_history_survives_additive_options_migration(tmp_path):
    from tests.mission04.conftest import make_entry_event, make_entry_snapshot, make_trade

    class SchemaSeven(Mission05Database):
        supported_schema_version = 7

    original = SchemaSeven(tmp_path / "mission05.sqlite")
    repo = Mission05Repository(original)
    repo.create_session(_session())
    signal = _signal()
    repo.persist_evaluation(_evaluation(signal))
    repo.persist_signal(signal)
    with original.transaction() as connection:
        connection.execute(
            "UPDATE trading_sessions SET state = 'ARMED', auth_epoch = 'legacy', auth_baseline_at = ? "
            "WHERE session_id = ?", ("2026-12-22T08:30:00.000000Z", signal.session_id),
        )
    at = signal.opportunity_at + timedelta(seconds=1)
    trade = make_trade(
        session_id=signal.session_id, signal_id=signal.signal_id,
        trading_date=signal.opportunity_at.date(), entry_at=at,
    )
    repo._clock = lambda: at
    lease = repo.acquire_worker_lease("test", lease_name="mission05", lease_duration=timedelta(minutes=5))
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade), entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    migrated = Mission05Database(original.path)
    assert migrated.schema_version() == 8
    assert Mission05Repository(migrated).get_signal(signal.signal_id) == signal
    assert Mission05Repository(migrated).get_trade(trade.trade_id) == trade
    with migrated.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM mission05_option_trades").fetchone()[0] == 0
        assert connection.execute("SELECT mission FROM mission_identity").fetchone()[0] == "mission05"
    migrated.integrity_check()
