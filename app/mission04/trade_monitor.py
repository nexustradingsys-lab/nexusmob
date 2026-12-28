from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Callable, Sequence
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import (
    CandleSelectionResult,
    NormalizedSpotCandle,
    TradingSessionWindow,
    expected_candle_openings,
)
from app.mission04.instrument_registry import SelectedContract, SpotInstrument
from app.mission04.market_data import (
    MarketDataError,
    SpotMarketDataProvider,
    SpotQuote,
    require_fresh_quote,
    validate_spot_instrument,
)
from app.mission04.models import (
    Direction,
    EventSeverity,
    ExitConditionObservation,
    ExitReason,
    IntrabarSignal,
    MarketRole,
    MarketSnapshot,
    PaperExitCommand,
    PaperTrade,
    SessionState,
    SystemEvent,
    TradeEventType,
    TradeEvent,
    TradeState,
    WorkerLease,
    require_aware,
    utc_iso,
)
from app.mission04.paper_execution import (
    FuturesMarketDataProvider,
    FuturesQuote,
    FuturesQuoteError,
    PaperExecutionPolicy,
    PaperExecutionValidationError,
    _stable_id,
    _validate_contract,
    require_fresh_futures_quote,
)
from app.mission04.repository import (
    Mission04Repository,
    ReversalEntry,
    RepositoryError,
)
from app.mission04.trade_events import persist_execution_event


_IST = ZoneInfo("Asia/Kolkata")
_BAR = timedelta(minutes=15)
_EXIT_PRIORITY = {
    ExitReason.SQUARE_OFF: 0,
    ExitReason.STOP_LOSS: 1,
    ExitReason.TARGET: 2,
}


class StopLossStatus(str, Enum):
    NO_STOP = "NO_STOP"
    CONFIRMED = "CONFIRMED"
    INVALID_DATA = "INVALID_DATA"


@dataclass(frozen=True)
class StopLossEvaluation:
    status: StopLossStatus
    confirmed_at: datetime | None
    candles: tuple[NormalizedSpotCandle, ...]
    sequence_updates: tuple[tuple[NormalizedSpotCandle, int], ...]
    reason: str | None = None


class MonitorStatus(str, Enum):
    NO_EXIT = "NO_EXIT"
    EXITED = "EXITED"
    ALREADY_TERMINAL = "ALREADY_TERMINAL"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    REVERSED = "REVERSED"


@dataclass(frozen=True)
class MonitorResult:
    status: MonitorStatus
    trade_id: str
    selected_reason: ExitReason | None = None
    recovery_reason: str | None = None


def evaluate_regular_spot_stop_loss(
    trade: PaperTrade,
    candles: Sequence[NormalizedSpotCandle],
    *,
    spot_instrument: SpotInstrument,
    reference_at: datetime,
) -> StopLossEvaluation:
    if not isinstance(trade, PaperTrade):
        raise TypeError("trade must be a PaperTrade.")
    if not isinstance(spot_instrument, SpotInstrument):
        raise TypeError("spot_instrument must be a registry-resolved SpotInstrument.")
    validate_spot_instrument(spot_instrument)
    require_aware(reference_at, "reference_at")
    if not isinstance(candles, Sequence):
        raise TypeError("candles must be a sequence of Phase 5 normalized spot candles.")

    reference = reference_at.astimezone(timezone.utc)
    previous_open: datetime | None = None
    streak: list[NormalizedSpotCandle] = []
    updates: list[tuple[NormalizedSpotCandle, int]] = []
    usable: list[NormalizedSpotCandle] = []
    seen_opens: dict[datetime, str] = {}
    for candle in candles:
        if not isinstance(candle, NormalizedSpotCandle):
            return StopLossEvaluation(
                StopLossStatus.INVALID_DATA, None, (), tuple(updates), "INVALID_CANDLE_TYPE"
            )
        if (
            candle.instrument_token != spot_instrument.instrument_token
            or candle.tradingsymbol != "NIFTY 50"
            or candle.exchange != "NSE"
            or candle.segment != "INDICES"
            or candle.instrument_type != "EQ"
            or candle.underlying_identity != "NIFTY 50"
            or candle.interval != "15minute"
        ):
            return StopLossEvaluation(
                StopLossStatus.INVALID_DATA, None, (), tuple(updates), "SPOT_IDENTITY_MISMATCH"
            )
        if candle.candle_open_at.astimezone(timezone.utc) >= reference:
            continue
        if candle.candle_close_at.astimezone(timezone.utc) > reference:
            continue
        if candle.candle_open_at.astimezone(_IST).date() != trade.trading_date:
            continue
        candle_open = candle.candle_open_at.astimezone(timezone.utc)
        entry_open = trade.entry_at.astimezone(timezone.utc)
        if candle_open < entry_open:
            continue
        prior_fingerprint = seen_opens.get(candle_open)
        if prior_fingerprint is not None:
            reason = (
                "CONFLICTING_CANDLE"
                if prior_fingerprint != candle.payload_fingerprint
                else "DUPLICATE_CANDLE"
            )
            return StopLossEvaluation(
                StopLossStatus.INVALID_DATA,
                None,
                tuple(usable),
                tuple(updates),
                reason,
            )
        seen_opens[candle_open] = candle.payload_fingerprint
        current_open = candle_open
        if previous_open is not None and current_open <= previous_open:
            reason = "DUPLICATE_CANDLE" if current_open == previous_open else "OUT_OF_ORDER_CANDLES"
            return StopLossEvaluation(
                StopLossStatus.INVALID_DATA, None, tuple(usable), tuple(updates), reason
            )
        if previous_open is not None and current_open - previous_open != _BAR:
            streak.clear()
        previous_open = current_open
        usable.append(candle)
        is_opposite = (
            candle.close < candle.open
            if trade.direction is Direction.LONG
            else candle.close > candle.open
        )
        if is_opposite:
            streak.append(candle)
            if len(streak) > 2:
                streak = streak[-2:]
        else:
            streak.clear()
        updates.append((candle, len(streak)))
        if len(streak) == 2:
            return StopLossEvaluation(
                StopLossStatus.CONFIRMED,
                candle.candle_close_at,
                tuple(streak),
                tuple(updates),
            )
    return StopLossEvaluation(
        StopLossStatus.NO_STOP,
        None,
        tuple(usable),
        tuple(updates),
    )


def monitor_open_trade(
    repository: Mission04Repository,
    trade_id: str,
    current_contract: SelectedContract,
    provider: FuturesMarketDataProvider,
    *,
    spot_instrument: SpotInstrument,
    spot_provider: SpotMarketDataProvider,
    spot_candles: CandleSelectionResult,
    session_window: TradingSessionWindow,
    decision_at: datetime,
    lease: WorkerLease,
    policy: PaperExecutionPolicy,
    clock: Callable[[], datetime] | None = None,
    intrabar_stop: tuple[IntrabarSignal, SpotQuote] | None = None,
    target_trigger: SpotQuote | None = None,
    trailing_peak: tuple[float, datetime] | None = None,
    square_off_spot: SpotQuote | None = None,
    capture_square_off_spot: bool = False,
) -> MonitorResult:
    require_aware(decision_at, "decision_at")
    if not isinstance(policy, PaperExecutionPolicy):
        raise TypeError("An explicit PaperExecutionPolicy is required.")
    trade = repository.get_trade(trade_id)
    if trade is None:
        raise KeyError(f"Unknown paper trade: {trade_id}")
    if trade.state not in (TradeState.OPEN, TradeState.RECOVERY_REQUIRED):
        return MonitorResult(MonitorStatus.ALREADY_TERMINAL, trade_id)
    if trade.target_basis != "SPOT" or trade.spot_entry_price is None:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="LEGACY_TARGET_BASIS_UNVERIFIED",
        )
    session = repository.get_session(trade.session_id)
    if session is None:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="SESSION_UNAVAILABLE",
        )
    if session_window.trading_date != trade.trading_date or (
        session.trading_date != trade.trading_date
    ):
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="TRADING_DATE_MISMATCH",
        )
    local_decision = decision_at.astimezone(_IST)
    if local_decision.date() != trade.trading_date:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="DECISION_OUTSIDE_TRADE_DATE",
        )
    if trade.state is TradeState.OPEN and session.state is not SessionState.POSITION_OPEN:
        raise RepositoryError("Open trade and trading-session states are inconsistent.")
    if (
        trade.state is TradeState.RECOVERY_REQUIRED
        and session.state is not SessionState.RECOVERY_REQUIRED
    ):
        raise RepositoryError("Recovery trade and trading-session states are inconsistent.")

    try:
        current_snapshot = _validate_contract(
            current_contract,
            trading_date=trade.trading_date,
            reference_at=decision_at,
            max_age=policy.instrument_master_max_age,
        )
    except PaperExecutionValidationError as exc:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason=(
                "FUTURES_CONTRACT_EXPIRED"
                if str(exc) == "CONTRACT_EXPIRED"
                else "FUTURES_MASTER_UNVERIFIED"
            ),
        )
    if not _same_contract(trade, current_contract):
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="FUTURES_CONTRACT_CHANGED",
        )
    try:
        quote = provider.fetch_futures_quote(trade.contract)
        if clock is not None:
            completed_at = clock()
            require_aware(completed_at, "clock")
            if completed_at < decision_at:
                raise ValueError("Monitor clock moved backwards.")
            decision_at = completed_at
            local_decision = decision_at.astimezone(_IST)
            if local_decision.date() != trade.trading_date:
                raise ValueError("Monitor clock moved outside the trading date.")
        quote = require_fresh_futures_quote(
            quote,
            expected_instrument=trade.contract,
            reference_at=decision_at,
            max_age=policy.quote_max_age,
            clock_skew=policy.quote_clock_skew,
        )
        if quote.last_price % quote.tick_size != 0:
            raise FuturesQuoteError("Quote does not align with the selected contract tick.")
    except FuturesQuoteError:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="FUTURES_QUOTE_UNVERIFIED",
        )
    except ValueError:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="FUTURES_QUOTE_MALFORMED",
        )
    if current_snapshot.instrument_token != trade.contract.instrument_token:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="FUTURES_CONTRACT_CHANGED",
        )
    previous_quote = repository.latest_trade_snapshot(
        trade.trade_id,
        role=MarketRole.FUTURES,
    )
    monitoring_gap = (
        previous_quote is None
        or previous_quote.source_at is None
        or quote.source_timestamp.astimezone(timezone.utc)
        - previous_quote.source_at.astimezone(timezone.utc)
        > policy.quote_max_age + policy.quote_clock_skew
    )
    if monitoring_gap and not repository.trade_has_unverified_monitoring_gap(trade.trade_id):
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="FUTURES_MONITORING_GAP_UNVERIFIED",
            idempotency_key=f"mission04:unverified-futures-gap:{trade.trade_id}",
            occurred_at=decision_at,
            severity=EventSeverity.WARNING,
            payload={
                "trade_id": trade.trade_id,
                "monitoring_gap_unverified": True,
                "historical_target_status": "UNVERIFIED",
                "previous_futures_quote_source_at": (
                    utc_iso(previous_quote.source_at)
                    if previous_quote is not None and previous_quote.source_at is not None
                    else None
                ),
                "futures_quote_source_at": utc_iso(quote.source_timestamp),
                "paper_only": True,
            },
        )
    if local_decision.timetz().replace(tzinfo=None) >= time(15, 0):
        if trade.state is TradeState.RECOVERY_REQUIRED:
            verification = SystemEvent(
                event_id=_stable_id(
                    "recovery-squareoff-verified", trade.trade_id, utc_iso(decision_at)
                ),
                session_id=trade.session_id,
                idempotency_key=(
                    f"mission04:recovery-squareoff-verified:{trade.trade_id}:"
                    f"{utc_iso(decision_at)}"
                ),
                event_type="RECOVERY_VERIFIED",
                severity=EventSeverity.WARNING,
                occurred_at=decision_at,
                payload={
                    "trade_id": trade.trade_id,
                    "futures_token": trade.contract.instrument_token,
                    "futures_quote_source_at": utc_iso(quote.source_timestamp),
                    "square_off_only": True,
                    "paper_only": True,
                },
            )
            repository.restore_trade_after_recovery(
                trade.trade_id,
                verification_event=verification,
                lease=lease,
            )
            trade = repository.get_trade(trade_id)
            if trade is None or trade.state is not TradeState.OPEN:
                raise RepositoryError("Recovery verification did not restore the position.")
        spot_for_exit = None
        spot_status = "UNAVAILABLE" if capture_square_off_spot else None
        if capture_square_off_spot and square_off_spot is not None:
            try:
                if square_off_spot.instrument != spot_instrument:
                    raise ValueError("Square-off spot quote identity does not match.")
                spot_for_exit = require_fresh_quote(
                    square_off_spot, reference_at=decision_at,
                    max_age=policy.quote_max_age, clock_skew=policy.quote_clock_skew,
                )
                spot_status = "AVAILABLE"
            except (MarketDataError, ValueError):
                spot_status = "STALE_OR_INVALID"
        return _square_off_at_fresh_cmp(
            repository,
            trade,
            quote,
            decision_at=decision_at,
            lease=lease,
            spot_quote=spot_for_exit,
            spot_status=spot_status,
        )
    if monitoring_gap and trade.state is TradeState.OPEN:
        _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="FUTURES_MONITORING_GAP",
        )
        trade = repository.get_trade(trade_id)
        if trade is None or trade.state is not TradeState.RECOVERY_REQUIRED:
            raise RepositoryError("Monitoring gap did not place the position in recovery.")
    try:
        validate_spot_instrument(spot_instrument)
        if not isinstance(spot_candles, CandleSelectionResult):
            raise ValueError("Phase 5 CandleSelectionResult is required.")
    except (ValueError, TypeError):
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="SPOT_DATA_UNVERIFIED",
        )

    completed = _relevant_completed_candles(
        trade,
        spot_candles.accepted,
        reference_at=decision_at,
        spot_instrument=spot_instrument,
    )
    coverage_complete, coverage_reason, expected_count = _spot_coverage(
        trade,
        completed,
        spot_candles,
        session_window=session_window,
        decision_at=decision_at,
    )
    if not coverage_complete:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason=coverage_reason,
        )

    intrabar_strategy = session.strategy_version == "mission04-intrabar-v1"
    stop = (
        StopLossEvaluation(StopLossStatus.NO_STOP, None, (), ())
        if intrabar_strategy
        else evaluate_regular_spot_stop_loss(
            trade,
            completed,
            spot_instrument=spot_instrument,
            reference_at=decision_at,
        )
    )
    if stop.status is StopLossStatus.INVALID_DATA:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason=stop.reason or "SPOT_DATA_INVALID",
        )
    _record_stop_sequence(repository, trade, stop)

    try:
        spot_quote = (
            target_trigger if target_trigger is not None
            else spot_provider.fetch_latest_spot_quote(spot_instrument)
        )
        if not isinstance(spot_quote, SpotQuote) or spot_quote.instrument != spot_instrument:
            raise ValueError("Spot quote identity does not match the validated index.")
        if target_trigger is not None and target_trigger.received_at <= trade.entry_at:
            raise ValueError("Target tick must occur after the paper entry.")
        if clock is not None:
            completed_at = clock()
            require_aware(completed_at, "clock")
            if completed_at < decision_at:
                raise ValueError("Monitor clock moved backwards.")
            decision_at = completed_at
            local_decision = decision_at.astimezone(_IST)
            if local_decision.date() != trade.trading_date:
                raise ValueError("Monitor clock moved outside the trading date.")
        spot_quote = require_fresh_quote(
            spot_quote,
            reference_at=decision_at,
            max_age=policy.quote_max_age,
            clock_skew=policy.quote_clock_skew,
        )
        quote = require_fresh_futures_quote(
            quote,
            expected_instrument=trade.contract,
            reference_at=decision_at,
            max_age=policy.quote_max_age,
            clock_skew=policy.quote_clock_skew,
        )
    except (MarketDataError, FuturesQuoteError, ValueError):
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="SPOT_QUOTE_UNVERIFIED",
        )

    if local_decision.timetz().replace(tzinfo=None) < time(15, 0):
        coverage_complete, coverage_reason, expected_count = _spot_coverage(
            trade,
            completed,
            spot_candles,
            session_window=session_window,
            decision_at=decision_at,
        )
        if not coverage_complete:
            return _require_recovery(
                repository,
                trade,
                decision_at=decision_at,
                lease=lease,
                reason=coverage_reason,
            )

    if trade.state is TradeState.RECOVERY_REQUIRED:
        recovery_events = [
            event for event in repository.trade_events(trade.trade_id)
            if event.event_type is TradeEventType.RECOVERY_REQUIRED
        ]
        if not recovery_events:
            raise RepositoryError("Recovery trade has no recovery event.")
        monitoring_gap = monitoring_gap or (
            recovery_events[-1].payload.get("reason") == "FUTURES_MONITORING_GAP"
        ) or repository.trade_has_unverified_monitoring_gap(trade.trade_id)
        verification = SystemEvent(
            event_id=_stable_id(
                "recovery-verified", trade.trade_id, utc_iso(decision_at)
            ),
            session_id=trade.session_id,
            idempotency_key=(
                f"mission04:recovery-verified:{trade.trade_id}:{utc_iso(decision_at)}"
            ),
            event_type="RECOVERY_VERIFIED",
            severity=EventSeverity.WARNING if monitoring_gap else EventSeverity.INFO,
            occurred_at=decision_at,
            payload={
                "trade_id": trade.trade_id,
                "futures_token": trade.contract.instrument_token,
                "futures_quote_source_at": utc_iso(quote.source_timestamp),
                "spot_candles_verified": expected_count,
                "monitoring_gap_unverified": monitoring_gap,
                "historical_target_status": "UNVERIFIED" if monitoring_gap else "NOT_CHECKED",
                "previous_futures_quote_source_at": (
                    utc_iso(previous_quote.source_at)
                    if previous_quote is not None and previous_quote.source_at is not None
                    else None
                ),
                "paper_only": True,
            },
        )
        repository.restore_trade_after_recovery(
            trade.trade_id,
            verification_event=verification,
            lease=lease,
        )
        trade = repository.get_trade(trade_id)
        if trade is None or trade.state is not TradeState.OPEN:
            raise RepositoryError("Recovery verification did not restore the open trade.")

    _record_market_observations(
        repository,
        trade,
        quote,
        spot_quote,
        completed,
    )

    two_lots = trade.quantity == 2 * trade.contract.lot_size
    lot_exits = repository.lot_exits(trade.trade_id) if two_lots else ()
    if lot_exits and (len(lot_exits) != 1 or lot_exits[0].lot_number != 1):
        raise RepositoryError("Open two-lot trade has invalid lot exit records.")
    first_lot_exited = bool(lot_exits)
    spot_progress = Decimal(str(spot_quote.last_price)) - Decimal(str(trade.spot_entry_price))
    if trade.direction is Direction.SHORT:
        spot_progress = -spot_progress
    trailing_hit = False
    if two_lots and target_trigger is not None and first_lot_exited:
        if trailing_peak is None or trailing_peak[1] > spot_quote.received_at:
            return _require_recovery(
                repository, trade, decision_at=decision_at, lease=lease,
                reason="TRAILING_PEAK_UNVERIFIED",
            )
        peak_progress = Decimal(str(trailing_peak[0])) - Decimal(str(trade.spot_entry_price))
        if trade.direction is Direction.SHORT:
            peak_progress = -peak_progress
        if peak_progress < 50 or spot_progress > peak_progress:
            return _require_recovery(
                repository, trade, decision_at=decision_at, lease=lease,
                reason="TRAILING_PEAK_UNVERIFIED",
            )
        trailing_hit = spot_progress <= peak_progress - 30
    conditions: list[tuple[ExitReason, datetime, dict[str, object]]] = []
    target = Decimal(str(trade.target_price))
    target_hit = (not two_lots or target_trigger is not None) and (
        Decimal(str(spot_quote.last_price)) >= target
        if trade.direction is Direction.LONG
        else Decimal(str(spot_quote.last_price)) <= target
    )
    if target_hit or trailing_hit:
        target_details = {
            "target_price": str(target),
            "spot_cmp": str(spot_quote.last_price),
            "spot_quote_source_at": (
                spot_quote.source_timestamp.isoformat()
                if spot_quote.source_timestamp is not None
                else None
            ),
            "spot_entry_price": str(Decimal(str(trade.spot_entry_price))),
            "trailing_floor": trailing_hit and not target_hit,
            "trailing_peak": trailing_peak[0] if trailing_peak is not None else None,
        }
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="TARGET_REACHED",
            idempotency_key=(
                f"mission04:target-reached:{trade.trade_id}:"
                f"{spot_quote.source_timestamp.isoformat()}:{spot_quote.last_price}"
            ),
            occurred_at=decision_at,
            payload=target_details,
        )
        conditions.append((ExitReason.TARGET, decision_at, target_details))

    if stop.status is StopLossStatus.CONFIRMED:
        stop_details = {
            "confirmed_at": utc_iso(stop.confirmed_at),
            "candles": [_candle_payload(candle) for candle in stop.candles],
        }
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="STOP_LOSS_CONFIRMED",
            idempotency_key=(
                f"mission04:stop-loss:{trade.trade_id}:"
                f"{utc_iso(stop.confirmed_at)}"
            ),
            occurred_at=decision_at,
            severity=EventSeverity.WARNING,
            payload=stop_details,
        )
        conditions.append((ExitReason.STOP_LOSS, stop.confirmed_at, stop_details))

    if intrabar_stop is not None:
        signal, trigger_quote = intrabar_stop
        try:
            require_fresh_quote(
                trigger_quote, reference_at=decision_at,
                max_age=policy.quote_max_age, clock_skew=policy.quote_clock_skew,
            )
            if (
                not intrabar_strategy
                or not isinstance(signal, IntrabarSignal)
                or signal.session_id != trade.session_id
                or signal.strategy_version != session.strategy_version
                or signal.direction is trade.direction
                or trigger_quote.instrument != spot_instrument
                or trigger_quote.source_timestamp is None
                or trigger_quote.received_at != signal.opportunity_at
                or trigger_quote.received_at <= trade.entry_at
                or signal.values.get("spot_price") != trigger_quote.last_price
                or repository.get_signal(signal.signal_id) != signal
            ):
                raise ValueError("Invalid intrabar stop observation.")
        except (MarketDataError, ValueError):
            return _require_recovery(
                repository, trade, decision_at=decision_at, lease=lease,
                reason="INTRABAR_STOP_UNVERIFIED",
            )
        stop_details = {
            "signal_id": signal.signal_id,
            "signal_at": utc_iso(signal.opportunity_at),
            "spot_price": trigger_quote.last_price,
            "breakout_level": signal.values["breakout_level"],
            "candle_a": signal.values["candle_a"],
        }
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="STOP_LOSS_CONFIRMED",
            idempotency_key=f"mission04:intrabar-stop:{trade.trade_id}:{signal.signal_id}",
            occurred_at=decision_at,
            severity=EventSeverity.WARNING,
            payload=stop_details,
        )
        conditions.append((ExitReason.STOP_LOSS, signal.opportunity_at, stop_details))

    if local_decision.time().replace(tzinfo=None) >= time(15, 0):
        square_off_local = datetime.combine(trade.trading_date, time(15, 0), _IST)
        square_off_details = {
            "cutoff_at": utc_iso(square_off_local),
            "decision_at": utc_iso(decision_at),
        }
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="SQUARE_OFF_TRIGGERED",
            idempotency_key=f"mission04:square-off:{trade.trade_id}",
            occurred_at=decision_at,
            severity=EventSeverity.WARNING,
            payload=square_off_details,
        )
        conditions.append((ExitReason.SQUARE_OFF, decision_at, square_off_details))

    if (
        not conditions and two_lots and target_trigger is not None
        and not first_lot_exited and spot_progress >= 50
    ):
        repository.record_first_lot_target(
            trade, exit_price=float(quote.last_price), spot_price=spot_quote.last_price,
            exit_at=decision_at, observed_at=spot_quote.received_at, lease=lease,
        )
        return MonitorResult(MonitorStatus.NO_EXIT, trade_id)
    if not conditions:
        return MonitorResult(MonitorStatus.NO_EXIT, trade_id)
    selected_reason = min(conditions, key=lambda item: _EXIT_PRIORITY[item[0]])[0]
    exit_spot = (
        intrabar_stop[1]
        if selected_reason is ExitReason.STOP_LOSS and intrabar_stop is not None
        else spot_quote
    )
    exit_price = quote.last_price
    exit_decimal = exit_price
    gross = _gross_with_lot_exits(trade, exit_decimal, lot_exits)
    duration_seconds = (
        decision_at.astimezone(timezone.utc) - trade.entry_at.astimezone(timezone.utc)
    ).total_seconds()
    if duration_seconds < 0:
        return _require_recovery(
            repository,
            trade,
            decision_at=decision_at,
            lease=lease,
            reason="EXIT_PRECEDES_ENTRY",
        )
    exit_key = f"mission04:paper-exit:{trade.trade_id}"
    command = PaperExitCommand(
        trade_id=trade.trade_id,
        event_id=_stable_id("paper-exit", trade.trade_id),
        idempotency_key=exit_key,
        reason=selected_reason,
        exit_price=float(exit_price),
        exit_at=decision_at,
        observed_conditions=tuple(
            ExitConditionObservation(
                idempotency_key=(
                    f"mission04:exit-condition:{trade.trade_id}:{reason.value}:"
                    f"{utc_iso(occurred_at)}"
                ),
                reason=reason,
                occurred_at=occurred_at,
                details=details,
            )
            for reason, occurred_at, details in conditions
        ),
        payload={
            "fill_label": "PAPER_CMP",
            "monitoring_gap_unverified": repository.trade_has_unverified_monitoring_gap(
                trade.trade_id
            ),
            "decision_at": utc_iso(decision_at),
            "quote_source_timestamp": utc_iso(quote.source_timestamp),
            "quote_received_at": utc_iso(quote.received_at),
            "quote_source": quote.source,
            "gross_pnl": str(gross),
            "quantity": trade.quantity,
            "duration_seconds": duration_seconds,
            "transaction_costs": None,
            "slippage": None,
            "spot_cmp": exit_spot.last_price,
            "trailing_floor": selected_reason is ExitReason.TARGET and trailing_hit and not target_hit,
        },
    )
    reversal = None
    if (
        selected_reason is ExitReason.STOP_LOSS
        and intrabar_stop is not None
        and intrabar_stop[0].opportunity_at.astimezone(_IST).time() <= time(12, 45)
        and repository.trade_count_for_date(trade.trading_date) == 1
    ):
        signal, trigger_quote = intrabar_stop
        target = Decimal(str(trigger_quote.last_price)) + (
            Decimal("100") if signal.direction is Direction.LONG else Decimal("-100")
        )
        if target <= 0:
            return _require_recovery(
                repository, trade, decision_at=decision_at, lease=lease,
                reason="REVERSAL_TARGET_INVALID",
            )
        new_id = _stable_id("trade", trade.session_id, signal.signal_id)
        new_trade = replace(
            trade,
            trade_id=new_id,
            signal_id=signal.signal_id,
            direction=signal.direction,
            state=TradeState.OPEN,
            entry_price=float(exit_price),
            entry_at=decision_at,
            target_price=float(target),
            target_basis="SPOT",
            spot_entry_price=trigger_quote.last_price,
            exit_price=None,
            exit_at=None,
            exit_reason=None,
            version=0,
            created_at=decision_at,
            updated_at=decision_at,
        )
        entry_key = f"mission04:paper-entry:{new_id}"
        event = TradeEvent(
            event_id=_stable_id("trade-event", entry_key),
            trade_id=new_id, sequence=1, idempotency_key=entry_key,
            event_type=TradeEventType.PAPER_ENTRY, occurred_at=decision_at,
            payload={
                "direction": signal.direction.value,
                "fill_label": "PAPER_CMP",
                "entry_price": str(exit_price),
                "target_price": str(target),
                "target_basis": "SPOT",
                "spot_entry_price": str(trigger_quote.last_price),
                "spot_quote_source_timestamp": utc_iso(trigger_quote.source_timestamp),
                "quantity": trade.quantity,
                "decision_at": utc_iso(decision_at),
                "quote_source_timestamp": utc_iso(quote.source_timestamp),
                "quote_received_at": utc_iso(quote.received_at),
                "quote_source": quote.source,
                "reverses_trade_id": trade.trade_id,
            },
        )
        snapshot = MarketSnapshot(
            snapshot_id=_stable_id("entry-snapshot", new_id),
            session_id=trade.session_id, trade_id=new_id, role=MarketRole.FUTURES,
            instrument_token=trade.contract.instrument_token, sampled_at=decision_at,
            source_at=quote.source_timestamp, last_price=float(exit_price),
            freshness="FRESH", source=quote.source,
            idempotency_key=f"mission04:entry-cmp:{new_id}",
        )
        reversal = ReversalEntry(new_trade, event, snapshot)
    inserted = (
        repository.record_paper_exit(command, lease=lease, reversal=reversal)
        if reversal is not None
        else repository.record_paper_exit(command, lease=lease)
    )
    if not inserted:
        return MonitorResult(MonitorStatus.ALREADY_TERMINAL, trade_id, selected_reason)
    return MonitorResult(
        MonitorStatus.REVERSED if reversal is not None else MonitorStatus.EXITED,
        trade_id, selected_reason,
    )


def _same_contract(trade: PaperTrade, selected: SelectedContract) -> bool:
    stored = trade.contract
    return (
        selected.exchange == stored.exchange
        and selected.segment == stored.segment
        and selected.instrument_type == stored.instrument_type
        and selected.underlying_identity == stored.underlying
        and selected.tradingsymbol == stored.tradingsymbol
        and selected.instrument_token == stored.instrument_token
        and selected.expiry == stored.expiry
        and selected.lot_size == stored.lot_size
        and selected.contract_cycle == "MONTHLY"
    )


def _square_off_at_fresh_cmp(
    repository: Mission04Repository,
    trade: PaperTrade,
    quote: FuturesQuote,
    *,
    decision_at: datetime,
    lease: WorkerLease,
    spot_quote: SpotQuote | None,
    spot_status: str | None,
) -> MonitorResult:
    exit_price = quote.last_price
    lot_exits = (
        repository.lot_exits(trade.trade_id)
        if trade.quantity == 2 * trade.contract.lot_size else ()
    )
    gross = _gross_with_lot_exits(trade, exit_price, lot_exits)
    details = {
        "cutoff_at": utc_iso(
            datetime.combine(trade.trading_date, time(15, 0), _IST)
        ),
        "decision_at": utc_iso(decision_at),
        "futures_cmp": str(exit_price),
        "quote_source_timestamp": utc_iso(quote.source_timestamp),
        "quote_received_at": utc_iso(quote.received_at),
        "quote_source": quote.source,
    }
    key = f"mission04:paper-exit:{trade.trade_id}"
    command = PaperExitCommand(
        trade_id=trade.trade_id,
        event_id=_stable_id("paper-exit", trade.trade_id),
        idempotency_key=key,
        reason=ExitReason.SQUARE_OFF,
        exit_price=float(exit_price),
        exit_at=decision_at,
        observed_conditions=(
            ExitConditionObservation(
                idempotency_key=f"mission04:square-off-condition:{trade.trade_id}",
                reason=ExitReason.SQUARE_OFF,
                occurred_at=decision_at,
                details=details,
            ),
        ),
        payload={
            "fill_label": "PAPER_CMP",
            "monitoring_gap_unverified": repository.trade_has_unverified_monitoring_gap(
                trade.trade_id
            ),
            "gross_pnl": str(gross),
            "quantity": trade.quantity,
            "transaction_costs": None,
            "slippage": None,
            **({
                "spot_cmp": spot_quote.last_price if spot_quote is not None else None,
                "spot_quote_source_at": (
                    utc_iso(spot_quote.source_timestamp)
                    if spot_quote is not None and spot_quote.source_timestamp is not None
                    else None
                ),
                "spot_quote_status": spot_status,
            } if spot_status is not None else {}),
            **details,
        },
    )
    inserted = repository.record_paper_exit(command, lease=lease)
    if not inserted:
        return MonitorResult(
            MonitorStatus.ALREADY_TERMINAL,
            trade.trade_id,
            ExitReason.SQUARE_OFF,
        )
    return MonitorResult(MonitorStatus.EXITED, trade.trade_id, ExitReason.SQUARE_OFF)


def _gross_with_lot_exits(trade: PaperTrade, exit_price: Decimal, lot_exits) -> Decimal:
    entry = Decimal(str(trade.entry_price))
    sign = 1 if trade.direction is Direction.LONG else -1
    closed_quantity = sum(lot.quantity for lot in lot_exits)
    if closed_quantity > trade.quantity:
        raise RepositoryError("Recorded lot exits exceed the trade quantity.")
    return sign * (
        sum(
            (Decimal(str(lot.exit_price)) - entry) * lot.quantity
            for lot in lot_exits
        )
        + (exit_price - entry) * (trade.quantity - closed_quantity)
    )


def _relevant_completed_candles(
    trade: PaperTrade,
    candles: Sequence[NormalizedSpotCandle],
    *,
    reference_at: datetime,
    spot_instrument: SpotInstrument,
) -> tuple[NormalizedSpotCandle, ...]:
    reference = reference_at.astimezone(timezone.utc)
    relevant: list[NormalizedSpotCandle] = []
    for candle in candles:
        if not isinstance(candle, NormalizedSpotCandle):
            raise ValueError("Candle selection contains a non-normalized candle.")
        if (
            candle.instrument_token != spot_instrument.instrument_token
            or candle.tradingsymbol != "NIFTY 50"
            or candle.exchange != "NSE"
            or candle.segment != "INDICES"
            or candle.instrument_type != "EQ"
            or candle.underlying_identity != "NIFTY 50"
            or candle.interval != "15minute"
        ):
            raise ValueError("Candle selection contains a non-NIFTY spot instrument.")
        if candle.candle_open_at.astimezone(_IST).date() != trade.trading_date:
            continue
        opened = candle.candle_open_at.astimezone(timezone.utc)
        if opened < trade.entry_at.astimezone(timezone.utc):
            continue
        if (
            candle.candle_close_at.astimezone(timezone.utc) <= reference
            and candle.received_at.astimezone(timezone.utc) <= reference
            and (
                candle.source_timestamp is None
                or candle.source_timestamp.astimezone(timezone.utc) <= reference
            )
        ):
            relevant.append(candle)
    return tuple(relevant)


def _spot_coverage(
    trade: PaperTrade,
    candles: Sequence[NormalizedSpotCandle],
    selection: CandleSelectionResult,
    *,
    session_window: TradingSessionWindow,
    decision_at: datetime,
) -> tuple[bool, str, int]:
    if session_window.trading_date != trade.trading_date:
        return False, "SPOT_SESSION_WINDOW_MISMATCH", 0
    reference = decision_at.astimezone(timezone.utc)
    expected = {
        opening
        for opening in expected_candle_openings(session_window)
        if opening >= trade.entry_at.astimezone(timezone.utc)
        and opening + _BAR <= reference
    }
    actual: dict[datetime, NormalizedSpotCandle] = {}
    for candle in candles:
        opened = candle.candle_open_at.astimezone(timezone.utc)
        if opened in actual:
            return False, "SPOT_CANDLE_DUPLICATE", len(expected)
        actual[opened] = candle
    if any(
        event.candle_open_at.astimezone(timezone.utc) in expected
        for event in selection.integrity_events
    ):
        return False, "SPOT_CANDLE_INTEGRITY_EVENT", len(expected)
    if set(actual) != expected:
        return False, "SPOT_COVERAGE_INCOMPLETE", len(expected)
    return True, "", len(expected)


def _record_market_observations(
    repository: Mission04Repository,
    trade: PaperTrade,
    quote: FuturesQuote,
    spot_quote: SpotQuote,
    candles: Sequence[NormalizedSpotCandle],
) -> None:
    quote_source_at = utc_iso(quote.source_timestamp)
    quote_received_at = utc_iso(quote.received_at)
    quote_key = (
        f"mission04:futures-cmp:{trade.trade_id}:{quote_source_at}:"
        f"{quote_received_at}:{quote.last_price}"
    )
    repository.persist_market_snapshot(
        MarketSnapshot(
            snapshot_id=_stable_id("market-snapshot", quote_key),
            session_id=trade.session_id,
            trade_id=trade.trade_id,
            role=MarketRole.FUTURES,
            instrument_token=trade.contract.instrument_token,
            sampled_at=quote.received_at,
            source_at=quote.source_timestamp,
            last_price=float(quote.last_price),
            freshness="FRESH",
            source=quote.source,
            idempotency_key=quote_key,
        )
    )
    spot_source_at = (
        spot_quote.source_timestamp.isoformat()
        if spot_quote.source_timestamp is not None
        else None
    )
    spot_received_at = utc_iso(spot_quote.received_at)
    spot_key = (
        f"mission04:spot-cmp:{trade.trade_id}:{spot_source_at}:"
        f"{spot_received_at}:{spot_quote.last_price}"
    )
    repository.persist_market_snapshot(
        MarketSnapshot(
            snapshot_id=_stable_id("market-snapshot", spot_key),
            session_id=trade.session_id,
            trade_id=trade.trade_id,
            role=MarketRole.SPOT,
            instrument_token=spot_quote.instrument.instrument_token,
            sampled_at=spot_quote.received_at,
            source_at=spot_quote.source_timestamp,
            last_price=float(spot_quote.last_price),
            freshness="FRESH",
            source=spot_quote.source,
            idempotency_key=spot_key,
        )
    )
    persist_execution_event(
        repository,
        session_id=trade.session_id,
        event_type="FUTURES_CMP_OBSERVED",
        idempotency_key=quote_key,
        occurred_at=quote.received_at,
        payload={
            "trade_id": trade.trade_id,
            "instrument_token": trade.contract.instrument_token,
            "last_price": str(quote.last_price),
            "source_timestamp": quote_source_at,
            "received_at": quote_received_at,
            "source": quote.source,
            "paper_only": True,
        },
    )
    for candle in candles:
        candle_key = (
            f"mission04:spot-sl-candle:{trade.trade_id}:"
            f"{utc_iso(candle.candle_open_at)}:{candle.payload_fingerprint}:"
            f"{utc_iso(candle.received_at)}"
        )
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="SPOT_SL_CANDLE_OBSERVED",
            idempotency_key=candle_key,
            occurred_at=candle.received_at,
            payload={
                "trade_id": trade.trade_id,
                **_candle_payload(candle),
                "payload_fingerprint": candle.payload_fingerprint,
            },
        )


def _record_stop_sequence(
    repository: Mission04Repository,
    trade: PaperTrade,
    evaluation: StopLossEvaluation,
) -> None:
    for candle, count in evaluation.sequence_updates:
        persist_execution_event(
            repository,
            session_id=trade.session_id,
            event_type="SL_SEQUENCE_UPDATED",
            idempotency_key=(
                f"mission04:sl-sequence:{trade.trade_id}:"
                f"{utc_iso(candle.candle_open_at)}"
            ),
            occurred_at=candle.candle_close_at,
            payload={
                "trade_id": trade.trade_id,
                "consecutive_opposite_candles": count,
                "candle_open_at": utc_iso(candle.candle_open_at),
            },
        )


def _require_recovery(
    repository: Mission04Repository,
    trade: PaperTrade,
    *,
    decision_at: datetime,
    lease: WorkerLease,
    reason: str,
) -> MonitorResult:
    if trade.state is TradeState.RECOVERY_REQUIRED:
        return MonitorResult(
            MonitorStatus.RECOVERY_REQUIRED,
            trade.trade_id,
            recovery_reason=reason,
        )
    event_key = (
        f"mission04:recovery-required:{trade.trade_id}:{reason}:{utc_iso(decision_at)}"
    )
    repository.mark_trade_recovery_required(
        trade.trade_id,
        event_id=_stable_id("recovery-required", trade.trade_id, reason, utc_iso(decision_at)),
        idempotency_key=event_key,
        occurred_at=decision_at,
        reason=reason,
        lease=lease,
    )
    persist_execution_event(
        repository,
        session_id=trade.session_id,
        event_type="RECOVERY_REQUIRED",
        idempotency_key=event_key,
        occurred_at=decision_at,
        severity=EventSeverity.ERROR,
        payload={
            "trade_id": trade.trade_id,
            "reason": reason,
            "paper_only": True,
        },
    )
    return MonitorResult(
        MonitorStatus.RECOVERY_REQUIRED,
        trade.trade_id,
        recovery_reason=reason,
    )


def require_trade_recovery(
    repository: Mission04Repository,
    trade: PaperTrade,
    *,
    decision_at: datetime,
    lease: WorkerLease,
    reason: str,
) -> MonitorResult:
    if trade.state is TradeState.RECOVERY_REQUIRED:
        return MonitorResult(
            MonitorStatus.RECOVERY_REQUIRED,
            trade.trade_id,
            recovery_reason=reason,
        )
    return _require_recovery(
        repository,
        trade,
        decision_at=decision_at,
        lease=lease,
        reason=reason,
    )


def _candle_payload(candle: NormalizedSpotCandle) -> dict[str, object]:
    return {
        "instrument_token": candle.instrument_token,
        "candle_open_at": utc_iso(candle.candle_open_at),
        "candle_close_at": utc_iso(candle.candle_close_at),
        "open": candle.open,
        "high": candle.high,
        "low": candle.low,
        "close": candle.close,
        "source_timestamp": (
            utc_iso(candle.source_timestamp) if candle.source_timestamp is not None else None
        ),
        "received_at": utc_iso(candle.received_at),
        "source": candle.data_source,
    }
