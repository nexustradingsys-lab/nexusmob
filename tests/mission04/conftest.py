from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.mission04.database import Mission04Database
from app.mission04.models import (
    Direction,
    EvaluationResult,
    ExitConditionObservation,
    ExitReason,
    MarketRole,
    MarketSnapshot,
    PaperExitCommand,
    PaperTrade,
    ScanEvaluation,
    SelectedFuturesContract,
    SessionState,
    Signal,
    SpotCandle,
    TradeEvent,
    TradeEventType,
    TradeState,
    TradingSession,
)
from app.mission04.repository import Mission04Repository


UTC = timezone.utc
BASE = datetime(2026, 12, 20, 7, 0, tzinfo=UTC)
TRADING_DATE = BASE.date()


@pytest.fixture
def db(tmp_path: Path) -> Mission04Database:
    return Mission04Database(tmp_path / "mission04.sqlite3")


@pytest.fixture
def repo(db: Mission04Database) -> Mission04Repository:
    return Mission04Repository(db, clock=lambda: BASE)


def make_session(
    *,
    session_id: str = "session-1",
    trading_date: date = TRADING_DATE,
    state: SessionState = SessionState.CALENDAR_CHECK,
    version: int = 0,
    baseline: datetime | None = None,
) -> TradingSession:
    return TradingSession(
        session_id=session_id,
        trading_date=trading_date,
        state=state,
        calendar_version=None,
        auth_epoch=None,
        auth_baseline_at=baseline,
        last_entry_candle_close_at=None,
        strategy_version="dwma10-v1",
        started_at=None,
        finished_at=None,
        reason=None,
        version=version,
        created_at=BASE,
        updated_at=BASE,
    )


def arm_session(repo: Mission04Repository, *, session_id: str = "session-1") -> TradingSession:
    repo.create_session(make_session(session_id=session_id))
    waiting = repo.update_session_state(
        session_id,
        expected_version=0,
        new_state=SessionState.WAITING_AUTH,
        updated_at=BASE + timedelta(seconds=1),
        calendar_version="nse-calendar-test",
    )
    return repo.update_session_state(
        session_id,
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=BASE + timedelta(seconds=2),
        auth_epoch="auth-epoch-1",
        auth_baseline_at=BASE,
    )


def make_evaluation(
    *,
    evaluation_id: str = "eval-1",
    session_id: str = "session-1",
    opportunity_at: datetime = BASE + timedelta(minutes=45),
    result: EvaluationResult = EvaluationResult.LONG,
) -> ScanEvaluation:
    return ScanEvaluation(
        evaluation_id=evaluation_id,
        session_id=session_id,
        candle_b_close_at=opportunity_at,
        strategy_version="dwma10-v1",
        result=result,
        evaluation_data={"candle_a": {"dwma": 100.0}, "candle_b": {"complete": True}},
        created_at=opportunity_at,
    )


def make_signal(
    *,
    signal_id: str = "signal-1",
    evaluation_id: str = "eval-1",
    session_id: str = "session-1",
    opportunity_at: datetime = BASE + timedelta(minutes=45),
    direction: Direction = Direction.LONG,
) -> Signal:
    candle_b_open = opportunity_at - timedelta(minutes=15)
    return Signal(
        signal_id=signal_id,
        evaluation_id=evaluation_id,
        session_id=session_id,
        direction=direction,
        candle_a_open_at=candle_b_open - timedelta(minutes=15),
        candle_b_open_at=candle_b_open,
        opportunity_at=opportunity_at,
        strategy_version="dwma10-v1",
        values={"dwma_a": 100.0, "a_close": 101.0, "b_high": 102.0},
        created_at=opportunity_at,
    )


def make_contract() -> SelectedFuturesContract:
    return SelectedFuturesContract(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DECFUT",
        instrument_token=987654,
        expiry=date(2026, 12, 31),
        lot_size=65,
        master_fetched_at=BASE,
        master_fingerprint="synthetic-master-hash",
    )


def make_trade(
    *,
    trade_id: str = "trade-1",
    session_id: str = "session-1",
    signal_id: str = "signal-1",
    trading_date: date = TRADING_DATE,
    direction: Direction = Direction.LONG,
    entry_at: datetime = BASE + timedelta(minutes=46),
) -> PaperTrade:
    entry_price = 25000.0
    spot_entry_price = 25000.0
    target = (
        spot_entry_price + 100
        if direction is Direction.LONG
        else spot_entry_price - 100
    )
    return PaperTrade(
        trade_id=trade_id,
        session_id=session_id,
        trading_date=trading_date,
        signal_id=signal_id,
        direction=direction,
        state=TradeState.OPEN,
        contract=make_contract(),
        quantity=65,
        entry_price=entry_price,
        entry_at=entry_at,
        target_price=target,
        target_basis="SPOT",
        spot_entry_price=spot_entry_price,
        exit_price=None,
        exit_at=None,
        exit_reason=None,
        version=0,
        created_at=entry_at,
        updated_at=entry_at,
    )


def make_entry_event(trade: PaperTrade) -> TradeEvent:
    return TradeEvent(
        event_id=f"{trade.trade_id}-entry-event",
        trade_id=trade.trade_id,
        sequence=1,
        idempotency_key=f"{trade.trade_id}-entry-key",
        event_type=TradeEventType.PAPER_ENTRY,
        occurred_at=trade.entry_at,
        payload={"direction": trade.direction.value, "entry_price": trade.entry_price},
    )


def make_entry_snapshot(trade: PaperTrade) -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id=f"{trade.trade_id}-entry-snapshot",
        session_id=trade.session_id,
        trade_id=trade.trade_id,
        role=MarketRole.FUTURES,
        instrument_token=trade.contract.instrument_token,
        sampled_at=trade.entry_at,
        source_at=trade.entry_at,
        last_price=trade.entry_price,
        freshness="FRESH",
        source="synthetic",
        idempotency_key=f"{trade.trade_id}-entry-cmp",
    )


def make_exit_command(
    trade: PaperTrade,
    *,
    reason: ExitReason = ExitReason.TARGET,
    observed: tuple[ExitReason, ...] | None = None,
    exit_at: datetime | None = None,
) -> PaperExitCommand:
    occurred = exit_at or trade.entry_at + timedelta(minutes=30)
    conditions = observed or (reason,)
    return PaperExitCommand(
        trade_id=trade.trade_id,
        event_id=f"{trade.trade_id}-exit-event",
        idempotency_key=f"{trade.trade_id}-exit-key",
        reason=reason,
        exit_price=trade.target_price if reason is ExitReason.TARGET else trade.entry_price - 1,
        exit_at=occurred,
        observed_conditions=tuple(
            ExitConditionObservation(
                idempotency_key=f"{trade.trade_id}-condition-{item.value.lower()}",
                reason=item,
                occurred_at=occurred,
                details={"observed": True},
            )
            for item in conditions
        ),
        payload={"source": "synthetic"},
    )


def make_system_event(
    *,
    event_id: str = "system-1",
    idempotency_key: str = "daily-powerup-1",
    event_type: str = "POWER_UP",
    severity=None,
    payload: dict | None = None,
):
    from app.mission04.models import EventSeverity, SystemEvent

    return SystemEvent(
        event_id=event_id,
        session_id=None,
        idempotency_key=idempotency_key,
        event_type=event_type,
        severity=severity or EventSeverity.INFO,
        occurred_at=BASE,
        payload=payload or {"state": "READY"},
    )


def make_candle(
    *,
    candle_id: str = "candle-1",
    instrument_token: int = 256265,
    candle_open_at: datetime = BASE,
    open_: float = 100.0,
    high: float = 103.0,
    low: float = 98.0,
    close: float = 101.0,
    received_at: datetime | None = None,
) -> SpotCandle:
    return SpotCandle(
        candle_id=candle_id,
        instrument_token=instrument_token,
        interval="15minute",
        candle_open_at=candle_open_at,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=1.0,
        source="synthetic",
        received_at=received_at or BASE + timedelta(minutes=15),
    )


@pytest.fixture
def entry_context(repo: Mission04Repository):
    session = arm_session(repo)
    evaluation = make_evaluation()
    repo.persist_evaluation(evaluation)
    signal = make_signal()
    repo.persist_signal(signal)
    lease = repo.acquire_worker_lease(
        "owner-1",
        lease_duration=timedelta(hours=2),
    )
    trade = make_trade()
    return session, signal, lease, trade
