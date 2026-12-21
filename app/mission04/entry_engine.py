from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
import math
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import TradingSessionWindow
from app.mission04.models import (
    Direction,
    EvaluationResult,
    ScanEvaluation,
    SessionState,
    Signal,
    TradingSession,
    require_aware,
    utc_iso,
)
from app.mission04.repository import Mission04Repository
from app.mission04.dwma_strategy import HeikinAshiCandle, PreparedStrategyInput


ENTRY_CUTOFF_IST = time(14, 30)
STRATEGY_VERSION = "dwma10-v2"
_IST = ZoneInfo("Asia/Kolkata")
_CANDLE_DURATION = timedelta(minutes=15)


class EntryRejectionReason(str, Enum):
    INSUFFICIENT_CANDLES = "INSUFFICIENT_CANDLES"
    INVALID_INPUT = "INVALID_INPUT"
    INPUT_PREPARED_AFTER_EVALUATION = "INPUT_PREPARED_AFTER_EVALUATION"
    DUPLICATE_CANDLE = "DUPLICATE_CANDLE"
    OUT_OF_ORDER_CANDLES = "OUT_OF_ORDER_CANDLES"
    PAIR_NOT_ADJACENT = "PAIR_NOT_ADJACENT"
    DIFFERENT_TRADING_SESSION = "DIFFERENT_TRADING_SESSION"
    CANDLE_OUTSIDE_SESSION = "CANDLE_OUTSIDE_SESSION"
    INCOMPLETE_CANDLE = "INCOMPLETE_CANDLE"
    DWMA_WARMUP = "DWMA_WARMUP"
    AUTH_BASELINE_MISSING = "AUTH_BASELINE_MISSING"
    AUTH_BASELINE_STALE = "AUTH_BASELINE_STALE"
    AUTH_BASELINE_IN_FUTURE = "AUTH_BASELINE_IN_FUTURE"
    OPPORTUNITY_NOT_AFTER_BASELINE = "OPPORTUNITY_NOT_AFTER_BASELINE"
    AT_OR_AFTER_CUTOFF = "AT_OR_AFTER_CUTOFF"
    NO_SETUP = "NO_SETUP"


@dataclass(frozen=True)
class EntryComparisonResults:
    long_a_open_below_dwma: bool
    long_a_close_above_dwma: bool
    long_b_close_above_a_high: bool
    short_a_open_above_dwma: bool
    short_a_close_below_dwma: bool
    short_b_close_below_a_low: bool

    def as_dict(self) -> dict[str, bool]:
        return {
            "long_a_open_below_dwma": self.long_a_open_below_dwma,
            "long_a_close_above_dwma": self.long_a_close_above_dwma,
            "long_b_close_above_a_high": self.long_b_close_above_a_high,
            "short_a_open_above_dwma": self.short_a_open_above_dwma,
            "short_a_close_below_dwma": self.short_a_close_below_dwma,
            "short_b_close_below_a_low": self.short_b_close_below_a_low,
        }


@dataclass(frozen=True)
class PairEligibility:
    eligible: bool
    opportunity_at: datetime
    rejection_reason: EntryRejectionReason | None


@dataclass(frozen=True)
class StrategyEvaluation:
    trading_date: date
    candle_a: HeikinAshiCandle | None
    candle_b: HeikinAshiCandle | None
    direction: Direction | None
    dwma_a: float | None
    comparisons: EntryComparisonResults | None
    rejection_reason: EntryRejectionReason | None
    result: EvaluationResult
    strategy_version: str
    evaluated_at: datetime
    auth_baseline_at: datetime | None

    def __post_init__(self) -> None:
        if not isinstance(self.trading_date, date) or isinstance(self.trading_date, datetime):
            raise ValueError("trading_date must be a date.")
        if not isinstance(self.result, EvaluationResult):
            raise TypeError("result must be an EvaluationResult.")
        if self.direction is not None and not isinstance(self.direction, Direction):
            raise TypeError("direction must be a Direction.")
        if not isinstance(self.strategy_version, str) or not self.strategy_version.strip():
            raise ValueError("strategy_version is required.")
        require_aware(self.evaluated_at, "evaluated_at")
        if self.auth_baseline_at is not None:
            require_aware(self.auth_baseline_at, "auth_baseline_at")
        if self.dwma_a is not None and (
            isinstance(self.dwma_a, bool)
            or not math.isfinite(self.dwma_a)
            or self.dwma_a <= 0
        ):
            raise ValueError("dwma_a must be finite and positive.")
        if self.result is EvaluationResult.LONG and self.direction is not Direction.LONG:
            raise ValueError("LONG evaluation must carry LONG direction.")
        if self.result is EvaluationResult.SHORT and self.direction is not Direction.SHORT:
            raise ValueError("SHORT evaluation must carry SHORT direction.")
        if self.result in (EvaluationResult.NO_SIGNAL, EvaluationResult.DATA_INVALID):
            if self.direction is not None:
                raise ValueError("Non-signal evaluation cannot carry a direction.")

    @property
    def opportunity_at(self) -> datetime | None:
        return self.candle_b.candle_close_at if self.candle_b is not None else None


@dataclass(frozen=True)
class StrategyPersistenceResult:
    evaluation_id: str | None
    signal_id: str | None
    evaluation_inserted: bool
    signal_inserted: bool


def evaluate_pair_eligibility(
    *,
    auth_baseline_at: datetime | None,
    candle_a: HeikinAshiCandle,
    candle_b: HeikinAshiCandle,
    evaluated_at: datetime,
    trading_cutoff_at: datetime,
    session_window: TradingSessionWindow,
) -> PairEligibility:
    """Apply strict post-authentication and pre-cutoff eligibility without replay."""
    require_aware(evaluated_at, "evaluated_at")
    require_aware(trading_cutoff_at, "trading_cutoff_at")
    if not isinstance(session_window, TradingSessionWindow):
        raise TypeError("session_window must be a verified TradingSessionWindow.")
    if not isinstance(candle_a, HeikinAshiCandle) or not isinstance(
        candle_b, HeikinAshiCandle
    ):
        raise TypeError("Eligibility requires HeikinAshiCandle inputs.")
    opportunity_at = candle_b.candle_close_at
    cutoff_local = trading_cutoff_at.astimezone(_IST)
    if (
        cutoff_local.date() != session_window.trading_date
        or cutoff_local.timetz().replace(tzinfo=None) != ENTRY_CUTOFF_IST
    ):
        raise ValueError("Trading cutoff must be 14:30 Asia/Kolkata on the session date.")
    evaluated_utc = evaluated_at.astimezone(timezone.utc)
    if candle_a.candle_close_at > evaluated_utc or opportunity_at > evaluated_utc:
        return PairEligibility(
            False, opportunity_at, EntryRejectionReason.INCOMPLETE_CANDLE
        )
    if auth_baseline_at is None:
        return PairEligibility(
            False, opportunity_at, EntryRejectionReason.AUTH_BASELINE_MISSING
        )
    require_aware(auth_baseline_at, "auth_baseline_at")
    baseline_utc = auth_baseline_at.astimezone(timezone.utc)
    if baseline_utc.astimezone(_IST).date() != session_window.trading_date:
        return PairEligibility(
            False, opportunity_at, EntryRejectionReason.AUTH_BASELINE_STALE
        )
    if baseline_utc > evaluated_at.astimezone(timezone.utc):
        return PairEligibility(
            False, opportunity_at, EntryRejectionReason.AUTH_BASELINE_IN_FUTURE
        )
    if opportunity_at <= baseline_utc:
        return PairEligibility(
            False, opportunity_at, EntryRejectionReason.OPPORTUNITY_NOT_AFTER_BASELINE
        )
    if opportunity_at >= trading_cutoff_at.astimezone(timezone.utc):
        return PairEligibility(
            False, opportunity_at, EntryRejectionReason.AT_OR_AFTER_CUTOFF
        )
    return PairEligibility(True, opportunity_at, None)


def evaluate_entry_pair(
    candle_a: HeikinAshiCandle,
    candle_b: HeikinAshiCandle,
    *,
    dwma_a: float | None,
    auth_baseline_at: datetime | None,
    evaluated_at: datetime,
    trading_cutoff_at: datetime,
    session_window: TradingSessionWindow,
    strategy_version: str,
) -> StrategyEvaluation:
    """Evaluate one consecutive pair; only DWMA_A participates in qualification."""
    _validate_evaluation_clock(evaluated_at, trading_cutoff_at, session_window)
    if not isinstance(strategy_version, str) or not strategy_version.strip():
        raise ValueError("strategy_version is required.")
    if not isinstance(candle_a, HeikinAshiCandle) or not isinstance(
        candle_b, HeikinAshiCandle
    ):
        raise TypeError("Entry evaluation requires HeikinAshiCandle inputs.")

    if candle_a.candle_open_at.astimezone(_IST).date() != session_window.trading_date or (
        candle_b.candle_open_at.astimezone(_IST).date() != session_window.trading_date
    ):
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_a,
            None,
            EntryRejectionReason.DIFFERENT_TRADING_SESSION,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    if (
        candle_a.candle_open_at < session_window.open_at
        or candle_a.candle_close_at > session_window.close_at
        or candle_b.candle_open_at < session_window.open_at
        or candle_b.candle_close_at > session_window.close_at
    ):
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_a,
            None,
            EntryRejectionReason.CANDLE_OUTSIDE_SESSION,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    if (
        candle_a.instrument_token != candle_b.instrument_token
        or candle_a.tradingsymbol != candle_b.tradingsymbol
        or candle_a.exchange != candle_b.exchange
        or candle_a.segment != candle_b.segment
        or candle_a.instrument_type != candle_b.instrument_type
        or candle_a.underlying_identity != candle_b.underlying_identity
    ):
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_a,
            None,
            EntryRejectionReason.INVALID_INPUT,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    if candle_b.candle_open_at - candle_a.candle_open_at != _CANDLE_DURATION:
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_a,
            None,
            EntryRejectionReason.PAIR_NOT_ADJACENT,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    evaluated_utc = evaluated_at.astimezone(timezone.utc)
    if candle_a.candle_close_at > evaluated_utc or candle_b.candle_close_at > evaluated_utc:
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_a,
            None,
            EntryRejectionReason.INCOMPLETE_CANDLE,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    if dwma_a is None:
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            None,
            None,
            EntryRejectionReason.DWMA_WARMUP,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    if isinstance(dwma_a, bool) or not isinstance(dwma_a, (int, float)):
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            None,
            None,
            EntryRejectionReason.INVALID_INPUT,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    dwma_value = float(dwma_a)
    if not math.isfinite(dwma_value) or dwma_value <= 0:
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            None,
            None,
            EntryRejectionReason.INVALID_INPUT,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )

    comparisons = EntryComparisonResults(
        long_a_open_below_dwma=candle_a.open < dwma_value,
        long_a_close_above_dwma=candle_a.close > dwma_value,
        long_b_close_above_a_high=candle_b.close > candle_a.high,
        short_a_open_above_dwma=candle_a.open > dwma_value,
        short_a_close_below_dwma=candle_a.close < dwma_value,
        short_b_close_below_a_low=candle_b.close < candle_a.low,
    )
    eligibility = evaluate_pair_eligibility(
        auth_baseline_at=auth_baseline_at,
        candle_a=candle_a,
        candle_b=candle_b,
        evaluated_at=evaluated_at,
        trading_cutoff_at=trading_cutoff_at,
        session_window=session_window,
    )
    if not eligibility.eligible:
        reason = eligibility.rejection_reason
        invalid_reasons = {
            EntryRejectionReason.AUTH_BASELINE_MISSING,
            EntryRejectionReason.AUTH_BASELINE_STALE,
            EntryRejectionReason.AUTH_BASELINE_IN_FUTURE,
        }
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_value,
            comparisons,
            reason,
            EvaluationResult.DATA_INVALID if reason in invalid_reasons else EvaluationResult.NO_SIGNAL,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )

    if (
        comparisons.long_a_open_below_dwma
        and comparisons.long_a_close_above_dwma
        and comparisons.long_b_close_above_a_high
    ):
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_value,
            comparisons,
            None,
            EvaluationResult.LONG,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    if (
        comparisons.short_a_open_above_dwma
        and comparisons.short_a_close_below_dwma
        and comparisons.short_b_close_below_a_low
    ):
        return _evaluation(
            session_window.trading_date,
            candle_a,
            candle_b,
            dwma_value,
            comparisons,
            None,
            EvaluationResult.SHORT,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    return _evaluation(
        session_window.trading_date,
        candle_a,
        candle_b,
        dwma_value,
        comparisons,
        EntryRejectionReason.NO_SETUP,
        EvaluationResult.NO_SIGNAL,
        strategy_version,
        evaluated_at,
        auth_baseline_at,
    )


def evaluate_latest_pair(
    prepared: PreparedStrategyInput,
    *,
    auth_baseline_at: datetime | None,
    evaluated_at: datetime,
    trading_cutoff_at: datetime,
    session_window: TradingSessionWindow,
    strategy_version: str,
) -> StrategyEvaluation:
    """Evaluate only the latest two candles from the requested trading session."""
    _validate_evaluation_clock(evaluated_at, trading_cutoff_at, session_window)
    if not isinstance(prepared, PreparedStrategyInput):
        raise TypeError("prepared must be a PreparedStrategyInput.")
    if len(prepared.regular_candles) != len(prepared.heikin_ashi_candles) or (
        len(prepared.regular_candles) != len(prepared.dwma_values)
    ):
        return _empty_evaluation(
            session_window.trading_date,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
            EntryRejectionReason.INVALID_INPUT,
        )
    if prepared.reference_at > evaluated_at.astimezone(timezone.utc):
        return _empty_evaluation(
            session_window.trading_date,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
            EntryRejectionReason.INPUT_PREPARED_AFTER_EVALUATION,
        )
    opens = [candle.candle_open_at for candle in prepared.regular_candles]
    for earlier, later in zip(opens, opens[1:]):
        if later <= earlier:
            reason = (
                EntryRejectionReason.DUPLICATE_CANDLE
                if later == earlier
                else EntryRejectionReason.OUT_OF_ORDER_CANDLES
            )
            return _empty_evaluation(
                session_window.trading_date,
                strategy_version,
                evaluated_at,
                auth_baseline_at,
                reason,
            )
    session_indices = [
        index
        for index, candle in enumerate(prepared.regular_candles)
        if candle.candle_open_at.astimezone(_IST).date() == session_window.trading_date
    ]
    if len(session_indices) < 2:
        return _empty_evaluation(
            session_window.trading_date,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
            EntryRejectionReason.INSUFFICIENT_CANDLES,
        )
    a_index, b_index = session_indices[-2:]
    if prepared.dwma_values[b_index] is None:
        return _evaluation(
            session_window.trading_date,
            prepared.heikin_ashi_candles[a_index],
            prepared.heikin_ashi_candles[b_index],
            prepared.dwma_values[a_index],
            None,
            EntryRejectionReason.DWMA_WARMUP,
            EvaluationResult.DATA_INVALID,
            strategy_version,
            evaluated_at,
            auth_baseline_at,
        )
    return evaluate_entry_pair(
        prepared.heikin_ashi_candles[a_index],
        prepared.heikin_ashi_candles[b_index],
        dwma_a=prepared.dwma_values[a_index],
        auth_baseline_at=auth_baseline_at,
        evaluated_at=evaluated_at,
        trading_cutoff_at=trading_cutoff_at,
        session_window=session_window,
        strategy_version=strategy_version,
    )


def persist_strategy_evaluation(
    repository: Mission04Repository,
    session: TradingSession,
    evaluation: StrategyEvaluation,
) -> StrategyPersistenceResult:
    """Persist one evaluation and, if positive, its signal through the repository."""
    if not isinstance(repository, Mission04Repository):
        raise TypeError("repository must be a Mission04Repository.")
    if not isinstance(session, TradingSession) or not isinstance(evaluation, StrategyEvaluation):
        raise TypeError("A TradingSession and StrategyEvaluation are required.")
    if session.state not in (SessionState.ARMED, SessionState.SCANNING):
        raise ValueError("Strategy evaluations can only be persisted for an armed or scanning session.")
    if session.trading_date != evaluation.trading_date:
        raise ValueError("Evaluation trading date does not match its session.")
    if not _same_instant(session.auth_baseline_at, evaluation.auth_baseline_at):
        raise ValueError("Evaluation authentication baseline does not match its session.")
    candle_a = evaluation.candle_a
    candle_b = evaluation.candle_b
    opportunity_at = evaluation.opportunity_at
    if candle_a is None or candle_b is None or opportunity_at is None:
        return StrategyPersistenceResult(None, None, False, False)
    if (
        candle_a.candle_close_at > evaluation.evaluated_at
        or candle_b.candle_close_at > evaluation.evaluated_at
    ):
        return StrategyPersistenceResult(None, None, False, False)

    evaluation_id = _stable_record_id(
        "evaluation", session.session_id, opportunity_at, evaluation.strategy_version
    )
    values = _evaluation_values(evaluation)
    scan_evaluation = ScanEvaluation(
        evaluation_id=evaluation_id,
        session_id=session.session_id,
        candle_b_close_at=opportunity_at,
        strategy_version=evaluation.strategy_version,
        result=evaluation.result,
        evaluation_data=values,
        created_at=evaluation.evaluated_at,
    )
    evaluation_inserted = repository.persist_evaluation(scan_evaluation)

    signal_id: str | None = None
    signal_inserted = False
    if evaluation.direction is not None:
        signal_id = _stable_record_id(
            "signal", session.session_id, opportunity_at, evaluation.strategy_version
        )
        signal = Signal(
            signal_id=signal_id,
            evaluation_id=evaluation_id,
            session_id=session.session_id,
            direction=evaluation.direction,
            candle_a_open_at=candle_a.candle_open_at,
            candle_b_open_at=candle_b.candle_open_at,
            opportunity_at=opportunity_at,
            strategy_version=evaluation.strategy_version,
            values=values,
            created_at=evaluation.evaluated_at,
        )
        signal_inserted = repository.persist_signal(signal)
    return StrategyPersistenceResult(
        evaluation_id, signal_id, evaluation_inserted, signal_inserted
    )


def _validate_evaluation_clock(
    evaluated_at: datetime,
    trading_cutoff_at: datetime,
    session_window: TradingSessionWindow,
) -> None:
    require_aware(evaluated_at, "evaluated_at")
    require_aware(trading_cutoff_at, "trading_cutoff_at")
    if not isinstance(session_window, TradingSessionWindow):
        raise TypeError("session_window must be a verified TradingSessionWindow.")
    cutoff_local = trading_cutoff_at.astimezone(_IST)
    if (
        cutoff_local.date() != session_window.trading_date
        or cutoff_local.timetz().replace(tzinfo=None) != ENTRY_CUTOFF_IST
    ):
        raise ValueError("Trading cutoff must be 14:30 Asia/Kolkata on the session date.")


def _evaluation(
    trading_date: date,
    candle_a: HeikinAshiCandle | None,
    candle_b: HeikinAshiCandle | None,
    dwma_a: float | None,
    comparisons: EntryComparisonResults | None,
    reason: EntryRejectionReason | None,
    result: EvaluationResult,
    strategy_version: str,
    evaluated_at: datetime,
    auth_baseline_at: datetime | None,
) -> StrategyEvaluation:
    if auth_baseline_at is not None:
        require_aware(auth_baseline_at, "auth_baseline_at")
    return StrategyEvaluation(
        trading_date=trading_date,
        candle_a=candle_a,
        candle_b=candle_b,
        direction=(
            Direction.LONG if result is EvaluationResult.LONG
            else Direction.SHORT if result is EvaluationResult.SHORT
            else None
        ),
        dwma_a=dwma_a,
        comparisons=comparisons,
        rejection_reason=reason,
        result=result,
        strategy_version=strategy_version,
        evaluated_at=evaluated_at.astimezone(timezone.utc),
        auth_baseline_at=(
            auth_baseline_at.astimezone(timezone.utc)
            if auth_baseline_at is not None
            else None
        ),
    )


def _empty_evaluation(
    trading_date: date,
    strategy_version: str,
    evaluated_at: datetime,
    auth_baseline_at: datetime | None,
    reason: EntryRejectionReason,
) -> StrategyEvaluation:
    return _evaluation(
        trading_date,
        None,
        None,
        None,
        None,
        reason,
        EvaluationResult.DATA_INVALID,
        strategy_version,
        evaluated_at,
        auth_baseline_at,
    )


def _evaluation_values(evaluation: StrategyEvaluation) -> dict[str, object]:
    candle_a = evaluation.candle_a
    candle_b = evaluation.candle_b
    if candle_a is None or candle_b is None:
        raise ValueError("Persisted pair evaluation requires both candles.")

    def candle_values(candle: HeikinAshiCandle) -> dict[str, object]:
        return {
            "open_at": utc_iso(candle.candle_open_at),
            "close_at": utc_iso(candle.candle_close_at),
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
        }

    return {
        "trading_date": evaluation.trading_date.isoformat(),
        "candle_a": candle_values(candle_a),
        "candle_b": candle_values(candle_b),
        "dwma_a": evaluation.dwma_a,
        "comparisons": (
            evaluation.comparisons.as_dict() if evaluation.comparisons is not None else None
        ),
        "direction": evaluation.direction.value if evaluation.direction is not None else None,
        "rejection_reason": (
            evaluation.rejection_reason.value
            if evaluation.rejection_reason is not None
            else None
        ),
        "authentication_baseline_at": (
            utc_iso(evaluation.auth_baseline_at)
            if evaluation.auth_baseline_at is not None
            else None
        ),
    }


def _stable_record_id(
    kind: str, session_id: str, opportunity_at: datetime, strategy_version: str
) -> str:
    identity = "|".join(
        (kind, session_id, utc_iso(opportunity_at), strategy_version)
    )
    return f"m04-{kind}-{uuid5(NAMESPACE_URL, identity).hex}"


def _same_instant(left: datetime | None, right: datetime | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return left.astimezone(timezone.utc) == right.astimezone(timezone.utc)
