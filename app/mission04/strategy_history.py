from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from app.mission04.calendar import CalendarResult, CalendarStatus, TradingCalendar
from app.mission04.candle_engine import (
    CandleEngineError,
    CandleNormalizationResult,
    CandleRejectionCode,
    CandleSelectionResult,
    CoverageStatus,
    TradingSessionWindow,
    detect_candle_gaps,
    normalize_batch,
    select_completed_candles,
    session_window_from_calendar,
)
from app.mission04.dwma_strategy import PreparedStrategyInput, prepare_strategy_input
from app.mission04.instrument_registry import SpotInstrument
from app.mission04.market_data import SpotMarketDataProvider
from app.mission04.models import require_aware


_IST = ZoneInfo("Asia/Kolkata")
HISTORY_LOOKBACK_DAYS = 16


@dataclass(frozen=True)
class StrategyHistory:
    prepared: PreparedStrategyInput
    normalized: CandleNormalizationResult
    completed: CandleSelectionResult
    evaluated_at: datetime


def load_strategy_history(
    provider: SpotMarketDataProvider,
    instrument: SpotInstrument,
    calendar: TradingCalendar,
    *,
    session_window: TradingSessionWindow,
    requested_at: datetime,
    clock: Callable[[], datetime],
    previous_calendar: TradingCalendar | None = None,
    allow_provisional: Callable[[CalendarResult], bool] | None = None,
) -> StrategyHistory:
    require_aware(requested_at, "requested_at")
    trading_date = session_window.trading_date
    if requested_at.astimezone(_IST).date() != trading_date:
        raise CandleEngineError("Strategy history request is outside the trading date.")
    first_date = trading_date - timedelta(days=HISTORY_LOOKBACK_DAYS)
    windows: dict[date, TradingSessionWindow] = {}
    for offset in range(HISTORY_LOOKBACK_DAYS):
        day = first_date + timedelta(days=offset)
        history_calendar = (
            calendar if day.year == trading_date.year else previous_calendar
        )
        if history_calendar is None:
            raise CandleEngineError(
                f"Previous-year calendar is required to validate strategy history for {day}."
            )
        result = history_calendar.evaluate(day, checked_at=requested_at)
        approved_provisional = bool(
            result.provisional and allow_provisional and allow_provisional(result)
        )
        if (result.provisional and not approved_provisional) or result.status is CalendarStatus.UNVERIFIED:
            raise CandleEngineError(f"Strategy history calendar is unverified for {day}.")
        if result.status is CalendarStatus.CLOSED:
            if result.special_session is not None:
                raise CandleEngineError(
                    f"Strategy history has an unsupported special session on {day}."
                )
            continue
        windows[day] = session_window_from_calendar(
            result,
            regular_open_time=time(9, 15),
            regular_close_time=time(15, 30),
            regular_source_reference=session_window.source_reference,
            allow_provisional=approved_provisional,
        )
    windows[trading_date] = session_window
    start_at = datetime.combine(first_date, time(9, 15), _IST)
    end_at = min(requested_at, session_window.close_at)
    batch = provider.fetch_historical_spot_candles(
        instrument,
        start_at=start_at,
        end_at=end_at,
        interval="15minute",
    )
    evaluated_at = clock()
    require_aware(evaluated_at, "clock")
    normalized = normalize_batch(batch)
    completed = select_completed_candles(
        normalized,
        reference_at=evaluated_at,
        session_windows=windows,
    )
    if any(
        rejection.code is not CandleRejectionCode.INCOMPLETE_CANDLE
        for rejection in completed.rejected
    ):
        raise CandleEngineError("Strategy history contains rejected candle data.")
    if normalized.conflicting_timestamps or normalized.out_of_order_timestamps:
        raise CandleEngineError("Strategy history contains conflicting or out-of-order candles.")
    if any(candle.candle_close_at > requested_at for candle in completed.accepted):
        raise CandleEngineError("A candle closed while strategy history was being fetched.")
    for day, window in windows.items():
        candles = tuple(
            candle for candle in completed.accepted
            if candle.candle_open_at.astimezone(_IST).date() == day
        )
        coverage = detect_candle_gaps(
            candles,
            instrument=instrument,
            session_window=window,
            reference_at=requested_at,
        )
        if coverage.status is not CoverageStatus.COMPLETE:
            raise CandleEngineError(
                f"Strategy history coverage is {coverage.status.value} for {day}; "
                f"{len(coverage.missing_timestamps)} completed candles are missing."
            )
    if sum(
        candle.candle_open_at.astimezone(_IST).date() == trading_date
        for candle in completed.accepted
    ) < 2:
        raise CandleEngineError("Insufficient completed current-session candles.")
    prepared = prepare_strategy_input(
        completed.accepted,
        reference_at=evaluated_at,
        session_windows=windows,
    )
    return StrategyHistory(prepared, normalized, completed, evaluated_at)
