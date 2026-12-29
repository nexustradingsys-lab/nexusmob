from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest

from app.mission04.calendar import TradingCalendar
from app.mission04.candle_engine import CandleSelectionResult, TradingSessionWindow
from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    SelectedContract,
    SpotInstrument,
)
from app.mission04.models import (
    Direction,
    Mission04LifecycleState,
    SessionState,
    SelectedFuturesContract,
    TradeState,
)
from app.mission04.market_data import HistoricalCandleBatch
from app.mission04.market_data import MarketDataUnavailableError
from app.mission04.paper_execution import FuturesQuote, PaperExecutionPolicy
from app.mission04.reminder import ConsoleReminderDelivery, Mission04Reminder
from app.mission04.scheduler import Mission04Scheduler, ScheduledTask
from app.mission04.trade_monitor import MonitorStatus, _require_recovery, monitor_open_trade
from app.mission04.worker import (
    AuthenticationStatus,
    FakeAuthenticationReadiness,
    Mission04Worker,
)
from tests.mission04.conftest import (
    make_entry_event,
    make_entry_snapshot,
    make_evaluation,
    make_session,
    make_signal,
    make_trade,
)


IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


class _Clock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class _SpotProvider:
    def fetch_historical_spot_candles(self, instrument, **kwargs):
        raise AssertionError("No synthetic candle provider was configured.")

    def fetch_latest_spot_quote(self, instrument):
        raise AssertionError("No synthetic quote provider was configured.")


class _FuturesProvider:
    def fetch_futures_quote(self, instrument):
        raise AssertionError("No synthetic futures quote provider was configured.")


class _MasterProvider:
    def fetch_contract_metadata(self, reference_at):
        raise AssertionError("No synthetic instrument master was configured.")


class _MutableAuthentication:
    def __init__(self) -> None:
        self.status = AuthenticationStatus(False, None, None)

    def verify(self, reference_at: datetime) -> AuthenticationStatus:
        return self.status


class _ReadyMaster:
    def fetch_contract_metadata(self, reference_at: datetime):
        from app.mission04.kite_market_data import ContractMetadataSnapshot

        return ContractMetadataSnapshot(
            records=(
                {
                    "tradingsymbol": "NIFTY 50",
                    "exchange": "NSE",
                    "segment": "INDICES",
                    "instrument_type": "EQ",
                    "instrument_token": 256265,
                },
                {
                    "tradingsymbol": "NIFTY26DECFUT",
                    "exchange": "NFO",
                    "segment": "NFO-FUT",
                    "instrument_type": "FUT",
                    "instrument_token": 999,
                    "expiry": "2026-12-31",
                    "lot_size": 65,
                    "tick_size": 0.05,
                },
            ),
            fetched_at=reference_at,
        )


class _EmptyCompletedSpot:
    def __init__(self) -> None:
        self.calls = 0
        self.start_times = []

    def fetch_historical_spot_candles(
        self,
        instrument,
        *,
        start_at,
        end_at,
        interval="15minute",
    ):
        self.calls += 1
        self.start_times.append(start_at)
        return HistoricalCandleBatch(
            instrument=instrument,
            interval=interval,
            requested_start_at=start_at,
            requested_end_at=max(start_at, end_at),
            fetched_at=end_at,
            source="synthetic-empty",
            candles=(),
        )

    def fetch_latest_spot_quote(self, instrument):
        raise AssertionError("Spot quote is not needed by this lifecycle test.")


class _FlatCompletedSpot(_EmptyCompletedSpot):
    def fetch_historical_spot_candles(self, instrument, *, start_at, end_at, interval="15minute"):
        batch = super().fetch_historical_spot_candles(
            instrument, start_at=start_at, end_at=end_at, interval=interval
        )
        candles = []
        current = datetime.combine(end_at.astimezone(IST).date(), time(9, 15), IST)
        while current + timedelta(minutes=15) <= end_at:
            candles.append(
                {"date": current, "open": 100, "high": 101, "low": 99, "close": 100}
            )
            current += timedelta(minutes=15)
        return replace(batch, candles=tuple(candles))


def _policy() -> PaperExecutionPolicy:
    return PaperExecutionPolicy(
        quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        quote_clock_skew=timedelta(seconds=1),
    )


def _calendar_open() -> TradingCalendar:
    artifact = {
        "schema_version": 1,
        "calendar_version": "synthetic-v1",
        "calendar_year": 2026,
        "market_segment": "NSE_EQUITY_DERIVATIVES",
        "source_description": "Synthetic test calendar",
        "source_reference": "TEST-CALENDAR",
        "verified_at": "2026-12-16T02:00:00.000000Z",
        "effective_from": "2026-11-30",
        "effective_to": "2026-12-16",
        "open_dates": ["2026-12-16"],
        "closed_dates": [
            (date(2026, 11, 30) + timedelta(days=index)).isoformat()
            for index in range(16)
            if (date(2026, 11, 30) + timedelta(days=index)).weekday() < 5
        ],
        "special_sessions": [],
    }
    return TradingCalendar(artifact)


def test_scheduler_due_times_are_istanbul_and_deterministic():
    scheduler = Mission04Scheduler()
    at_945 = datetime(2026, 12, 16, 9, 44, tzinfo=IST).astimezone(UTC)
    before = scheduler.due_tasks(
        at_945,
        open_position=False,
        reminder_sent=True,
        calendar_checked=True,
        auth_ready=True,
        last_evaluation_at=None,
        no_trade_recorded=False,
    )
    assert ScheduledTask.SIGNAL_EVALUATION not in before.due

    at_945 = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)
    due = scheduler.due_tasks(
        at_945,
        open_position=False,
        reminder_sent=True,
        calendar_checked=True,
        auth_ready=True,
        last_evaluation_at=None,
        no_trade_recorded=False,
    )
    assert ScheduledTask.SIGNAL_EVALUATION in due.due


def test_scheduler_entry_cutoff_and_square_off_priority():
    scheduler = Mission04Scheduler()
    at_cutoff = datetime(2026, 12, 16, 14, 30, tzinfo=IST).astimezone(UTC)
    due = scheduler.due_tasks(
        at_cutoff,
        open_position=False,
        reminder_sent=True,
        calendar_checked=True,
        auth_ready=True,
        last_evaluation_at=None,
        no_trade_recorded=False,
    )
    assert ScheduledTask.SIGNAL_EVALUATION not in due.due
    assert ScheduledTask.NO_TRADE in due.due

    at_close = datetime(2026, 12, 16, 15, 0, tzinfo=IST).astimezone(UTC)
    due = scheduler.due_tasks(
        at_close,
        open_position=True,
        reminder_sent=True,
        calendar_checked=True,
        auth_ready=True,
        last_evaluation_at=None,
        no_trade_recorded=False,
    )
    assert ScheduledTask.SQUARE_OFF in due.due


def test_reminder_is_persisted_once_across_restart(repo):
    now = datetime(2026, 12, 16, 9, 10, tzinfo=IST)
    repo._clock = lambda: now.astimezone(UTC)
    lease = repo.acquire_worker_lease(
        "reminder-owner",
        lease_duration=timedelta(minutes=5),
    )
    delivery = ConsoleReminderDelivery()
    reminder = Mission04Reminder(repo, _calendar_open(), delivery)

    assert reminder.emit_once(date(2026, 12, 16), checked_at=now, lease=lease) is True
    assert reminder.emit_once(date(2026, 12, 16), checked_at=now, lease=lease) is False


def test_valid_session_reports_when_worker_readiness_is_unconfirmed(repo):
    now = datetime(2027, 1, 25, 9, 10, tzinfo=IST)
    repo._clock = lambda: now.astimezone(UTC)
    lease = repo.acquire_worker_lease(
        "valid-session-owner",
        lease_duration=timedelta(minutes=5),
    )
    emitted = []

    class RecordingDelivery:
        def emit(self, reminder):
            emitted.append(reminder.message)

    calendar = TradingCalendar.from_file(
        Path("data/mission04/nse_trading_calendar_2027.json"),
    )
    reminder = Mission04Reminder(repo, calendar, RecordingDelivery())

    assert reminder.emit_once(
        date(2027, 1, 25),
        checked_at=now,
        lease=lease,
        authenticated=True,
    ) is True
    assert len(emitted) == 1
    assert "Kite is authenticated" in emitted[0]
    assert "not confirmed armed" in emitted[0]


def test_current_open_day_reminder_uses_nexus_prefix(repo):
    now = datetime(2026, 12, 29, 9, 10, tzinfo=IST)
    repo._clock = lambda: now.astimezone(UTC)
    lease = repo.acquire_worker_lease(
        "nexus-reminder-owner",
        lease_duration=timedelta(minutes=5),
    )
    emitted = []

    class RecordingDelivery:
        def emit(self, reminder):
            emitted.append(reminder.message)

    calendar = TradingCalendar.from_file(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json"),
    )
    reminder = Mission04Reminder(repo, calendar, RecordingDelivery())

    assert reminder.emit_once(
        date(2026, 12, 29),
        checked_at=now,
        lease=lease,
        authenticated=True,
    ) is True
    assert emitted == [
        "NEXUS power-up reminder: market session is open for 2026-12-29.\n"
        "Kite is authenticated, but both workers are not confirmed armed."
    ]


def test_invalid_session_on_2027_trading_day_sends_due_reminder(repo):
    now = datetime(2027, 1, 25, 9, 10, tzinfo=IST)
    repo._clock = lambda: now.astimezone(UTC)
    lease = repo.acquire_worker_lease(
        "invalid-session-owner",
        lease_duration=timedelta(minutes=5),
    )
    emitted = []

    class RecordingDelivery:
        def emit(self, reminder):
            emitted.append(reminder.message)

    calendar = TradingCalendar.from_file(
        Path("data/mission04/nse_trading_calendar_2027.json"),
    )
    reminder = Mission04Reminder(repo, calendar, RecordingDelivery())

    assert reminder.emit_once(
        date(2027, 1, 25),
        checked_at=now,
        lease=lease,
        authenticated=False,
    ) is True
    assert len(emitted) == 1


@pytest.mark.parametrize(
    "trading_date",
    [date(2027, 1, 26), date(2027, 1, 30), date(2027, 1, 31)],
)
def test_reminder_suppresses_holidays_and_weekends(repo, trading_date):
    now = datetime(2027, 1, 25, 9, 10, tzinfo=IST)
    repo._clock = lambda: now.astimezone(UTC)
    lease = repo.acquire_worker_lease(
        f"closed-owner-{trading_date.isoformat()}",
        lease_duration=timedelta(minutes=5),
    )
    emitted = []

    class RecordingDelivery:
        def emit(self, reminder):
            emitted.append(reminder.message)

    calendar = TradingCalendar.from_file(
        Path("data/mission04/nse_trading_calendar_2027.json"),
    )
    reminder = Mission04Reminder(repo, calendar, RecordingDelivery())

    assert reminder.emit_once(
        trading_date,
        checked_at=now,
        lease=lease,
        authenticated=False,
    ) is False
    assert emitted == []


def test_worker_waiting_for_auth_persists_lifecycle(repo):
    now = datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC)
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )
    session = worker.run_cycle()
    assert session.lifecycle_state is Mission04LifecycleState.WAITING_FOR_AUTH


def test_worker_rejects_provisional_2027_open_calendar(repo):
    now = datetime(2027, 1, 25, 9, 20, tzinfo=IST).astimezone(UTC)
    provisional_calendar = TradingCalendar.from_file(
        "data/mission04/nse_trading_calendar_2027.json",
    )
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=provisional_calendar,
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )

    session = worker.run_cycle()

    assert session.lifecycle_state is Mission04LifecycleState.ERROR
    assert session.reason == "Provisional operator-provided calendar is not trusted for trading."


def test_worker_accepts_older_2027_operator_confirmation(repo):
    now = datetime(2027, 1, 25, 9, 20, tzinfo=IST).astimezone(UTC)
    artifact = json.loads(
        Path("deploy/calendars/mission04-2027-operator-confirmed.json").read_text(
            encoding="utf-8"
        )
    )
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=TradingCalendar(artifact),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )

    assert worker.run_cycle().lifecycle_state is Mission04LifecycleState.WAITING_FOR_AUTH


def test_worker_start_restart_does_not_create_duplicate_session(repo):
    now = datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC)
    auth = AuthenticationStatus(
        True,
        now,
        "auth-epoch-1",
    )
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(auth),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )
    first = worker.run_cycle()
    original_lease = worker._lease
    clock_values = [original_lease.expires_at + timedelta(seconds=1)]
    repo._clock = lambda: clock_values[0]
    restarted = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(auth),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        owner_id="mission04-worker-restarted",
    )
    second = restarted.run_cycle()
    assert first.session_id == second.session_id
    assert repo.get_session_by_date(date(2026, 12, 16)) is not None


def test_unresolved_position_from_prior_day_blocks_new_session_and_entry(repo):
    prior_date = date(2026, 12, 16)
    current_date = date(2026, 12, 17)
    current_time = datetime(2026, 12, 17, 10, 0, tzinfo=IST).astimezone(UTC)
    entry_at = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    repo._clock = lambda: current_time
    clock = _Clock(current_time)
    auth = AuthenticationStatus(
        True,
        datetime(2026, 12, 17, 9, 30, tzinfo=IST).astimezone(UTC),
        "auth-next-day",
    )
    worker = Mission04Worker(
        repo,
        clock=clock,
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(auth),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )

    session = replace(
        make_session(session_id="prior-day-open-session", trading_date=prior_date),
        created_at=entry_at - timedelta(minutes=30),
        updated_at=entry_at - timedelta(minutes=30),
    )
    repo.create_session(session)
    waiting = repo.update_session_state(
        session.session_id,
        expected_version=session.version,
        new_state=SessionState.WAITING_AUTH,
        updated_at=entry_at - timedelta(minutes=20),
        calendar_version="synthetic-v1",
    )
    armed = repo.update_session_state(
        session.session_id,
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=entry_at - timedelta(minutes=10),
        calendar_version="synthetic-v1",
        auth_epoch="auth-prior-day",
        auth_baseline_at=entry_at - timedelta(minutes=20),
    )
    opportunity_at = entry_at - timedelta(minutes=15)
    evaluation = make_evaluation(
        evaluation_id="prior-day-evaluation",
        session_id=session.session_id,
        opportunity_at=opportunity_at,
    )
    signal = make_signal(
        signal_id="prior-day-signal",
        evaluation_id=evaluation.evaluation_id,
        session_id=session.session_id,
        opportunity_at=opportunity_at,
    )
    repo.persist_evaluation(evaluation)
    repo.persist_signal(signal)
    trade = make_trade(
        trade_id="prior-day-open-trade",
        session_id=session.session_id,
        signal_id=signal.signal_id,
        trading_date=prior_date,
        entry_at=entry_at,
    )
    repo.record_paper_entry(
        trade,
        entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade),
        lease=worker.start(),
    )

    recovered_session = worker.run_cycle()

    assert recovered_session is not None
    assert recovered_session.session_id == session.session_id
    assert recovered_session.lifecycle_state is Mission04LifecycleState.RECOVERY_REQUIRED
    assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
    assert repo.get_session_by_date(current_date) is None
    assert any(
        event.event_type == "RECOVERY_REQUIRED"
        and event.payload.get("trade_id") == trade.trade_id
        and event.payload.get("paper_only") is True
        for event in repo.system_events(limit=20)
    )


def test_repeated_recovery_does_not_create_another_recovery_event():
    trade = replace(make_trade(), state=TradeState.RECOVERY_REQUIRED)

    class _UnexpectedRepository:
        def __getattr__(self, name):
            raise AssertionError(f"Recovery retry unexpectedly called {name}.")

    result = _require_recovery(
        _UnexpectedRepository(),
        trade,
        decision_at=trade.entry_at + timedelta(minutes=15),
        lease=None,
        reason="FUTURES_QUOTE_UNVERIFIED",
    )

    assert result.status is MonitorStatus.RECOVERY_REQUIRED
    assert result.trade_id == trade.trade_id
    assert result.recovery_reason == "FUTURES_QUOTE_UNVERIFIED"


@pytest.mark.parametrize("failure_point", ["instrument_master", "authentication"])
def test_open_position_with_unverified_data_enters_recovery(repo, failure_point):
    now = datetime(2026, 12, 16, 10, 30, tzinfo=IST).astimezone(UTC)
    entry_at = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    repo._clock = lambda: now
    clock = _Clock(now)
    auth_status = AuthenticationStatus(
        True,
        datetime(2026, 12, 16, 9, 0, tzinfo=IST).astimezone(UTC),
        "auth-epoch-1",
    )

    class _UnavailableMaster:
        def fetch_contract_metadata(self, reference_at):
            raise MarketDataUnavailableError("Synthetic instrument master unavailable.")

    class _UnavailableAuthentication:
        def verify(self, reference_at):
            raise MarketDataUnavailableError("Synthetic authentication unavailable.")

    worker = Mission04Worker(
        repo,
        clock=clock,
        calendar=_calendar_open(),
        authentication=(
            _UnavailableAuthentication()
            if failure_point == "authentication"
            else FakeAuthenticationReadiness(auth_status)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=(
            _MasterProvider()
            if failure_point == "authentication"
            else _UnavailableMaster()
        ),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )
    session = replace(
        make_session(
            session_id="monitoring-failure-session",
            trading_date=date(2026, 12, 16),
        ),
        created_at=entry_at - timedelta(minutes=30),
        updated_at=entry_at - timedelta(minutes=30),
    )
    repo.create_session(session)
    waiting = repo.update_session_state(
        session.session_id,
        expected_version=session.version,
        new_state=SessionState.WAITING_AUTH,
        updated_at=entry_at - timedelta(minutes=25),
        calendar_version="synthetic-v1",
    )
    repo.update_session_state(
        session.session_id,
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=entry_at - timedelta(minutes=20),
        calendar_version="synthetic-v1",
        auth_epoch="auth-epoch-1",
        auth_baseline_at=entry_at - timedelta(minutes=20),
    )
    opportunity_at = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)
    evaluation = make_evaluation(
        evaluation_id="monitoring-failure-evaluation",
        session_id=session.session_id,
        opportunity_at=opportunity_at,
    )
    signal = make_signal(
        signal_id="monitoring-failure-signal",
        evaluation_id=evaluation.evaluation_id,
        session_id=session.session_id,
        opportunity_at=opportunity_at,
    )
    repo.persist_evaluation(evaluation)
    repo.persist_signal(signal)
    trade = make_trade(
        trade_id="monitoring-failure-trade",
        session_id=session.session_id,
        signal_id=signal.signal_id,
        trading_date=date(2026, 12, 16),
        entry_at=entry_at,
    )
    repo.record_paper_entry(
        trade,
        entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade),
        lease=worker.start(),
    )

    recovered_session = worker.run_cycle()

    assert recovered_session.lifecycle_state is Mission04LifecycleState.RECOVERY_REQUIRED
    assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
    assert any(
        event.payload.get("reason")
        == (
            "AUTHENTICATION_UNVERIFIED:MarketDataUnavailableError"
            if failure_point == "authentication"
            else "OPEN_POSITION_DATA_UNVERIFIED:MarketDataUnavailableError"
        )
        for event in repo.system_events(limit=20)
    )


def test_task_claim_is_exclusive_for_concurrent_workers(repo):
    now = datetime(2026, 12, 16, 9, 10, tzinfo=IST).astimezone(UTC)
    repo._clock = lambda: now
    lease = repo.acquire_worker_lease(
        "concurrent-owner",
        lease_duration=timedelta(minutes=5),
    )
    barrier = Barrier(2)

    def claim():
        barrier.wait()
        return repo.claim_scheduler_task(
            trading_date=date(2026, 12, 16),
            task_name="CONCURRENT_TEST",
            scheduled_at=now,
            lease=lease,
        )[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    assert results.count(True) == 1
    assert results.count(False) == 1


def test_crashed_task_is_reclaimed_after_lease_expiry_and_stale_owner_is_fenced(repo):
    now = datetime(2026, 12, 16, 9, 10, tzinfo=IST).astimezone(UTC)
    clock_values = [now]
    repo._clock = lambda: clock_values[0]
    first_lease = repo.acquire_worker_lease(
        "crashed-owner",
        lease_duration=timedelta(seconds=30),
    )
    first, claimed = repo.claim_scheduler_task(
        trading_date=date(2026, 12, 16),
        task_name="CRASH_TEST",
        scheduled_at=now,
        lease=first_lease,
    )
    assert claimed is True

    clock_values[0] = first_lease.expires_at + timedelta(seconds=1)
    second_lease = repo.acquire_worker_lease(
        "recovery-owner",
        lease_duration=timedelta(minutes=1),
    )
    recovered, reclaimed = repo.claim_scheduler_task(
        trading_date=date(2026, 12, 16),
        task_name="CRASH_TEST",
        scheduled_at=clock_values[0],
        lease=second_lease,
    )
    assert reclaimed is True
    assert recovered.attempt_count == first.attempt_count + 1

    from app.mission04.models import SchedulerTaskStatus
    from app.mission04.repository import StaleWorkerLeaseError

    with pytest.raises(StaleWorkerLeaseError):
        repo.complete_scheduler_task(
            trading_date=date(2026, 12, 16),
            task_name="CRASH_TEST",
            completed_at=clock_values[0],
            status=SchedulerTaskStatus.SUCCEEDED,
            expected_attempt_count=first.attempt_count,
            lease=first_lease,
        )


def test_expired_running_task_can_be_reclaimed_but_live_claim_cannot(repo):
    now = datetime(2026, 12, 16, 9, 10, tzinfo=IST).astimezone(UTC)
    clock_values = [now]
    repo._clock = lambda: clock_values[0]
    lease = repo.acquire_worker_lease(
        "task-owner",
        lease_duration=timedelta(seconds=10),
    )
    task, claimed = repo.claim_scheduler_task(
        trading_date=date(2026, 12, 16),
        task_name="RUNNING_CRASH",
        scheduled_at=now,
        lease=lease,
    )
    assert claimed
    _, duplicate_claim = repo.claim_scheduler_task(
        trading_date=date(2026, 12, 16),
        task_name="RUNNING_CRASH",
        scheduled_at=now + timedelta(seconds=1),
        lease=lease,
    )
    assert duplicate_claim is False

    clock_values[0] = lease.expires_at + timedelta(seconds=1)
    replacement = repo.acquire_worker_lease(
        "replacement-owner",
        lease_duration=timedelta(minutes=1),
    )
    recovered, reclaimed = repo.claim_scheduler_task(
        trading_date=date(2026, 12, 16),
        task_name="RUNNING_CRASH",
        scheduled_at=clock_values[0],
        lease=replacement,
    )
    assert reclaimed is True
    assert recovered.attempt_count == task.attempt_count + 1


def test_worker_run_forever_repeats_until_graceful_stop(repo):
    now = datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC)
    repo._clock = lambda: now
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        owner_id="mission04-worker-graceful-stop",
        lease_duration=timedelta(seconds=10),
    )
    cycles = []
    worker.run_cycle = lambda: cycles.append(now)
    worker.repository.get_trade_by_date = lambda _trading_date: type(
        "OpenTrade", (), {"state": TradeState.OPEN}
    )()
    stop = [False]
    wait_intervals = []

    def wait(seconds: float) -> None:
        wait_intervals.append(seconds)
        if len(cycles) == 3:
            stop[0] = True

    worker.run_forever(stop_requested=lambda: stop[0], wait=wait)

    assert len(cycles) == 3
    assert len(wait_intervals) == 13
    assert all(interval == 5 for interval in wait_intervals)
    assert worker._lease is None
    with repo.database.transaction() as connection:
        row = connection.execute(
            "SELECT fencing_token, released_at FROM worker_leases "
            "WHERE lease_name = 'mission04'"
        ).fetchone()
    assert row["fencing_token"] == 1
    assert datetime.fromisoformat(row["released_at"].replace("Z", "+00:00")) == now


def test_open_trade_monitor_interval_accounts_for_cycle_duration(repo):
    now = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    clock = _Clock(now)
    repo._clock = clock
    worker = Mission04Worker(
        repo, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(), futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(), execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )
    worker.run_cycle = lambda: setattr(clock, "value", clock.value + timedelta(seconds=3))
    worker.repository.get_trade_by_date = lambda _date: type(
        "OpenTrade", (), {"state": TradeState.OPEN}
    )()
    waits = []
    stopped = [False]

    def wait(seconds):
        waits.append(seconds)
        stopped[0] = True

    worker.run_forever(stop_requested=lambda: stopped[0], wait=wait)

    assert waits == [27]


@pytest.mark.parametrize(
    ("local_time", "expected_seconds"),
    (
        (time(9, 0), 600),
        (time(9, 10), 900),
        (time(9, 40), 300),
        (time(9, 45), 900),
        (time(10, 7), 480),
        (time(14, 29), 60),
        (time(14, 30), 900),
    ),
)
def test_worker_cycles_align_to_market_schedule(local_time, expected_seconds):
    reference_at = datetime.combine(date(2026, 12, 16), local_time, IST)
    assert (
        Mission04Worker._seconds_until_next_cycle(reference_at)
        == expected_seconds
    )


def test_worker_start_rejects_duplicate_and_preserves_fencing_token(repo):
    now = datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC)
    repo._clock = lambda: now
    common = {
        "clock": _Clock(now),
        "calendar": _calendar_open(),
        "authentication": FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        "spot_provider": _SpotProvider(),
        "futures_provider": _FuturesProvider(),
        "instrument_metadata": _MasterProvider(),
        "execution_policy": _policy(),
        "master_freshness": MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    }
    first = Mission04Worker(
        repo,
        owner_id="mission04-worker-first",
        **common,
    )
    second = Mission04Worker(
        repo,
        owner_id="mission04-worker-second",
        **common,
    )

    first_lease = first.start()
    from app.mission04.repository import LeaseUnavailableError

    with pytest.raises(LeaseUnavailableError):
        second.start()

    first.stop()
    from app.mission04.repository import StaleWorkerLeaseError

    with pytest.raises(StaleWorkerLeaseError):
        repo.heartbeat_worker_lease(
            first_lease,
            lease_duration=timedelta(minutes=5),
        )
    second_lease = second.start()
    assert second_lease.fencing_token == first_lease.fencing_token + 1
    second.stop()


def test_worker_releases_lease_when_cycle_fails(repo):
    now = datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC)
    repo._clock = lambda: now
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )
    worker.run_cycle = lambda: (_ for _ in ()).throw(RuntimeError("synthetic failure"))

    from app.mission04.worker import WorkerRunError

    with pytest.raises(WorkerRunError):
        worker.run_forever(
            stop_requested=lambda: False,
            wait=lambda _seconds: None,
            max_consecutive_failures=1,
        )

    assert worker._lease is None
    with repo.database.transaction() as connection:
        row = connection.execute(
            "SELECT released_at FROM worker_leases WHERE lease_name = 'mission04'"
        ).fetchone()
    assert datetime.fromisoformat(row["released_at"].replace("Z", "+00:00")) == now


def test_worker_rejects_missing_latest_completed_candle(repo, monkeypatch):
    from app.mission04 import strategy_history

    class MissingLatest(_FlatCompletedSpot):
        def fetch_historical_spot_candles(self, instrument, **kwargs):
            batch = super().fetch_historical_spot_candles(instrument, **kwargs)
            return replace(batch, candles=batch.candles[:-1])

    now = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)
    clock = _Clock(now)
    repo._clock = clock
    auth = _MutableAuthentication()
    auth.status = AuthenticationStatus(True, now - timedelta(minutes=10), "auth-1")
    worker = Mission04Worker(
        repo,
        clock=clock,
        calendar=_calendar_open(),
        authentication=auth,
        spot_provider=MissingLatest(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        reminder=Mission04Reminder(repo, _calendar_open(), ConsoleReminderDelivery()),
    )
    monkeypatch.setattr(
        strategy_history,
        "prepare_strategy_input",
        lambda *args, **kwargs: pytest.fail("Incomplete data reached strategy evaluation."),
    )

    session = worker.run_cycle()
    assert session.lifecycle_state is Mission04LifecycleState.ERROR
    assert "coverage" in session.reason.lower()
    assert repo.get_trade_by_date(date(2026, 12, 16)) is None


@pytest.mark.parametrize("old_version", ["dwma10-v1", "dwma10-v2"])
def test_worker_blocks_new_entries_in_old_strategy_session(repo, old_version):
    now = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    repo._clock = _Clock(now)
    repo.create_session(
        replace(
            make_session(trading_date=now.astimezone(IST).date()),
            strategy_version=old_version,
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
    )
    worker = Mission04Worker(
        repo,
        clock=_Clock(now),
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, now - timedelta(minutes=10), "auth-1")
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )

    session = worker.run_cycle()

    assert session.lifecycle_state is Mission04LifecycleState.ERROR
    assert "strategy version" in session.reason
    assert "new entries are blocked" in session.reason
    assert repo.get_trade_by_date(now.astimezone(IST).date()) is None


def test_full_synthetic_lifecycle_from_powerup_to_day_lock(repo, capsys):
    clock = _Clock(datetime(2026, 12, 16, 9, 5, tzinfo=IST).astimezone(UTC))
    repo._clock = clock
    auth = _MutableAuthentication()
    spot = _FlatCompletedSpot()
    reminder = Mission04Reminder(repo, _calendar_open(), ConsoleReminderDelivery())
    worker = Mission04Worker(
        repo,
        clock=clock,
        calendar=_calendar_open(),
        authentication=auth,
        spot_provider=spot,
        futures_provider=_FuturesProvider(),
        instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        reminder=reminder,
    )

    assert worker.run_cycle() is None
    assert repo.get_session_by_date(date(2026, 12, 16)) is None

    clock.value = datetime(2026, 12, 16, 9, 10, tzinfo=IST).astimezone(UTC)
    session = worker.run_cycle()
    assert session.lifecycle_state is Mission04LifecycleState.WAITING_FOR_AUTH
    assert repo.scheduler_task(date(2026, 12, 16), "POWER_UP_REMINDER").status.value == "SUCCEEDED"
    assert worker.run_cycle().lifecycle_state is Mission04LifecycleState.WAITING_FOR_AUTH
    assert capsys.readouterr().out.count("power-up reminder") == 1

    clock.value = datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC)
    auth.status = AuthenticationStatus(True, clock.value, "auth-1")
    session = worker.run_cycle()
    assert session.lifecycle_state is Mission04LifecycleState.SESSION_ARMED
    assert session.auth_baseline_at == clock.value

    clock.value = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)
    session = worker.run_cycle()
    assert session.lifecycle_state is Mission04LifecycleState.SCANNING
    assert spot.calls == 1
    assert spot.start_times == [datetime(2026, 11, 30, 9, 15, tzinfo=IST)]

    clock.value = datetime(2026, 12, 16, 14, 29, tzinfo=IST).astimezone(UTC)
    assert worker.run_cycle().lifecycle_state is Mission04LifecycleState.SCANNING
    assert spot.calls == 2

    clock.value = datetime(2026, 12, 16, 14, 30, tzinfo=IST).astimezone(UTC)
    session = worker.run_cycle()
    assert session.lifecycle_state is Mission04LifecycleState.DAY_LOCKED
    assert session.state.value == "NO_TRADE"
    assert repo.get_trade_by_date(date(2026, 12, 16)) is None

    clock.value = datetime(2026, 12, 16, 15, 0, tzinfo=IST).astimezone(UTC)
    assert worker.run_cycle().lifecycle_state is Mission04LifecycleState.DAY_LOCKED


@pytest.mark.parametrize(
    "restart_time",
    [
        (9, 5),
        (9, 20),
        (9, 45),
        (11, 0),
        (14, 29),
        (14, 30),
        (14, 50),
        (15, 0),
        (15, 1),
    ],
)
def test_restart_boundaries_never_replay_entry_after_cutoff(repo, restart_time):
    hour, minute = restart_time
    now = datetime(2026, 12, 16, hour, minute, tzinfo=IST).astimezone(UTC)
    clock = _Clock(now)
    repo._clock = clock
    worker = Mission04Worker(
        repo,
        clock=clock,
        calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(False, None, None)
        ),
        spot_provider=_SpotProvider(),
        futures_provider=_FuturesProvider(),
        instrument_metadata=_MasterProvider(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )
    result = worker.run_cycle()
    if hour == 9 and minute == 5:
        assert result is None
    elif (hour, minute) >= (14, 30):
        assert result.lifecycle_state is Mission04LifecycleState.DAY_LOCKED
        assert result.state.value == "NO_TRADE"
    else:
        assert result.lifecycle_state is Mission04LifecycleState.WAITING_FOR_AUTH
    assert repo.get_trade_by_date(date(2026, 12, 16)) is None


@pytest.mark.parametrize("fetch_crosses_close", [False, True])
def test_post_close_recovery_squares_off_before_monitoring_gap_check(fetch_crosses_close):
    trading_date = date(2026, 12, 16)
    closed_at = datetime(2026, 12, 16, 15, 0, tzinfo=IST).astimezone(UTC)
    decision_at = closed_at - timedelta(seconds=2) if fetch_crosses_close else closed_at
    entry_at = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    trade = make_trade(trading_date=trading_date, entry_at=entry_at)
    contract = replace(trade.contract, master_fetched_at=decision_at)
    trade = replace(trade, contract=contract, direction=Direction.LONG)
    selected = SelectedContract(
        exchange=contract.exchange,
        segment=contract.segment,
        instrument_type=contract.instrument_type,
        tradingsymbol=contract.tradingsymbol,
        instrument_token=contract.instrument_token,
        underlying_identity=contract.underlying,
        expiry=contract.expiry,
        lot_size=contract.lot_size,
        contract_cycle="MONTHLY",
        master_fetched_at=decision_at,
        master_fingerprint=contract.master_fingerprint,
        selection_date=trading_date,
        selection_reason="synthetic-current-month-contract",
    )
    session = replace(
        make_session(trading_date=trading_date),
        state=SessionState.POSITION_OPEN,
    )

    class _Repository:
        exit_command = None
        events = []

        def get_trade(self, trade_id):
            return trade

        def get_session(self, session_id):
            return session

        def latest_trade_snapshot(self, *args, **kwargs):
            return None

        def persist_system_event(self, event):
            self.events.append(event)
            return True

        def record_paper_exit(self, command, *, lease):
            self.exit_command = command
            return True

        def trade_has_unverified_monitoring_gap(self, trade_id):
            return any(
                event.event_type == "FUTURES_MONITORING_GAP_UNVERIFIED"
                for event in self.events
            )

    class _CurrentQuote:
        def fetch_futures_quote(self, instrument):
            return FuturesQuote(
                instrument=contract,
                last_price=Decimal("25050.00"),
                tick_size=Decimal("0.05"),
                source_timestamp=closed_at,
                received_at=closed_at,
                source="synthetic",
            )

    repository = _Repository()
    result = monitor_open_trade(
        repository,
        trade.trade_id,
        selected,
        _CurrentQuote(),
        spot_instrument=SpotInstrument(
            exchange="NSE",
            segment="INDICES",
            instrument_type="EQ",
            tradingsymbol="NIFTY 50",
            instrument_token=256265,
            underlying_identity="NIFTY 50",
        ),
        spot_provider=_EmptyCompletedSpot(),
        spot_candles=CandleSelectionResult((), (), ()),
        session_window=TradingSessionWindow(
            trading_date=trading_date,
            open_at=datetime(2026, 12, 16, 9, 15, tzinfo=IST),
            close_at=datetime(2026, 12, 16, 15, 0, tzinfo=IST),
            calendar_version="synthetic-v1",
            source_reference="synthetic",
        ),
        decision_at=decision_at,
        lease=object(),
        policy=_policy(),
        clock=lambda: closed_at,
    )
    assert result.status is MonitorStatus.EXITED
    assert repository.exit_command.reason.value == "SQUARE_OFF"
    assert repository.exit_command.payload["monitoring_gap_unverified"] is True


def test_open_trade_auth_expiry_recovers_and_squares_off_after_restart(repo):
    trading_date = date(2026, 12, 16)
    auth = _MutableAuthentication()
    clock = _Clock(datetime(2026, 12, 16, 9, 20, tzinfo=IST).astimezone(UTC))

    class _PositionQuotes:
        def fetch_futures_quote(self, instrument):
            return FuturesQuote(
                instrument=instrument,
                last_price=Decimal("25050.00"),
                tick_size=Decimal("0.05"),
                source_timestamp=clock.value,
                received_at=clock.value,
                source="synthetic",
            )

    class _UnavailableSpotQuote(_EmptyCompletedSpot):
        def fetch_latest_spot_quote(self, instrument):
            raise MarketDataUnavailableError("Synthetic spot quote unavailable.")

    worker = Mission04Worker(
        repo,
        clock=clock,
        calendar=_calendar_open(),
        authentication=auth,
        spot_provider=_UnavailableSpotQuote(),
        futures_provider=_PositionQuotes(),
        instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(),
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
    )

    auth.status = AuthenticationStatus(
        True,
        datetime(2026, 12, 16, 9, 0, tzinfo=IST).astimezone(UTC),
        "auth-1",
    )
    session = replace(
        make_session(session_id="position-session", trading_date=trading_date),
        created_at=datetime(2026, 12, 16, 9, 0, tzinfo=IST).astimezone(UTC),
        updated_at=datetime(2026, 12, 16, 9, 0, tzinfo=IST).astimezone(UTC),
    )
    repo.create_session(session)
    waiting = repo.update_session_state(
        session.session_id,
        expected_version=session.version,
        new_state=SessionState.WAITING_AUTH,
        updated_at=datetime(2026, 12, 16, 9, 5, tzinfo=IST).astimezone(UTC),
        calendar_version="synthetic-v1",
    )
    armed = repo.update_session_state(
        session.session_id,
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=clock.value,
        calendar_version="synthetic-v1",
        auth_epoch="auth-1",
        auth_baseline_at=auth.status.verified_at,
    )
    opportunity_at = datetime(2026, 12, 16, 9, 15, tzinfo=IST).astimezone(UTC)
    evaluation = make_evaluation(
        evaluation_id="position-evaluation",
        session_id=session.session_id,
        opportunity_at=opportunity_at,
    )
    signal = make_signal(
        signal_id="position-signal",
        evaluation_id=evaluation.evaluation_id,
        session_id=session.session_id,
        opportunity_at=opportunity_at,
    )
    repo.persist_evaluation(evaluation)
    repo.persist_signal(signal)
    entry_at = datetime(2026, 12, 16, 9, 16, tzinfo=IST).astimezone(UTC)
    contract = SelectedFuturesContract(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DECFUT",
        instrument_token=999,
        expiry=date(2026, 12, 31),
        lot_size=65,
        master_fetched_at=clock.value,
        master_fingerprint="synthetic-master-hash",
    )
    trade = replace(
        make_trade(
            trade_id="position-trade",
            session_id=session.session_id,
            signal_id=signal.signal_id,
            trading_date=trading_date,
            entry_at=entry_at,
        ),
        contract=contract,
        quantity=contract.lot_size,
    )
    lease = worker.start()
    repo.record_paper_entry(
        trade,
        entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade),
        lease=lease,
    )

    clock.value = datetime(2026, 12, 16, 9, 21, tzinfo=IST).astimezone(UTC)
    auth.status = AuthenticationStatus(False, None, None)
    session = worker.run_cycle()
    assert repo.get_trade(trade.trade_id).state.value == "RECOVERY_REQUIRED"
    assert session.lifecycle_state is Mission04LifecycleState.RECOVERY_REQUIRED

    clock.value = datetime(2026, 12, 16, 9, 22, tzinfo=IST).astimezone(UTC)
    auth.status = AuthenticationStatus(True, clock.value, "auth-2")
    session = worker.run_cycle()
    assert repo.get_trade(trade.trade_id).state.value == "RECOVERY_REQUIRED"
    assert session.lifecycle_state is Mission04LifecycleState.RECOVERY_REQUIRED
    recovery_events = [
        event
        for event in repo.system_events(limit=20)
        if event.event_type == "RECOVERY_REQUIRED"
        and event.payload.get("trade_id") == trade.trade_id
    ]
    assert len(recovery_events) == 1
    assert recovery_events[0].payload["reason"] == "AUTHENTICATION_UNAVAILABLE"

    clock.value = datetime(2026, 12, 16, 15, 0, tzinfo=IST).astimezone(UTC)
    with repo.database.transaction() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_square_off BEFORE UPDATE ON paper_trades
            WHEN NEW.status = 'CLOSED_SQUARE_OFF'
            BEGIN SELECT RAISE(ABORT, 'injected square-off write failure'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected square-off write failure"):
        worker.run_cycle()
    assert repo.get_trade(trade.trade_id).state.value == "OPEN"
    with repo.database.transaction() as connection:
        connection.execute("DROP TRIGGER reject_square_off")

    session = worker.run_cycle()
    closed = repo.get_trade(trade.trade_id)
    assert closed.state.value == "CLOSED_SQUARE_OFF"
    assert session.lifecycle_state is Mission04LifecycleState.DAY_COMPLETE
    worker.run_cycle()
    assert sum(
        event.event_type.value == "PAPER_EXIT"
        for event in repo.trade_events(trade.trade_id)
    ) == 1
