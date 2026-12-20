from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
import logging
import math
import time as monotonic_time
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

from app.mission04.calendar import CalendarStatus, TradingCalendar
from app.mission04.candle_engine import (
    CandleEngineError,
    normalize_batch,
    require_complete_session_coverage,
    select_completed_candles,
    session_window_from_calendar,
)
from app.auth.zerodha import KiteAuthenticationError
from app.mission04.dwma_strategy import DWMA_LENGTH, StrategyDataError, prepare_strategy_input
from app.mission04.entry_engine import StrategyEvaluation, evaluate_latest_pair
from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    RegistryResolutionError,
    resolve_instrument_registry,
)
from app.mission04.kite_market_data import (
    CandleTimestampSemantics,
    ContractMetadataSnapshot,
)
from app.mission04.market_data import MarketDataError
from app.mission04.models import SelectedFuturesContract, require_aware
from app.mission04.paper_execution import FuturesQuoteError
from app.mission04.worker import AuthenticationStatus


_IST = ZoneInfo("Asia/Kolkata")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketDataDiagnosticResult:
    status: str
    live_validation_requested: bool
    authentication_ready: bool | None
    contract_metadata_status: str
    spot_identity: Mapping[str, object] | None
    futures_identity: Mapping[str, object] | None
    tick_size_policy_status: str
    latest_completed_spot_candle: Mapping[str, object] | None
    candle_timestamp_interpretation: str
    futures_quote: Mapping[str, object] | None
    candidate_signal: Mapping[str, object] | None
    candle_validation: Mapping[str, object] | None
    errors: tuple[str, ...]
    raw_candle_inspection: Mapping[str, object] | None = None
    stage_timings_ms: Mapping[str, int] = field(default_factory=dict)


@contextmanager
def _timed_stage(name: str, timings: dict[str, int]) -> Generator[None, None, None]:
    started_at = monotonic_time.monotonic()
    _LOGGER.info("mission04_diagnostic_stage_started stage=%s", name)
    outcome = "ok"
    try:
        yield
    except Exception as exc:
        outcome = f"error:{type(exc).__name__}"
        raise
    finally:
        duration_ms = round((monotonic_time.monotonic() - started_at) * 1000)
        timings[name] = duration_ms
        _LOGGER.info(
            "mission04_diagnostic_stage_completed stage=%s duration_ms=%d outcome=%s",
            name,
            duration_ms,
            outcome,
        )


def market_data_check_not_requested() -> MarketDataDiagnosticResult:
    return MarketDataDiagnosticResult(
        status="LIVE_VALIDATION_NOT_REQUESTED",
        live_validation_requested=False,
        authentication_ready=None,
        contract_metadata_status="NOT_CHECKED",
        spot_identity=None,
        futures_identity=None,
        tick_size_policy_status="NOT_CHECKED",
        latest_completed_spot_candle=None,
        candle_timestamp_interpretation="UNVERIFIED",
        futures_quote=None,
        candidate_signal=None,
        candle_validation=None,
        errors=(
            "No live Kite access was requested. No client was created and no network call was made.",
            "Contract metadata, NIFTY 50 spot data, and futures quotes were not checked.",
        ),
    )


def run_market_data_diagnostic(
    adapter,
    calendar: TradingCalendar,
    *,
    clock: Callable[[], datetime],
    checked_at: datetime,
    authentication_baseline_at: datetime,
    regular_session_source_reference: str,
    freshness_policy: MasterFreshnessPolicy,
) -> MarketDataDiagnosticResult:
    """Fetch and validate data only; never persists or invokes paper execution."""
    require_aware(checked_at, "checked_at")
    require_aware(authentication_baseline_at, "authentication_baseline_at")
    if not isinstance(regular_session_source_reference, str) or not regular_session_source_reference.strip():
        raise ValueError("A verified regular-session source reference is required.")
    if not isinstance(freshness_policy, MasterFreshnessPolicy):
        raise TypeError("An explicit master freshness policy is required.")

    errors: list[str] = []
    stage_timings: dict[str, int] = {}

    def build_result(**values) -> MarketDataDiagnosticResult:
        return MarketDataDiagnosticResult(
            **values,
            stage_timings_ms=dict(stage_timings),
        )

    try:
        with _timed_stage("authentication", stage_timings):
            authentication = adapter.verify(checked_at)
    except MarketDataError as exc:
        return build_result(
            status="BLOCKED",
            live_validation_requested=True,
            authentication_ready=None,
            contract_metadata_status="NOT_CHECKED",
            spot_identity=None,
            futures_identity=None,
            tick_size_policy_status="NOT_CHECKED",
            latest_completed_spot_candle=None,
            candle_timestamp_interpretation="UNVERIFIED",
            futures_quote=None,
            candidate_signal=None,
            candle_validation=None,
            errors=(str(exc),),
        )
    if not isinstance(authentication, AuthenticationStatus):
        raise TypeError("Authentication provider must return AuthenticationStatus.")
    if not authentication.authenticated:
        return build_result(
            status="BLOCKED",
            live_validation_requested=True,
            authentication_ready=False,
            contract_metadata_status="NOT_CHECKED",
            spot_identity=None,
            futures_identity=None,
            tick_size_policy_status="NOT_CHECKED",
            latest_completed_spot_candle=None,
            candle_timestamp_interpretation="UNVERIFIED",
            futures_quote=None,
            candidate_signal=None,
            candle_validation=None,
            errors=("Kite authentication is unavailable or invalid.",),
        )

    try:
        with _timed_stage("contract_metadata", stage_timings):
            master: ContractMetadataSnapshot = adapter.fetch_contract_metadata(checked_at)
        with _timed_stage("registry_resolution", stage_timings):
            resolved_at = _read_clock(clock)
            registry = resolve_instrument_registry(
                master.records,
                trading_at=resolved_at,
                master_fetched_at=master.fetched_at,
                reference_at=resolved_at,
                freshness_policy=freshness_policy,
            )
    except (KiteAuthenticationError, MarketDataError, RegistryResolutionError, ValueError) as exc:
        return build_result(
            status="BLOCKED",
            live_validation_requested=True,
            authentication_ready=True,
            contract_metadata_status="INVALID_OR_UNVERIFIED",
            spot_identity=None,
            futures_identity=None,
            tick_size_policy_status="UNVERIFIED",
            latest_completed_spot_candle=None,
            candle_timestamp_interpretation="UNVERIFIED",
            futures_quote=None,
            candidate_signal=None,
            candle_validation=None,
            errors=(str(exc),),
        )
    _LOGGER.info(
        "mission04_diagnostic_contract_metadata_ready records=%d",
        len(master.records),
    )
    metadata_status = (
        "OPERATOR_VALID_UNTIL_EXPIRY"
        if freshness_policy.max_age is None
        else "FRESH"
    )

    spot_payload = {
        "exchange": registry.spot.exchange,
        "segment": registry.spot.segment,
        "instrument_type": registry.spot.instrument_type,
        "tradingsymbol": registry.spot.tradingsymbol,
        "instrument_token": registry.spot.instrument_token,
        "underlying_identity": registry.spot.underlying_identity,
    }
    futures_payload = {
        "exchange": registry.futures.exchange,
        "segment": registry.futures.segment,
        "instrument_type": registry.futures.instrument_type,
        "tradingsymbol": registry.futures.tradingsymbol,
        "instrument_token": registry.futures.instrument_token,
        "underlying_identity": registry.futures.underlying_identity,
        "expiry": registry.futures.expiry.isoformat(),
        "lot_size": registry.futures.lot_size,
        "contract_cycle": registry.futures.contract_cycle,
        "metadata_verified_at": registry.futures.master_fetched_at.isoformat(),
        "metadata_fingerprint": registry.futures.master_fingerprint,
        "selection_reason": registry.futures.selection_reason,
    }
    with _timed_stage("calendar_evaluation", stage_timings):
        calendar_result = calendar.evaluate(
            resolved_at.astimezone(_IST).date(),
            checked_at=resolved_at,
        )
    if calendar_result.status is not CalendarStatus.OPEN or calendar_result.provisional:
        return build_result(
            status="BLOCKED",
            live_validation_requested=True,
            authentication_ready=True,
            contract_metadata_status=metadata_status,
            spot_identity=spot_payload,
            futures_identity=futures_payload,
            tick_size_policy_status="NOT_CHECKED",
            latest_completed_spot_candle=None,
            candle_timestamp_interpretation=adapter.policy.candle_timestamp_semantics.value,
            futures_quote=None,
            candidate_signal=None,
            candle_validation=None,
            errors=(f"Trading calendar is {calendar_result.status.value}: {calendar_result.reason}",),
        )

    raw_candle_inspection = None
    try:
        with _timed_stage("spot_candles_and_strategy", stage_timings):
            window = session_window_from_calendar(
                calendar_result,
                regular_open_time=time(9, 15),
                regular_close_time=time(15, 30),
                regular_source_reference=regular_session_source_reference,
            )
            candle_end_at = min(resolved_at, window.close_at)
            if (
                adapter.policy.candle_timestamp_semantics
                is CandleTimestampSemantics.UNVERIFIED
            ):
                raw_sample = adapter.inspect_historical_spot_candles(
                    registry.spot,
                    start_at=window.open_at,
                    end_at=candle_end_at,
                )
                raw_candle_inspection = _inspect_raw_candles(raw_sample.candles)
                errors.append(
                    "Candle timestamp semantics are unverified; the raw sample was "
                    "excluded from strategy processing."
                )
                evaluation = None
                completed = None
                normalized = None
            else:
                batch = adapter.fetch_historical_spot_candles(
                    registry.spot,
                    start_at=window.open_at,
                    end_at=candle_end_at,
                )
                evaluated_at = _read_clock(clock)
                normalized = normalize_batch(
                    batch,
                    naive_timezone=adapter.policy.naive_timestamp_timezone,
                )
                completed = select_completed_candles(
                    normalized,
                    reference_at=evaluated_at,
                    session_windows=window,
                )
                require_complete_session_coverage(
                    normalized,
                    completed,
                    instrument=registry.spot,
                    session_window=window,
                    reference_at=evaluated_at,
                )
                if len(completed.accepted) < 2 * DWMA_LENGTH:
                    raise StrategyDataError(
                        "Insufficient completed spot candles for DWMA setup and confirmation."
                    )
                prepared = prepare_strategy_input(
                    completed.accepted,
                    reference_at=evaluated_at,
                )
                evaluation = evaluate_latest_pair(
                    prepared,
                    auth_baseline_at=authentication_baseline_at,
                    evaluated_at=evaluated_at,
                    trading_cutoff_at=datetime.combine(
                        window.trading_date, time(14, 30), _IST
                    ),
                    session_window=window,
                    strategy_version="dwma10-v1",
                )
    except (
        KiteAuthenticationError,
        MarketDataError,
        CandleEngineError,
        StrategyDataError,
        ValueError,
    ) as exc:
        errors.append(str(exc))
        evaluation = None
        completed = None
        normalized = None

    latest_candle = None
    candle_validation = None
    candidate = None
    if normalized is not None and completed is not None:
        candle_validation = {
            "normalized": len(normalized.accepted),
            "rejected": len(normalized.rejected),
            "completed": len(completed.accepted),
            "excluded": len(completed.rejected),
        }
        if completed.accepted:
            candle = completed.accepted[-1]
            latest_candle = {
                "open_at": candle.candle_open_at.isoformat(),
                "close_at": candle.candle_close_at.isoformat(),
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "instrument_token": candle.instrument_token,
                "data_source": candle.data_source,
            }
    if isinstance(evaluation, StrategyEvaluation):
        candidate = _evaluation_payload(evaluation)

    futures_quote_payload = None
    tick_status = "UNVERIFIED"
    try:
        with _timed_stage("futures_quote", stage_timings):
            selected = registry.futures
            contract = SelectedFuturesContract(
                exchange=selected.exchange,
                segment=selected.segment,
                instrument_type=selected.instrument_type,
                underlying=selected.underlying_identity,
                tradingsymbol=selected.tradingsymbol,
                instrument_token=selected.instrument_token,
                expiry=selected.expiry,
                lot_size=selected.lot_size,
                master_fetched_at=selected.master_fetched_at,
                master_fingerprint=selected.master_fingerprint,
            )
            quote = adapter.fetch_futures_quote(contract)
            if quote.last_price % quote.tick_size != 0:
                raise FuturesQuoteError("Futures quote does not match the verified tick size.")
            futures_quote_payload = {
                "instrument_token": quote.instrument.instrument_token,
                "tradingsymbol": quote.instrument.tradingsymbol,
                "last_price": str(quote.last_price),
                "source_timestamp": (
                    quote.source_timestamp.isoformat()
                    if quote.source_timestamp is not None
                    else None
                ),
                "received_at": quote.received_at.isoformat(),
                "source": quote.source,
                "freshness": "FRESH",
            }
            tick_status = "MATCHED"
    except (FuturesQuoteError, MarketDataError, KiteAuthenticationError) as exc:
        errors.append(str(exc))

    return build_result(
        status="VALIDATED" if not errors else "PARTIAL_OR_BLOCKED",
        live_validation_requested=True,
        authentication_ready=True,
        contract_metadata_status=metadata_status,
        spot_identity=spot_payload,
        futures_identity=futures_payload,
        tick_size_policy_status=tick_status,
        latest_completed_spot_candle=latest_candle,
        candle_timestamp_interpretation=adapter.policy.candle_timestamp_semantics.value,
        futures_quote=futures_quote_payload,
        candidate_signal=candidate,
        candle_validation=candle_validation,
        errors=tuple(errors),
        raw_candle_inspection=raw_candle_inspection,
    )


def _read_clock(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    require_aware(value, "clock")
    return value


def _evaluation_payload(evaluation: StrategyEvaluation) -> Mapping[str, object]:
    candle_a = evaluation.candle_a
    candle_b = evaluation.candle_b
    return {
        "qualified": evaluation.direction is not None,
        "direction": evaluation.direction.value if evaluation.direction else None,
        "trading_date": evaluation.trading_date.isoformat(),
        "candle_a_open_at": candle_a.candle_open_at.isoformat() if candle_a else None,
        "candle_b_open_at": candle_b.candle_open_at.isoformat() if candle_b else None,
        "dwma_a": evaluation.dwma_a,
        "comparisons": evaluation.comparisons.as_dict() if evaluation.comparisons else None,
        "rejection_reason": (
            evaluation.rejection_reason.value
            if evaluation.rejection_reason
            else None
        ),
        "strategy_version": evaluation.strategy_version,
        "evaluated_at": evaluation.evaluated_at.isoformat(),
    }


def _inspect_raw_candles(
    candles: tuple[Mapping[str, object], ...],
) -> Mapping[str, object]:
    timestamps: list[datetime | None] = []
    timestamp_details: list[Mapping[str, object]] = []
    raw_keys: list[tuple[str, str]] = []
    aware_flags: list[bool] = []

    for candle in candles:
        raw = candle["date"]
        parsed: datetime | None = None
        if isinstance(raw, datetime):
            parsed = raw
            raw_value = raw.isoformat()
            raw_type = "datetime"
        elif isinstance(raw, str):
            raw_value = raw
            raw_type = "string"
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                pass
        else:
            raw_value = "[unsupported]"
            raw_type = type(raw).__name__

        aware = bool(parsed and parsed.tzinfo and parsed.utcoffset() is not None)
        aware_flags.append(aware)
        timestamps.append(parsed)
        raw_keys.append((raw_type, raw_value))
        timestamp_details.append(
            {
                "value": raw_value,
                "type": raw_type,
                "timezone_aware": aware if parsed is not None else None,
                "timezone_name": parsed.tzname() if parsed is not None else None,
                "utc_offset_seconds": (
                    int(parsed.utcoffset().total_seconds())
                    if aware and parsed is not None
                    else None
                ),
            }
        )

    comparable = all(value is not None for value in timestamps) and (
        not any(aware_flags) or all(aware_flags)
    )
    ordered_values: list[datetime] = []
    if comparable:
        ordered_values = [
            value.astimezone(timezone.utc) if value.tzinfo else value
            for value in timestamps
            if value is not None
        ]
    duplicate_count = len(raw_keys) - len(set(raw_keys))
    strictly_increasing = comparable and all(
        left < right for left, right in zip(ordered_values, ordered_values[1:])
    )
    missing_intervals = 0
    irregular_gaps = 0
    if strictly_increasing:
        for left, right in zip(ordered_values, ordered_values[1:]):
            seconds = (right - left).total_seconds()
            if seconds > 15 * 60:
                intervals, remainder = divmod(int(seconds), 15 * 60)
                if remainder == 0:
                    missing_intervals += intervals - 1
                else:
                    irregular_gaps += 1

    sample_indexes = range(min(5, len(candles)))
    return {
        "timestamp_semantics": "UNVERIFIED",
        "opening_time_semantics": "UNVERIFIED_FROM_RESPONSE",
        "completion_status": "UNVERIFIED_TIMESTAMP_SEMANTICS",
        "ohlc_field_mapping": {
            "date": "timestamp",
            "open": "open",
            "high": "high",
            "low": "low",
            "close": "close",
        },
        "returned_candle_count": len(candles),
        "ordering": (
            "INSUFFICIENT_CANDLES"
            if len(candles) < 2
            else (
                "STRICTLY_INCREASING"
                if strictly_increasing
                else "UNVERIFIED_OR_NOT_STRICTLY_INCREASING"
            )
        ),
        "duplicate_timestamp_count": duplicate_count,
        "missing_15_minute_intervals": (
            missing_intervals if strictly_increasing and len(candles) > 1 else None
        ),
        "irregular_gap_count": (
            irregular_gaps
            if strictly_increasing and len(candles) > 1
            else None
        ),
        "last_returned_timestamp": (
            timestamp_details[-1] if timestamp_details else None
        ),
        "latest_timestamp_by_value": (
            timestamp_details[ordered_values.index(max(ordered_values))]
            if ordered_values
            else None
        ),
        "timestamps": timestamp_details,
        "sample_candles": [
            {
                "timestamp": timestamp_details[index],
                "open": _json_safe_market_value(candles[index].get("open")),
                "high": _json_safe_market_value(candles[index].get("high")),
                "low": _json_safe_market_value(candles[index].get("low")),
                "close": _json_safe_market_value(candles[index].get("close")),
            }
            for index in sample_indexes
        ],
    }


def _json_safe_market_value(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
