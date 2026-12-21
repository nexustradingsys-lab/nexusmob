from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.mission04.candle_engine import CandleSelectionResult, TradingSessionWindow
from app.mission04.instrument_registry import SelectedContract, SpotInstrument
from app.mission04.market_data import SpotQuote
from app.mission04.models import (
    Direction,
    EvaluationResult,
    ExitReason,
    MarketRole,
    SessionState,
    TradeState,
)
from app.mission04.paper_execution import (
    FuturesQuote,
    FuturesQuoteStaleError,
    PaperEntryStatus,
    PaperExecutionPolicy,
    execute_paper_entry,
    require_fresh_futures_quote,
)
from app.mission04.trade_monitor import MonitorStatus, monitor_open_trade
from app.mission04.models import SelectedFuturesContract
from tests.mission04.conftest import (
    make_entry_event,
    make_entry_snapshot,
    make_evaluation,
    make_session,
    make_signal,
    make_trade,
)
from tests.mission04.test_phase7_hardening import candle, spot_instrument


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
BASE = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)


def make_contract() -> SelectedContract:
    return SelectedContract(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="NIFTY26DECFUT",
        instrument_token=987654,
        underlying_identity="NIFTY",
        expiry=date(2026, 12, 31),
        lot_size=65,
        contract_cycle="MONTHLY",
        master_fetched_at=BASE,
        master_fingerprint="synthetic-fingerprint",
        selection_date=date(2026, 12, 16),
        selection_reason="PREFERRED_MONTH",
    )


def make_quote(contract: SelectedContract) -> FuturesQuote:
    return FuturesQuote(
        instrument=SelectedFuturesContract(
            exchange=contract.exchange,
            segment=contract.segment,
            instrument_type=contract.instrument_type,
            underlying=contract.underlying_identity,
            tradingsymbol=contract.tradingsymbol,
            instrument_token=contract.instrument_token,
            expiry=contract.expiry,
            lot_size=contract.lot_size,
            master_fetched_at=contract.master_fetched_at,
            master_fingerprint=contract.master_fingerprint,
        ),
        last_price=Decimal("25000"),
        tick_size=Decimal("0.05"),
        source_timestamp=BASE,
        received_at=BASE,
        source="synthetic",
    )


def test_paper_quote_must_be_fresh_for_decision_time():
    contract = make_contract()
    quote = make_quote(contract)
    try:
        require_fresh_futures_quote(
            quote,
            expected_instrument=quote.instrument,
            reference_at=BASE + timedelta(seconds=31),
            max_age=timedelta(seconds=30),
            clock_skew=timedelta(seconds=1),
        )
    except FuturesQuoteStaleError:
        pass
    else:
        raise AssertionError("Stale futures quote was accepted")


def test_paper_execution_policy_uses_quote_age_and_clock_skew_only():
    policy = PaperExecutionPolicy(
        quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        quote_clock_skew=timedelta(seconds=1),
    )
    assert policy.quote_max_age == timedelta(seconds=30)


def test_entry_fill_and_target_trigger_keep_futures_execution_separate_from_spot():
    trading_date = date(2026, 12, 16)
    entry_at = datetime(2026, 12, 16, 10, 1, tzinfo=IST)
    exit_check_at = entry_at + timedelta(seconds=20)
    session = make_session(
        session_id="separation-session",
        trading_date=trading_date,
        state=SessionState.ARMED,
        baseline=entry_at - timedelta(minutes=10),
    )
    signal = make_signal(
        signal_id="separation-signal",
        evaluation_id="separation-evaluation",
        session_id=session.session_id,
        opportunity_at=entry_at - timedelta(minutes=1),
        direction=Direction.LONG,
    )
    contract = make_contract()
    spot_instrument = SpotInstrument(
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        tradingsymbol="NIFTY 50",
        instrument_token=256265,
        underlying_identity="NIFTY 50",
    )
    policy = PaperExecutionPolicy(
        quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        quote_clock_skew=timedelta(seconds=1),
    )

    class _Repository:
        trade = None
        entry_snapshot = None
        exit_command = None
        events = []

        def get_session(self, session_id):
            return replace(
                session,
                state=SessionState.POSITION_OPEN
                if self.trade is not None
                else SessionState.ARMED,
            )

        def get_signal(self, signal_id):
            return signal if signal_id == signal.signal_id else None

        def get_trade_by_date(self, _trading_date):
            return self.trade

        def record_paper_entry(self, trade, *, entry_event, entry_snapshot, lease):
            self.trade = trade
            self.entry_snapshot = entry_snapshot
            return True

        def get_trade(self, trade_id):
            return self.trade if self.trade.trade_id == trade_id else None

        def latest_trade_snapshot(self, trade_id, *, role):
            assert role is MarketRole.FUTURES
            return self.entry_snapshot

        def persist_market_snapshot(self, snapshot):
            return True

        def persist_system_event(self, event):
            self.events.append(event)
            return True

        def record_paper_exit(self, command, *, lease):
            self.exit_command = command
            return True

        def trade_has_unverified_monitoring_gap(self, trade_id):
            return False

    class _Spot:
        price = 22000.0
        checked_at = entry_at

        def fetch_latest_spot_quote(self, instrument):
            return SpotQuote(
                instrument=instrument,
                last_price=self.price,
                source_timestamp=self.checked_at,
                received_at=self.checked_at,
                source="synthetic-spot",
            )

    class _Futures:
        price = Decimal("25000.00")
        checked_at = entry_at
        requested_tokens = []

        def fetch_futures_quote(self, instrument):
            self.requested_tokens.append(instrument.instrument_token)
            return FuturesQuote(
                instrument=instrument,
                last_price=self.price,
                tick_size=Decimal("0.05"),
                source_timestamp=self.checked_at,
                received_at=self.checked_at,
                source="synthetic-futures",
            )

    repository = _Repository()
    spot = _Spot()
    futures = _Futures()
    session_window = TradingSessionWindow(
        trading_date=trading_date,
        open_at=datetime.combine(trading_date, time(9, 15), IST),
        close_at=datetime.combine(trading_date, time(15, 0), IST),
        calendar_version="synthetic-v1",
        source_reference="synthetic",
    )
    result = execute_paper_entry(
        repository,
        session,
        signal,
        contract,
        futures,
        spot_instrument=spot_instrument,
        spot_provider=spot,
        session_window=session_window,
        decision_at=entry_at,
        lease=object(),
        policy=policy,
    )

    assert result.status is PaperEntryStatus.ENTRY_RECORDED
    assert repository.trade.entry_price == 25000.0
    assert repository.trade.spot_entry_price == 22000.0
    assert repository.trade.target_basis == "SPOT"
    assert repository.trade.target_price == 22100.0
    assert futures.requested_tokens == [contract.instrument_token]

    spot.price = 22100.0
    spot.checked_at = exit_check_at
    futures.price = Decimal("25010.00")
    futures.checked_at = exit_check_at
    monitored = monitor_open_trade(
        repository,
        repository.trade.trade_id,
        contract,
        futures,
        spot_instrument=spot_instrument,
        spot_provider=spot,
        spot_candles=CandleSelectionResult((), (), ()),
        session_window=session_window,
        decision_at=exit_check_at,
        lease=object(),
        policy=policy,
    )

    assert monitored.status is MonitorStatus.EXITED
    assert repository.exit_command.reason.value == "TARGET"
    assert repository.exit_command.exit_price == 25010.0
    target_event = next(
        event
        for event in repository.events
        if event.event_type == "TARGET_REACHED"
    )
    assert target_event.payload["spot_cmp"] == "22100.0"


def _monitoring_gap_context(repo, direction, entry_at, decision_at):
    clock = [decision_at]
    repo._clock = lambda: clock[0]
    trading_date = entry_at.astimezone(IST).date()
    session = replace(
        make_session(session_id="gap-session", trading_date=trading_date),
        created_at=entry_at - timedelta(hours=1),
        updated_at=entry_at - timedelta(hours=1),
    )
    repo.create_session(session)
    waiting = repo.update_session_state(
        session.session_id,
        expected_version=0,
        new_state=SessionState.WAITING_AUTH,
        updated_at=entry_at - timedelta(minutes=30),
    )
    repo.update_session_state(
        session.session_id,
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=entry_at - timedelta(minutes=20),
        auth_epoch="gap-auth",
        auth_baseline_at=entry_at - timedelta(minutes=20),
    )
    opportunity = entry_at - timedelta(minutes=1)
    evaluation = make_evaluation(
        evaluation_id="gap-evaluation", session_id=session.session_id, opportunity_at=opportunity,
        result=EvaluationResult(direction.value),
    )
    signal = make_signal(
        signal_id="gap-signal", evaluation_id=evaluation.evaluation_id,
        session_id=session.session_id, opportunity_at=opportunity, direction=direction,
    )
    repo.persist_evaluation(evaluation)
    repo.persist_signal(signal)
    trade = make_trade(
        trade_id="gap-trade", session_id=session.session_id, signal_id=signal.signal_id,
        trading_date=trading_date, entry_at=entry_at, direction=direction,
    )
    trade = replace(trade, contract=replace(trade.contract, master_fetched_at=entry_at))
    lease = repo.acquire_worker_lease("gap-worker", lease_duration=timedelta(hours=1))
    repo.record_paper_entry(
        trade,
        entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade),
        lease=lease,
    )
    selected = replace(make_contract(), master_fetched_at=decision_at)
    policy = PaperExecutionPolicy(timedelta(seconds=30), timedelta(hours=1), timedelta(seconds=1))
    window = TradingSessionWindow(
        trading_date=trading_date,
        open_at=datetime.combine(trading_date, time(9, 15), IST),
        close_at=datetime.combine(trading_date, time(15, 0), IST),
        calendar_version="synthetic-v1",
        source_reference="synthetic",
    )

    class Futures:
        price = Decimal("25010.00")
        quote_at = None

        def fetch_futures_quote(self, instrument):
            return FuturesQuote(
                instrument=instrument, last_price=self.price, tick_size=Decimal("0.05"),
                source_timestamp=self.quote_at or clock[0],
                received_at=self.quote_at or clock[0], source="synthetic",
            )

    class Spot:
        price = 25000.0
        quote_at = None

        def fetch_latest_spot_quote(self, instrument):
            return SpotQuote(
                instrument=instrument, last_price=self.price,
                source_timestamp=self.quote_at or clock[0],
                received_at=self.quote_at or clock[0], source="synthetic",
            )

    return trade, selected, lease, policy, window, Futures(), Spot(), clock


def _monitor_gap(repo, context, candles=()):
    trade, selected, lease, policy, window, futures, spot, clock = context
    return monitor_open_trade(
        repo, trade.trade_id, selected, futures, spot_instrument=spot_instrument(),
        spot_provider=spot, spot_candles=CandleSelectionResult(tuple(candles), (), ()),
        session_window=window, decision_at=clock[0], lease=lease, policy=policy,
    )


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_gap_recovery_exits_confirmed_stop_at_fresh_price_with_priority(repo, direction):
    entry_at = datetime(2026, 12, 16, 13, 45, 1, tzinfo=IST)
    now = datetime(2026, 12, 16, 14, 30, tzinfo=IST)
    context = _monitoring_gap_context(repo, direction, entry_at, now)
    trade, _, _, _, _, _, spot, _ = context
    spot.price = 25110.0 if direction is Direction.LONG else 24890.0
    first, second = (25000, 24990) if direction is Direction.LONG else (25000, 25010)
    bars = tuple(
        candle(
            datetime(2026, 12, 16, 14, minute, tzinfo=IST),
            open=first, high=max(first, second) + 1,
            low=min(first, second) - 1, close=second,
        )
        for minute in (0, 15)
    )

    result = _monitor_gap(repo, context, bars)

    closed = repo.get_trade(trade.trade_id)
    assert result.status is MonitorStatus.EXITED
    assert result.selected_reason is ExitReason.STOP_LOSS
    assert closed.exit_at == now
    assert closed.exit_price == 25010.0
    assert closed.entry_at == entry_at
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)
    events = repo.trade_events(trade.trade_id)
    exit_event = next(event for event in events if event.event_type.value == "PAPER_EXIT")
    assert exit_event.payload["monitoring_gap_unverified"] is True
    assert sum(event.event_type.value == "PAPER_EXIT" for event in events) == 1
    verification = next(event for event in repo.system_events(limit=100)
                        if event.event_type == "RECOVERY_VERIFIED")
    assert verification.payload["historical_target_status"] == "UNVERIFIED"
    assert verification.payload["spot_candles_verified"] == 2


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_gap_resumes_monitoring_then_uses_original_entry_target(repo, direction):
    entry_at = datetime(2026, 12, 16, 10, 1, tzinfo=IST)
    context = _monitoring_gap_context(repo, direction, entry_at, entry_at + timedelta(seconds=60))
    trade, _, _, _, _, futures, spot, clock = context

    result = _monitor_gap(repo, context)

    assert result.status is MonitorStatus.NO_EXIT
    assert repo.get_trade(trade.trade_id).state is TradeState.OPEN
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)
    clock[0] += timedelta(seconds=20)
    spot.price = 25100.0 if direction is Direction.LONG else 24900.0
    futures.price = Decimal("25020.00")
    result = _monitor_gap(repo, context)

    closed = repo.get_trade(trade.trade_id)
    assert result.selected_reason is ExitReason.TARGET
    assert closed.target_price == spot.price
    assert closed.entry_price == 25000.0
    assert closed.exit_price == 25020.0
    exit_event = next(event for event in repo.trade_events(trade.trade_id)
                      if event.event_type.value == "PAPER_EXIT")
    assert exit_event.payload["monitoring_gap_unverified"] is True


def test_recovery_gap_warning_survives_failure_before_snapshot(repo, monkeypatch):
    from app.mission04 import trade_monitor

    entry_at = datetime(2026, 12, 16, 10, 1, tzinfo=IST)
    context = _monitoring_gap_context(repo, Direction.LONG, entry_at, entry_at + timedelta(seconds=60))
    trade, _, _, _, _, futures, spot, clock = context
    record_observations = trade_monitor._record_market_observations
    def fail_snapshot(*args):
        raise OSError("injected snapshot failure")

    monkeypatch.setattr(trade_monitor, "_record_market_observations", fail_snapshot)

    with pytest.raises(OSError, match="injected snapshot failure"):
        _monitor_gap(repo, context)

    assert repo.get_trade(trade.trade_id).state is TradeState.OPEN
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)
    monkeypatch.setattr(trade_monitor, "_record_market_observations", record_observations)
    clock[0] += timedelta(seconds=20)
    spot.price = 25100.0
    futures.price = Decimal("25020.00")
    assert _monitor_gap(repo, context).selected_reason is ExitReason.TARGET
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)
    exit_events = [
        event for event in repo.trade_events(trade.trade_id)
        if event.event_type.value == "PAPER_EXIT"
    ]
    assert len(exit_events) == 1
    assert exit_events[0].payload["monitoring_gap_unverified"] is True


def test_gap_does_not_invent_past_target_fill_from_candle_high(repo):
    entry_at = datetime(2026, 12, 16, 13, 45, 1, tzinfo=IST)
    now = datetime(2026, 12, 16, 14, 15, tzinfo=IST)
    context = _monitoring_gap_context(repo, Direction.LONG, entry_at, now)
    trade = context[0]
    bar = candle(
        datetime(2026, 12, 16, 14, 0, tzinfo=IST),
        open=25000, high=25150, low=24990, close=25010,
    )

    result = _monitor_gap(repo, context, (bar,))

    assert result.status is MonitorStatus.NO_EXIT
    assert repo.get_trade(trade.trade_id).state is TradeState.OPEN
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)


def test_gap_recovery_waits_for_complete_candles_and_fresh_quotes(repo):
    entry_at = datetime(2026, 12, 16, 13, 45, 1, tzinfo=IST)
    now = datetime(2026, 12, 16, 14, 30, tzinfo=IST)
    context = _monitoring_gap_context(repo, Direction.LONG, entry_at, now)
    trade, _, _, _, _, futures, spot, _ = context
    futures.quote_at = now - timedelta(seconds=31)

    assert _monitor_gap(repo, context).recovery_reason == "FUTURES_QUOTE_UNVERIFIED"
    assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
    futures.quote_at = None
    assert _monitor_gap(repo, context).recovery_reason == "SPOT_COVERAGE_INCOMPLETE"
    assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)
    bars = tuple(
        candle(
            datetime(2026, 12, 16, 14, minute, tzinfo=IST),
            open=25000, high=25001, low=24989, close=24990,
        )
        for minute in (0, 15)
    )
    spot.quote_at = now - timedelta(seconds=31)
    assert _monitor_gap(repo, context, bars).recovery_reason == "SPOT_QUOTE_UNVERIFIED"
    assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
    spot.quote_at = None
    assert _monitor_gap(repo, context, bars).selected_reason is ExitReason.STOP_LOSS
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)


def test_square_off_flags_a_gap_without_blocking_the_exit(repo):
    entry_at = datetime(2026, 12, 16, 13, 45, 1, tzinfo=IST)
    now = datetime(2026, 12, 16, 15, 0, tzinfo=IST)
    context = _monitoring_gap_context(repo, Direction.LONG, entry_at, now)
    trade = context[0]

    result = _monitor_gap(repo, context)

    assert result.selected_reason is ExitReason.SQUARE_OFF
    assert repo.trade_has_unverified_monitoring_gap(trade.trade_id)
    event = next(event for event in repo.trade_events(trade.trade_id)
                 if event.event_type.value == "PAPER_EXIT")
    assert event.payload["monitoring_gap_unverified"] is True
