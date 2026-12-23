from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Callable, Protocol
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import TradingSessionWindow
from app.mission04.instrument_registry import SelectedContract
from app.mission04.market_data import (
    MarketDataMalformedError,
    MarketDataStaleError,
    MarketDataUnavailableError,
    SpotInstrument,
    SpotMarketDataProvider,
    SpotQuote,
    require_fresh_quote,
    validate_spot_instrument,
)
from app.mission04.models import (
    Direction,
    EventSeverity,
    MarketRole,
    MarketSnapshot,
    PaperTrade,
    SelectedFuturesContract,
    SessionState,
    Signal,
    TradeEvent,
    TradeEventType,
    TradeState,
    TradingSession,
    WorkerLease,
    require_aware,
    utc_iso,
)
from app.mission04.repository import (
    DuplicateTradeError,
    Mission04Repository,
)
from app.mission04.trade_events import persist_execution_event


_IST = ZoneInfo("Asia/Kolkata")
_TARGET_POINTS = Decimal("100")


class FuturesQuoteError(RuntimeError):
    """Base class for explicit futures market-data failures."""


class FuturesQuoteUnavailableError(FuturesQuoteError):
    pass


class FuturesQuoteStaleError(FuturesQuoteError):
    pass


class FuturesQuoteMalformedError(FuturesQuoteError):
    pass


class PaperExecutionValidationError(ValueError):
    pass


class PaperEntryStatus(str, Enum):
    ENTRY_RECORDED = "ENTRY_RECORDED"
    ALREADY_RECORDED = "ALREADY_RECORDED"
    BLOCKED = "BLOCKED"


class PaperEntryBlockReason(str, Enum):
    SESSION_UNAVAILABLE = "SESSION_UNAVAILABLE"
    SESSION_NOT_ELIGIBLE = "SESSION_NOT_ELIGIBLE"
    SIGNAL_NOT_PERSISTED = "SIGNAL_NOT_PERSISTED"
    SIGNAL_MISMATCH = "SIGNAL_MISMATCH"
    SIGNAL_NOT_ELIGIBLE = "SIGNAL_NOT_ELIGIBLE"
    SIGNAL_EXPIRED = "SIGNAL_EXPIRED"
    OUTSIDE_ENTRY_WINDOW = "OUTSIDE_ENTRY_WINDOW"
    TRADE_DAY_LOCKED = "TRADE_DAY_LOCKED"
    CONTRACT_INVALID = "CONTRACT_INVALID"
    CONTRACT_EXPIRED = "CONTRACT_EXPIRED"
    MASTER_STALE = "MASTER_STALE"
    QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
    QUOTE_STALE = "QUOTE_STALE"
    QUOTE_INVALID = "QUOTE_INVALID"
    PRICE_TICK_MISMATCH = "PRICE_TICK_MISMATCH"


@dataclass(frozen=True)
class FuturesQuote:
    instrument: SelectedFuturesContract
    last_price: Decimal
    tick_size: Decimal
    source_timestamp: datetime | None
    received_at: datetime
    source: str

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, SelectedFuturesContract):
            raise TypeError("Futures quote requires a selected NIFTY futures contract.")
        if not isinstance(self.last_price, Decimal):
            raise TypeError("Futures quote last_price must be Decimal.")
        if not self.last_price.is_finite() or self.last_price <= 0:
            raise ValueError("Futures quote last_price must be finite and positive.")
        if (
            not isinstance(self.tick_size, Decimal)
            or not self.tick_size.is_finite()
            or self.tick_size <= 0
        ):
            raise ValueError("Futures quote tick_size must be positive and supplied by the master.")
        require_aware(self.received_at, "received_at")
        object.__setattr__(self, "received_at", self.received_at.astimezone(_IST))
        if self.source_timestamp is not None:
            require_aware(self.source_timestamp, "source_timestamp")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("Futures quote source is required.")


class FuturesMarketDataProvider(Protocol):
    def fetch_futures_quote(
        self,
        instrument: SelectedFuturesContract,
    ) -> FuturesQuote: ...


@dataclass(frozen=True)
class PaperExecutionPolicy:
    quote_max_age: timedelta
    instrument_master_max_age: timedelta | None
    quote_clock_skew: timedelta

    def __post_init__(self) -> None:
        if (
            not isinstance(self.quote_max_age, timedelta)
            or self.quote_max_age <= timedelta(0)
        ):
            raise ValueError("quote_max_age must be a positive timedelta.")
        if self.instrument_master_max_age is not None and (
            not isinstance(self.instrument_master_max_age, timedelta)
            or self.instrument_master_max_age <= timedelta(0)
        ):
            raise ValueError("instrument_master_max_age must be a positive timedelta.")
        if (
            not isinstance(self.quote_clock_skew, timedelta)
            or self.quote_clock_skew < timedelta(0)
        ):
            raise ValueError("quote_clock_skew must be a non-negative timedelta.")


@dataclass(frozen=True)
class PaperEntryResult:
    status: PaperEntryStatus
    trade_id: str | None
    reason: PaperEntryBlockReason | None = None


def require_fresh_futures_quote(
    quote: FuturesQuote,
    *,
    expected_instrument: SelectedFuturesContract,
    reference_at: datetime,
    max_age: timedelta,
    clock_skew: timedelta,
) -> FuturesQuote:
    if not isinstance(quote, FuturesQuote):
        raise FuturesQuoteMalformedError("Provider did not return a FuturesQuote.")
    if quote.instrument != expected_instrument:
        raise FuturesQuoteMalformedError("Futures quote instrument identity changed.")
    try:
        require_aware(reference_at, "reference_at")
    except ValueError as exc:
        raise FuturesQuoteMalformedError(str(exc)) from exc
    if not isinstance(max_age, timedelta) or max_age <= timedelta(0):
        raise ValueError("max_age must be a positive timedelta.")
    if not isinstance(clock_skew, timedelta) or clock_skew < timedelta(0):
        raise ValueError("clock_skew must be a non-negative timedelta.")
    if quote.source_timestamp is None:
        raise FuturesQuoteStaleError("Futures quote has no source timestamp.")
    received = quote.received_at.astimezone(timezone.utc)
    reference = reference_at.astimezone(timezone.utc)
    source = quote.source_timestamp.astimezone(timezone.utc)
    age = reference - source
    if (
        received > reference + clock_skew
        or source > reference + clock_skew
        or age < -clock_skew
        or age > max_age
    ):
        raise FuturesQuoteStaleError("Futures quote is future-dated or stale.")
    return quote


def execute_paper_entry(
    repository: Mission04Repository,
    session: TradingSession,
    signal: Signal,
    contract: SelectedContract,
    provider: FuturesMarketDataProvider,
    *,
    spot_instrument: SpotInstrument,
    spot_provider: SpotMarketDataProvider,
    session_window: TradingSessionWindow,
    decision_at: datetime,
    lease: WorkerLease,
    policy: PaperExecutionPolicy,
    clock: Callable[[], datetime] | None = None,
    signal_expires_at: datetime | None = None,
) -> PaperEntryResult:
    require_aware(decision_at, "decision_at")
    if signal_expires_at is not None:
        require_aware(signal_expires_at, "signal_expires_at")
    if not isinstance(session_window, TradingSessionWindow):
        raise TypeError("A verified TradingSessionWindow is required.")
    if not isinstance(policy, PaperExecutionPolicy):
        raise TypeError("An explicit PaperExecutionPolicy is required.")
    try:
        validate_spot_instrument(spot_instrument)
    except (TypeError, ValueError):
        return _blocked(
            repository,
            session_id=session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.QUOTE_INVALID,
        )

    stored_session = repository.get_session(session.session_id)
    if stored_session is None or stored_session.trading_date != session.trading_date:
        return _blocked(
            repository,
            session_id=session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SESSION_UNAVAILABLE,
        )
    if (
        stored_session.state not in (SessionState.ARMED, SessionState.SCANNING)
        or stored_session.trading_date != session_window.trading_date
    ):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SESSION_NOT_ELIGIBLE,
        )

    stored_signal = repository.get_signal(signal.signal_id)
    if stored_signal is None:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SIGNAL_NOT_PERSISTED,
        )
    if not _same_signal_content(stored_signal, signal):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SIGNAL_MISMATCH,
        )

    existing_trade = repository.get_trade_by_date(stored_session.trading_date)
    if existing_trade is not None:
        if (
            existing_trade.session_id == stored_session.session_id
            and existing_trade.signal_id == signal.signal_id
        ):
            return PaperEntryResult(
                PaperEntryStatus.ALREADY_RECORDED,
                existing_trade.trade_id,
            )
        _persist_day_lock(repository, stored_session, signal, decision_at)
        return PaperEntryResult(
            PaperEntryStatus.BLOCKED,
            existing_trade.trade_id,
            PaperEntryBlockReason.TRADE_DAY_LOCKED,
        )

    if (
        signal.session_id != stored_session.session_id
        or signal.strategy_version != stored_session.strategy_version
        or stored_session.auth_baseline_at is None
        or signal.opportunity_at <= stored_session.auth_baseline_at
        or signal.opportunity_at.astimezone(_IST).date() != stored_session.trading_date
    ):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SIGNAL_NOT_ELIGIBLE,
        )

    local_decision = decision_at.astimezone(_IST)
    local_cutoff = datetime.combine(stored_session.trading_date, time(14, 30), _IST)
    if signal_expires_at is not None and decision_at >= signal_expires_at:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SIGNAL_EXPIRED,
        )
    if (
        local_decision.date() != stored_session.trading_date
        or local_decision.time().replace(tzinfo=None) < time(9, 45)
        or local_decision < session_window.open_at.astimezone(_IST)
        or local_decision >= session_window.close_at.astimezone(_IST)
        or local_decision >= local_cutoff
        or decision_at.astimezone(timezone.utc)
        < signal.opportunity_at.astimezone(timezone.utc)
        or signal.opportunity_at.astimezone(_IST).time().replace(tzinfo=None)
        >= time(14, 30)
    ):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.OUTSIDE_ENTRY_WINDOW,
        )

    try:
        contract_snapshot = _validate_contract(
            contract,
            trading_date=stored_session.trading_date,
            reference_at=decision_at,
            max_age=policy.instrument_master_max_age,
        )
    except PaperExecutionValidationError as exc:
        reason = (
            PaperEntryBlockReason.CONTRACT_EXPIRED
            if str(exc) == PaperEntryBlockReason.CONTRACT_EXPIRED.value
            else (
                PaperEntryBlockReason.MASTER_STALE
                if str(exc) == PaperEntryBlockReason.MASTER_STALE.value
                else PaperEntryBlockReason.CONTRACT_INVALID
            )
        )
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=reason,
        )

    existing_contract = contract_snapshot
    try:
        spot_quote = spot_provider.fetch_latest_spot_quote(spot_instrument)
        if not isinstance(spot_quote, SpotQuote) or spot_quote.instrument != spot_instrument:
            raise MarketDataMalformedError("Spot quote identity does not match the validated index.")
        quote = provider.fetch_futures_quote(existing_contract)
        if clock is not None:
            completed_at = clock()
            require_aware(completed_at, "clock")
            if completed_at < decision_at:
                raise MarketDataMalformedError("Entry clock moved backwards.")
            decision_at = completed_at
        spot_quote = require_fresh_quote(
            spot_quote,
            reference_at=decision_at,
            max_age=policy.quote_max_age,
            clock_skew=policy.quote_clock_skew,
        )
        quote = require_fresh_futures_quote(
            quote,
            expected_instrument=existing_contract,
            reference_at=decision_at,
            max_age=policy.quote_max_age,
            clock_skew=policy.quote_clock_skew,
        )
        _validate_contract(
            contract,
            trading_date=stored_session.trading_date,
            reference_at=decision_at,
            max_age=policy.instrument_master_max_age,
        )
    except MarketDataUnavailableError:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.QUOTE_UNAVAILABLE,
        )
    except (MarketDataStaleError, FuturesQuoteStaleError):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.QUOTE_STALE,
        )
    except FuturesQuoteUnavailableError:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.QUOTE_UNAVAILABLE,
        )
    except (FuturesQuoteMalformedError, MarketDataMalformedError, ValueError):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.QUOTE_INVALID,
        )

    local_decision = decision_at.astimezone(_IST)
    if signal_expires_at is not None and decision_at >= signal_expires_at:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.SIGNAL_EXPIRED,
        )
    if (
        local_decision.date() != stored_session.trading_date
        or local_decision >= session_window.close_at.astimezone(_IST)
        or local_decision >= local_cutoff
    ):
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.OUTSIDE_ENTRY_WINDOW,
        )
    if quote.last_price % quote.tick_size != 0:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.PRICE_TICK_MISMATCH,
        )
    target_price = (
        Decimal(str(spot_quote.last_price)) + _TARGET_POINTS
        if signal.direction is Direction.LONG
        else Decimal(str(spot_quote.last_price)) - _TARGET_POINTS
    )
    if target_price <= 0:
        return _blocked(
            repository,
            session_id=stored_session.session_id,
            signal_id=signal.signal_id,
            decision_at=decision_at,
            reason=PaperEntryBlockReason.PRICE_TICK_MISMATCH,
        )

    trade_id = _stable_id("trade", stored_session.session_id, signal.signal_id)
    quantity = contract_snapshot.lot_size * (
        2 if signal.strategy_version == "mission04-intrabar-v1" else 1
    )
    trade = PaperTrade(
        trade_id=trade_id,
        session_id=stored_session.session_id,
        trading_date=stored_session.trading_date,
        signal_id=signal.signal_id,
        direction=signal.direction,
        state=TradeState.OPEN,
        contract=contract_snapshot,
        quantity=quantity,
        entry_price=float(quote.last_price),
        entry_at=decision_at,
        target_price=float(target_price),
        target_basis="SPOT",
        spot_entry_price=float(spot_quote.last_price),
        exit_price=None,
        exit_at=None,
        exit_reason=None,
        version=0,
        created_at=decision_at,
        updated_at=decision_at,
    )
    entry_key = f"mission04:paper-entry:{trade_id}"
    entry_event = TradeEvent(
        event_id=_stable_id("trade-event", entry_key),
        trade_id=trade_id,
        sequence=1,
        idempotency_key=entry_key,
        event_type=TradeEventType.PAPER_ENTRY,
        occurred_at=decision_at,
        payload={
            "direction": signal.direction.value,
            "fill_label": "PAPER_CMP",
            "entry_price": str(quote.last_price),
            "target_price": str(target_price),
            "target_basis": "SPOT",
            "spot_entry_price": str(spot_quote.last_price),
            "spot_quote_source_timestamp": (
                spot_quote.source_timestamp.isoformat()
                if spot_quote.source_timestamp is not None
                else None
            ),
            "futures_tick_size": str(quote.tick_size),
            "quantity": quantity,
            "decision_at": utc_iso(decision_at),
            "quote_source_timestamp": utc_iso(quote.source_timestamp),
            "quote_received_at": utc_iso(quote.received_at),
            "quote_source": quote.source,
            "contract_snapshot": _registry_contract_snapshot(contract),
        },
    )
    entry_snapshot = MarketSnapshot(
        snapshot_id=_stable_id("entry-snapshot", trade_id),
        session_id=stored_session.session_id,
        trade_id=trade_id,
        role=MarketRole.FUTURES,
        instrument_token=contract_snapshot.instrument_token,
        sampled_at=decision_at,
        source_at=quote.source_timestamp,
        last_price=float(quote.last_price),
        freshness="FRESH",
        source=quote.source,
        idempotency_key=f"mission04:entry-cmp:{trade_id}",
    )
    try:
        inserted = repository.record_paper_entry(
            trade,
            entry_event=entry_event,
            entry_snapshot=entry_snapshot,
            lease=lease,
        )
    except DuplicateTradeError:
        current = repository.get_trade_by_date(stored_session.trading_date)
        if current is not None and current.signal_id == signal.signal_id:
            return PaperEntryResult(PaperEntryStatus.ALREADY_RECORDED, current.trade_id)
        _persist_day_lock(repository, stored_session, signal, decision_at)
        return PaperEntryResult(
            PaperEntryStatus.BLOCKED,
            current.trade_id if current is not None else None,
            PaperEntryBlockReason.TRADE_DAY_LOCKED,
        )
    return PaperEntryResult(
        PaperEntryStatus.ENTRY_RECORDED if inserted else PaperEntryStatus.ALREADY_RECORDED,
        trade_id,
    )


def _validate_contract(
    contract: SelectedContract,
    *,
    trading_date: date,
    reference_at: datetime,
    max_age: timedelta | None,
) -> SelectedFuturesContract:
    if not isinstance(contract, SelectedContract):
        raise PaperExecutionValidationError("contract is not a registry-selected contract")
    try:
        require_aware(contract.master_fetched_at, "master_fetched_at")
    except ValueError as exc:
        raise PaperExecutionValidationError("contract master timestamp is invalid") from exc
    if (
        contract.exchange != "NFO"
        or contract.segment != "NFO-FUT"
        or contract.instrument_type != "FUT"
        or contract.underlying_identity != "NIFTY"
        or contract.contract_cycle != "MONTHLY"
        or not isinstance(contract.tradingsymbol, str)
        or not contract.tradingsymbol.strip()
        or isinstance(contract.instrument_token, bool)
        or not isinstance(contract.instrument_token, int)
        or contract.instrument_token <= 0
        or isinstance(contract.lot_size, bool)
        or not isinstance(contract.lot_size, int)
        or contract.lot_size <= 0
        or not isinstance(contract.master_fingerprint, str)
        or not contract.master_fingerprint.strip()
        or not isinstance(contract.selection_reason, str)
        or not contract.selection_reason.strip()
        or contract.selection_date != trading_date
        or not isinstance(contract.expiry, date)
        or isinstance(contract.expiry, datetime)
    ):
        raise PaperExecutionValidationError("contract metadata failed validation")
    if contract.expiry < trading_date:
        raise PaperExecutionValidationError(PaperEntryBlockReason.CONTRACT_EXPIRED.value)
    fetched_at = contract.master_fetched_at.astimezone(timezone.utc)
    reference = reference_at.astimezone(timezone.utc)
    if fetched_at > reference or (
        max_age is not None and reference - fetched_at > max_age
    ):
        raise PaperExecutionValidationError(PaperEntryBlockReason.MASTER_STALE.value)
    return SelectedFuturesContract(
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
    )


def _registry_contract_snapshot(contract: SelectedContract) -> dict[str, object]:
    return {
        "exchange": contract.exchange,
        "segment": contract.segment,
        "instrument_type": contract.instrument_type,
        "tradingsymbol": contract.tradingsymbol,
        "instrument_token": contract.instrument_token,
        "underlying_identity": contract.underlying_identity,
        "expiry": contract.expiry.isoformat(),
        "lot_size": contract.lot_size,
        "contract_cycle": contract.contract_cycle,
        "master_refresh_timestamp": utc_iso(contract.master_fetched_at),
        "master_fingerprint": contract.master_fingerprint,
        "selection_date": contract.selection_date.isoformat(),
        "selection_reason": contract.selection_reason,
    }


def _same_signal_content(left: Signal, right: Signal) -> bool:
    return (
        left.signal_id == right.signal_id
        and left.evaluation_id == right.evaluation_id
        and left.session_id == right.session_id
        and left.direction is right.direction
        and left.candle_a_open_at == right.candle_a_open_at
        and left.candle_b_open_at == right.candle_b_open_at
        and left.opportunity_at == right.opportunity_at
        and left.strategy_version == right.strategy_version
        and dict(left.values) == dict(right.values)
    )


def _blocked(
    repository: Mission04Repository,
    *,
    session_id: str,
    signal_id: str,
    decision_at: datetime,
    reason: PaperEntryBlockReason,
) -> PaperEntryResult:
    event_key = (
        f"mission04:execution-blocked:{session_id}:{signal_id}:"
        f"{reason.value}:{utc_iso(decision_at)}"
    )
    persist_execution_event(
        repository,
        session_id=session_id,
        event_type="EXECUTION_BLOCKED",
        idempotency_key=event_key,
        occurred_at=decision_at,
        severity=EventSeverity.WARNING,
        payload={
            "reason": reason.value,
            "signal_id": signal_id,
            "decision_at": utc_iso(decision_at),
            "paper_only": True,
        },
    )
    return PaperEntryResult(PaperEntryStatus.BLOCKED, None, reason)


def _persist_day_lock(
    repository: Mission04Repository,
    session: TradingSession,
    signal: Signal,
    decision_at: datetime,
) -> None:
    persist_execution_event(
        repository,
        session_id=session.session_id,
        event_type="TRADE_DAY_LOCKED",
        idempotency_key=(
            f"mission04:trade-day-locked:{session.trading_date.isoformat()}:"
            f"{signal.signal_id}:{utc_iso(decision_at)}"
        ),
        occurred_at=decision_at,
        severity=EventSeverity.WARNING,
        payload={
            "trading_date": session.trading_date.isoformat(),
            "signal_id": signal.signal_id,
            "reason": PaperEntryBlockReason.TRADE_DAY_LOCKED.value,
            "paper_only": True,
        },
    )


def _stable_id(kind: str, *parts: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"mission04:{kind}:{':'.join(parts)}"))
