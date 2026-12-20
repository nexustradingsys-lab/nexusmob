from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import sqlite3
import threading

import pytest

from app.mission04.models import (
    EventSeverity,
    ExitReason,
    MarketRole,
    MarketSnapshot,
    SessionState,
    TradeEventType,
    TradeState,
)
from app.mission04.repository import (
    CandleConflictError,
    ConcurrentUpdateError,
    DuplicateTradeError,
    IdempotencyConflictError,
    InvalidStateTransitionError,
    LeaseUnavailableError,
    Mission04Repository,
    RepositoryError,
    StaleWorkerLeaseError,
)

from tests.mission04.conftest import (
    BASE,
    TRADING_DATE,
    arm_session,
    make_candle,
    make_entry_event,
    make_entry_snapshot,
    make_evaluation,
    make_exit_command,
    make_candle,
    make_session,
    make_signal,
    make_system_event,
    make_trade,
)


def _record_entry(repo, trade, lease):
    return repo.record_paper_entry(
        trade,
        entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade),
        lease=lease,
    )


def test_session_cas_rejects_stale_version_and_illegal_transition(repo):
    created = repo.create_session(make_session())
    waiting = repo.update_session_state(
        created.session_id,
        expected_version=0,
        new_state=SessionState.WAITING_AUTH,
        updated_at=BASE + timedelta(seconds=1),
    )
    with pytest.raises(ConcurrentUpdateError):
        repo.update_session_state(
            created.session_id,
            expected_version=0,
            new_state=SessionState.ARMED,
            updated_at=BASE + timedelta(seconds=2),
        )
    with pytest.raises(InvalidStateTransitionError):
        repo.update_session_state(
            created.session_id,
            expected_version=waiting.version,
            new_state=SessionState.POSITION_OPEN,
            updated_at=BASE + timedelta(seconds=2),
        )


def test_candle_insert_is_idempotent_and_conflicting_duplicate_is_rejected(repo):
    candle = make_candle()
    assert repo.persist_candle(candle) is True
    assert repo.persist_candle(candle) is False

    conflict = make_candle(candle_id="candle-conflict", close=102.0, high=104.0)
    with pytest.raises(CandleConflictError):
        repo.persist_candle(conflict)


def test_evaluation_and_signal_inserts_are_idempotent(repo):
    repo.create_session(make_session())
    evaluation = make_evaluation()
    assert repo.persist_evaluation(evaluation) is True
    assert repo.persist_evaluation(evaluation) is False

    signal = make_signal()
    assert repo.persist_signal(signal) is True
    assert repo.persist_signal(signal) is False

    conflicting = make_signal(signal_id="signal-alternate")
    with pytest.raises(IdempotencyConflictError):
        repo.persist_signal(conflicting)


def test_system_event_insert_is_idempotent_and_conflicts_are_explicit(repo):
    event = make_system_event()
    assert repo.persist_system_event(event) is True
    assert repo.persist_system_event(event) is False
    conflicting = make_system_event(
        event_id="system-2",
        idempotency_key=event.idempotency_key,
        severity=EventSeverity.WARNING,
        payload={"state": "BLOCKED"},
    )
    with pytest.raises(IdempotencyConflictError):
        repo.persist_system_event(conflicting)
    assert len(repo.system_events(limit=10)) == 1
    assert repo.system_events(after_event_id="missing", limit=10) == ()


def test_spot_candle_history_is_ordered_and_market_snapshot_is_idempotent(repo):
    session = arm_session(repo)
    later = make_candle(
        candle_id="later",
        candle_open_at=BASE + timedelta(minutes=15),
        received_at=BASE + timedelta(minutes=30),
    )
    earlier = make_candle(candle_id="earlier")
    repo.persist_candle(later)
    repo.persist_candle(earlier)
    candles = repo.spot_candles_between(
        256265,
        start_at=BASE,
        end_at=BASE + timedelta(minutes=15),
    )
    assert [candle.candle_id for candle in candles] == ["earlier", "later"]

    snapshot = MarketSnapshot(
        snapshot_id="spot-snapshot",
        session_id=session.session_id,
        trade_id=None,
        role=MarketRole.SPOT,
        instrument_token=256265,
        sampled_at=BASE + timedelta(minutes=15),
        source_at=None,
        last_price=101.0,
        freshness="FRESH",
        source="synthetic",
        idempotency_key="spot-snapshot-key",
    )
    assert repo.persist_market_snapshot(snapshot) is True
    assert repo.persist_market_snapshot(snapshot) is False
    with pytest.raises(ValueError):
        repo.spot_candles_between(
            256265,
            start_at=BASE,
            end_at=BASE,
            limit=10_001,
        )


def test_session_auth_baseline_is_required_and_pre_baseline_signal_is_rejected(
    repo, entry_context
):
    session, _, lease, trade = entry_context
    with repo.database.transaction() as connection:
        connection.execute(
            "UPDATE trading_sessions SET auth_baseline_at = ? WHERE session_id = ?",
            (None, session.session_id),
        )
    with pytest.raises(RepositoryError, match="authentication baseline"):
        _record_entry(repo, trade, lease)
    assert repo.get_trade_by_date(TRADING_DATE) is None


def test_entry_is_atomic_idempotent_and_persists_one_lot(entry_context, repo):
    _, _, lease, trade = entry_context
    assert _record_entry(repo, trade, lease) is True
    assert _record_entry(repo, trade, lease) is False
    stored = repo.get_trade(trade.trade_id)
    assert stored is not None
    assert stored.state is TradeState.OPEN
    assert stored.quantity == stored.contract.lot_size
    assert stored.contract.lot_size == 65
    assert repo.get_session(trade.session_id).state is SessionState.POSITION_OPEN
    assert [event.event_type for event in repo.trade_events(trade.trade_id)] == [
        TradeEventType.PAPER_ENTRY
    ]


@pytest.mark.parametrize(
    "trigger_sql",
    [
        """
        CREATE TRIGGER reject_trade BEFORE INSERT ON paper_trades
        BEGIN SELECT RAISE(ABORT, 'injected trade insert failure'); END
        """,
        """
        CREATE TRIGGER reject_snapshot BEFORE INSERT ON market_snapshots
        BEGIN SELECT RAISE(ABORT, 'injected snapshot failure'); END
        """,
        """
        CREATE TRIGGER reject_entry_event BEFORE INSERT ON trade_events
        BEGIN SELECT RAISE(ABORT, 'injected entry event failure'); END
        """,
        """
        CREATE TRIGGER reject_entry_session BEFORE UPDATE OF state ON trading_sessions
        WHEN NEW.state = 'POSITION_OPEN'
        BEGIN SELECT RAISE(ABORT, 'injected session transition failure'); END
        """,
    ],
)
def test_entry_rolls_back_every_prior_write_on_failure(entry_context, repo, trigger_sql):
    _, _, lease, trade = entry_context
    with repo.database.connection() as connection:
        connection.execute(trigger_sql)

    with pytest.raises(sqlite3.IntegrityError):
        _record_entry(repo, trade, lease)

    assert repo.get_trade_by_date(trade.trading_date) is None
    assert repo.get_session(trade.session_id).state is SessionState.ARMED
    with repo.database.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0] == 0


def test_concurrent_entries_cannot_create_two_trades(entry_context, repo):
    _, _, lease, trade = entry_context
    start = threading.Barrier(2)

    def try_entry():
        start.wait()
        try:
            return _record_entry(repo, trade, lease)
        except (DuplicateTradeError, InvalidStateTransitionError):
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: try_entry(), range(2)))

    assert results.count(True) == 1
    assert repo.trade_history(limit=10).total == 1


def test_database_constraints_enforce_trade_date_signal_and_event_sequence(
    entry_context, repo
):
    _, _, lease, trade = entry_context
    _record_entry(repo, trade, lease)
    with repo.database.connection() as connection:
        unique_indexes = {
            tuple(
                item["name"]
                for item in connection.execute(f"PRAGMA index_info({index['name']})")
            )
            for index in connection.execute("PRAGMA index_list(paper_trades)")
            if index["unique"]
        }
        assert ("trading_date",) in unique_indexes
        assert ("signal_id",) in unique_indexes
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO trade_events (
                    event_id, trade_id, sequence, idempotency_key, event_type, occurred_at, payload_json
                ) VALUES (?, ?, 1, ?, 'PAPER_ENTRY', ?, '{}')
                """,
                ("duplicate-seq", trade.trade_id, "duplicate-seq-key", "2026-12-15T00:00:00.000000Z"),
            )


def test_exit_priority_records_all_conditions_once_and_closes_session(entry_context, repo):
    _, _, lease, trade = entry_context
    _record_entry(repo, trade, lease)
    command = make_exit_command(
        trade,
        reason=ExitReason.SQUARE_OFF,
        observed=(ExitReason.TARGET, ExitReason.STOP_LOSS, ExitReason.SQUARE_OFF),
    )

    assert repo.record_paper_exit(command, lease=lease) is True
    assert repo.record_paper_exit(command, lease=lease) is False
    stored = repo.get_trade(trade.trade_id)
    assert stored.state is TradeState.CLOSED_SQUARE_OFF
    assert stored.exit_reason is ExitReason.SQUARE_OFF
    assert stored.exit_price == command.exit_price
    assert repo.get_session(trade.session_id).state is SessionState.DAY_COMPLETE
    events = repo.trade_events(trade.trade_id)
    assert [event.sequence for event in events] == [1, 2, 3, 4, 5]
    assert sum(event.event_type is TradeEventType.EXIT_CONDITION_OBSERVED for event in events) == 3
    assert events[-1].event_type is TradeEventType.PAPER_EXIT


def test_exit_rejects_non_priority_reason_and_repeated_transition(entry_context, repo):
    _, _, lease, trade = entry_context
    _record_entry(repo, trade, lease)
    invalid = make_exit_command(
        trade,
        reason=ExitReason.TARGET,
        observed=(ExitReason.TARGET, ExitReason.STOP_LOSS),
    )
    with pytest.raises(ValueError, match="priority"):
        repo.record_paper_exit(invalid, lease=lease)
    assert repo.get_trade(trade.trade_id).state is TradeState.OPEN

    command = make_exit_command(trade, reason=ExitReason.TARGET)
    repo.record_paper_exit(command, lease=lease)
    with pytest.raises(IdempotencyConflictError):
        repo.record_paper_exit(
            make_exit_command(
                trade,
                reason=ExitReason.STOP_LOSS,
                observed=(ExitReason.STOP_LOSS,),
                exit_at=command.exit_at + timedelta(seconds=1),
            ),
            lease=lease,
        )


@pytest.mark.parametrize(
    "trigger_sql",
    [
        """
        CREATE TRIGGER reject_exit_condition BEFORE INSERT ON trade_events
        WHEN NEW.event_type = 'EXIT_CONDITION_OBSERVED'
        BEGIN SELECT RAISE(ABORT, 'injected condition event failure'); END
        """,
        """
        CREATE TRIGGER reject_exit_event BEFORE INSERT ON trade_events
        WHEN NEW.event_type = 'PAPER_EXIT'
        BEGIN SELECT RAISE(ABORT, 'injected exit event failure'); END
        """,
        """
        CREATE TRIGGER reject_trade_exit BEFORE UPDATE OF status ON paper_trades
        WHEN NEW.status LIKE 'CLOSED_%'
        BEGIN SELECT RAISE(ABORT, 'injected trade update failure'); END
        """,
        """
        CREATE TRIGGER reject_session_exit BEFORE UPDATE OF state ON trading_sessions
        WHEN NEW.state = 'DAY_COMPLETE'
        BEGIN SELECT RAISE(ABORT, 'injected session update failure'); END
        """,
    ],
)
def test_exit_rolls_back_all_changes_on_failure(entry_context, repo, trigger_sql):
    _, _, lease, trade = entry_context
    _record_entry(repo, trade, lease)
    with repo.database.connection() as connection:
        connection.execute(trigger_sql)

    with pytest.raises(sqlite3.IntegrityError):
        repo.record_paper_exit(
            make_exit_command(trade, reason=ExitReason.TARGET),
            lease=lease,
        )

    assert repo.get_trade(trade.trade_id).state is TradeState.OPEN
    assert repo.get_session(trade.session_id).state is SessionState.POSITION_OPEN
    assert [event.event_type for event in repo.trade_events(trade.trade_id)] == [
        TradeEventType.PAPER_ENTRY
    ]


def test_open_trade_can_atomically_enter_recovery_required(entry_context, repo):
    _, _, lease, trade = entry_context
    _record_entry(repo, trade, lease)
    assert repo.mark_trade_recovery_required(
        trade.trade_id,
        event_id="recovery-event",
        idempotency_key="recovery-key",
        occurred_at=trade.entry_at + timedelta(minutes=1),
        reason="Market data could not be verified.",
        lease=lease,
    ) is True
    assert repo.mark_trade_recovery_required(
        trade.trade_id,
        event_id="recovery-event",
        idempotency_key="recovery-key",
        occurred_at=trade.entry_at + timedelta(minutes=1),
        reason="Market data could not be verified.",
        lease=lease,
    ) is False
    stored = repo.get_trade(trade.trade_id)
    assert stored.state is TradeState.RECOVERY_REQUIRED
    assert stored.exit_price is None
    assert repo.get_session(trade.session_id).state is SessionState.RECOVERY_REQUIRED
    assert repo.trade_events(trade.trade_id)[-1].event_type is TradeEventType.RECOVERY_REQUIRED


def test_worker_lease_heartbeat_expiry_and_fencing_takeover(db):
    clock_values = [BASE]
    controlled = Mission04Repository(db, clock=lambda: clock_values[0])
    arm_session(controlled)
    controlled.persist_evaluation(make_evaluation())
    controlled.persist_signal(make_signal())
    first = controlled.acquire_worker_lease(
        "owner-a",
        lease_duration=timedelta(seconds=10),
    )
    with pytest.raises(LeaseUnavailableError):
        controlled.acquire_worker_lease("owner-b", lease_duration=timedelta(seconds=10))

    clock_values[0] += timedelta(seconds=5)
    first = controlled.heartbeat_worker_lease(first, lease_duration=timedelta(seconds=10))
    assert first.fencing_token == 1
    assert first.heartbeat_at == clock_values[0]

    clock_values[0] = first.expires_at + timedelta(seconds=1)
    second = controlled.acquire_worker_lease(
        "owner-b",
        lease_duration=timedelta(hours=1),
    )
    assert second.fencing_token == first.fencing_token + 1
    with pytest.raises(StaleWorkerLeaseError):
        controlled.heartbeat_worker_lease(first, lease_duration=timedelta(seconds=10))

    trade = make_trade()
    with pytest.raises(StaleWorkerLeaseError):
        _record_entry(controlled, trade, first)


def test_expired_lease_without_takeover_cannot_be_renewed(db):
    clock_values = [BASE]
    repo = Mission04Repository(db, clock=lambda: clock_values[0])
    lease = repo.acquire_worker_lease("owner-a", lease_duration=timedelta(seconds=5))
    clock_values[0] = lease.expires_at
    with pytest.raises(StaleWorkerLeaseError):
        repo.heartbeat_worker_lease(lease, lease_duration=timedelta(seconds=10))


def test_trade_history_pagination_is_bounded(repo):
    assert repo.trade_history(limit=1, offset=0).total == 0
    with pytest.raises(ValueError, match="limit"):
        repo.trade_history(limit=101)
    with pytest.raises(ValueError, match="offset"):
        repo.trade_history(limit=10, offset=-1)


def test_dashboard_reads_state_without_mutating_it(repo):
    session = arm_session(repo)
    before = repo.get_session(session.session_id)
    view = repo.dashboard(TRADING_DATE)
    after = repo.get_session(session.session_id)
    assert view.session == before == after
    assert view.active_trade is None
    assert view.latest_spot_candle is None
    assert repo.dashboard(TRADING_DATE + timedelta(days=1)).session is None


def test_database_rejects_non_utc_timestamp_storage(db):
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO system_events (
                    event_id, session_id, idempotency_key, event_type, severity,
                    occurred_at, payload_json
                ) VALUES ('bad-time', NULL, 'bad-time', 'TEST', 'INFO', ?, '{}')
                """,
                ("2026-12-15T04:00:00+05:30",),
            )
