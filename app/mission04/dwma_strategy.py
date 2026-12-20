from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
from numbers import Real
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import NormalizedSpotCandle, TradingSessionWindow
from app.mission04.models import require_aware


DWMA_LENGTH = 10
SPOT_CANDLE_INTERVAL = "15minute"
_CANDLE_DURATION = timedelta(minutes=15)
_IST = ZoneInfo("Asia/Kolkata")


class StrategyDataError(ValueError):
    pass


@dataclass(frozen=True)
class HeikinAshiCandle:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    segment: str
    instrument_type: str
    underlying_identity: str
    interval: str
    candle_open_at: datetime
    candle_close_at: datetime
    open: float
    high: float
    low: float
    close: float
    source_timestamp: datetime | None
    received_at: datetime
    data_source: str
    payload_fingerprint: str
    api_timestamp: datetime | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.instrument_token, bool)
            or not isinstance(self.instrument_token, int)
            or self.instrument_token != 256265
        ):
            raise ValueError("Heikin Ashi candles require NIFTY 50 spot token 256265.")
        if (
            self.tradingsymbol != "NIFTY 50"
            or self.exchange != "NSE"
            or self.segment != "INDICES"
            or self.instrument_type != "EQ"
            or self.underlying_identity != "NIFTY 50"
            or self.interval != SPOT_CANDLE_INTERVAL
        ):
            raise ValueError("Heikin Ashi candles must preserve NIFTY 50 spot identity.")
        for field in ("candle_open_at", "candle_close_at", "received_at"):
            require_aware(getattr(self, field), field)
            object.__setattr__(self, field, getattr(self, field).astimezone(_IST))
        if self.source_timestamp is not None:
            require_aware(self.source_timestamp, "source_timestamp")
        if self.api_timestamp is not None:
            require_aware(self.api_timestamp, "api_timestamp")
        if self.candle_close_at - self.candle_open_at != _CANDLE_DURATION:
            raise ValueError("Heikin Ashi candle must span exactly 15 minutes.")
        _validate_ohlc(self.open, self.high, self.low, self.close)
        if (
            not isinstance(self.data_source, str)
            or not self.data_source.strip()
            or not isinstance(self.payload_fingerprint, str)
            or not self.payload_fingerprint.strip()
        ):
            raise ValueError("Heikin Ashi provenance is required.")


@dataclass(frozen=True)
class PreparedStrategyInput:
    regular_candles: tuple[NormalizedSpotCandle, ...]
    heikin_ashi_candles: tuple[HeikinAshiCandle, ...]
    dwma_values: tuple[float | None, ...]
    reference_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.reference_at, "reference_at")
        if any(not isinstance(candle, NormalizedSpotCandle) for candle in self.regular_candles):
            raise TypeError("regular_candles must contain normalized spot candles.")
        if any(not isinstance(candle, HeikinAshiCandle) for candle in self.heikin_ashi_candles):
            raise TypeError("heikin_ashi_candles must contain HeikinAshiCandle values.")
        if not (
            len(self.regular_candles)
            == len(self.heikin_ashi_candles)
            == len(self.dwma_values)
        ):
            raise ValueError("Regular candles, Heikin Ashi candles, and DWMA values must align.")
        for regular, heikin_ashi in zip(
            self.regular_candles, self.heikin_ashi_candles, strict=True
        ):
            if (
                regular.instrument_token != heikin_ashi.instrument_token
                or regular.candle_open_at != heikin_ashi.candle_open_at
                or regular.candle_close_at != heikin_ashi.candle_close_at
            ):
                raise ValueError("Prepared candle representations must preserve identity and time.")
        for value in self.dwma_values:
            if value is not None and (
                isinstance(value, bool)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("DWMA values must be finite and positive.")
        object.__setattr__(self, "reference_at", self.reference_at.astimezone(_IST))


def wma(values: Iterable[float | None], length: int) -> tuple[float | None, ...]:
    """Return a linearly weighted moving average with canonical rolling warmup."""
    if isinstance(length, bool) or not isinstance(length, int) or length < 1:
        raise ValueError("WMA length must be a positive integer.")
    source = _numeric_series(values)
    weights = tuple(range(1, length + 1))
    weight_total = sum(weights)
    output: list[float | None] = [None] * len(source)
    for end in range(length - 1, len(source)):
        window = source[end - length + 1 : end + 1]
        if any(value is None for value in window):
            continue
        output[end] = sum(
            value * weight
            for value, weight in zip(window, weights, strict=True)
            if value is not None
        ) / weight_total
    return tuple(output)


def dwma(values: Iterable[float | None], length: int = DWMA_LENGTH) -> tuple[float | None, ...]:
    """Calculate DWMA as WMA(WMA(series, length), length)."""
    return wma(wma(values, length), length)


def to_heikin_ashi(
    candles: Sequence[NormalizedSpotCandle],
    *,
    session_windows: Mapping[date, TradingSessionWindow] | None = None,
) -> tuple[HeikinAshiCandle, ...]:
    """Convert validated regular spot candles without modifying their source rows."""
    regular = tuple(candles)
    if any(not isinstance(candle, NormalizedSpotCandle) for candle in regular):
        raise StrategyDataError("Heikin Ashi conversion requires normalized spot candles.")
    _validate_candle_sequence(regular, session_windows=session_windows)

    result: list[HeikinAshiCandle] = []
    previous_open: float | None = None
    previous_close: float | None = None
    for candle in regular:
        ha_close = (candle.open + candle.high + candle.low + candle.close) / 4
        ha_open = (
            (candle.open + candle.close) / 2
            if previous_open is None or previous_close is None
            else (previous_open + previous_close) / 2
        )
        result.append(
            HeikinAshiCandle(
                instrument_token=candle.instrument_token,
                tradingsymbol=candle.tradingsymbol,
                exchange=candle.exchange,
                segment=candle.segment,
                instrument_type=candle.instrument_type,
                underlying_identity=candle.underlying_identity,
                interval=candle.interval,
                candle_open_at=candle.candle_open_at,
                candle_close_at=candle.candle_close_at,
                open=ha_open,
                high=max(candle.high, ha_open, ha_close),
                low=min(candle.low, ha_open, ha_close),
                close=ha_close,
                source_timestamp=candle.source_timestamp,
                received_at=candle.received_at,
                data_source=candle.data_source,
                payload_fingerprint=candle.payload_fingerprint,
                api_timestamp=candle.api_timestamp,
            )
        )
        previous_open = ha_open
        previous_close = ha_close
    return tuple(result)


def prepare_strategy_input(
    candles: Sequence[NormalizedSpotCandle],
    *,
    reference_at: datetime,
    session_windows: Mapping[date, TradingSessionWindow] | None = None,
) -> PreparedStrategyInput:
    """Prepare completed Phase 5 spot candles for HA and DWMA(10) evaluation."""
    try:
        require_aware(reference_at, "reference_at")
    except ValueError as exc:
        raise StrategyDataError(str(exc)) from exc
    reference_ist = reference_at.astimezone(_IST)
    regular = tuple(candles)
    if any(not isinstance(candle, NormalizedSpotCandle) for candle in regular):
        raise StrategyDataError("Strategy input accepts only Phase 5 normalized spot candles.")
    _validate_candle_sequence(regular, session_windows=session_windows)
    for candle in regular:
        if candle.candle_close_at > reference_ist:
            raise StrategyDataError("Strategy input contains an incomplete spot candle.")
        if candle.received_at > reference_ist or (
            candle.source_timestamp is not None
            and candle.source_timestamp.astimezone(_IST) > reference_ist
        ):
            raise StrategyDataError("Strategy input contains future-dated candle metadata.")
    ha_candles = to_heikin_ashi(regular, session_windows=session_windows)
    dwma_values = dwma(
        (candle.close for candle in ha_candles),
        DWMA_LENGTH,
    )
    return PreparedStrategyInput(
        regular_candles=regular,
        heikin_ashi_candles=ha_candles,
        dwma_values=dwma_values,
        reference_at=reference_ist,
    )


def _numeric_series(values: Iterable[float | None]) -> tuple[float | None, ...]:
    try:
        source = tuple(values)
    except TypeError as exc:
        raise StrategyDataError("WMA input must be an iterable of numbers.") from exc
    normalized: list[float | None] = []
    for index, value in enumerate(source):
        if value is None:
            normalized.append(None)
            continue
        if isinstance(value, bool) or not isinstance(value, Real):
            raise StrategyDataError(f"WMA input at index {index} is not numeric.")
        converted = float(value)
        if math.isnan(converted):
            normalized.append(None)
        elif not math.isfinite(converted):
            raise StrategyDataError(f"WMA input at index {index} is not finite.")
        else:
            normalized.append(converted)
    return tuple(normalized)


def _validate_candle_sequence(
    candles: Sequence[NormalizedSpotCandle],
    *,
    session_windows: Mapping[date, TradingSessionWindow] | None = None,
) -> None:
    previous: datetime | None = None
    session_dates = sorted(session_windows) if session_windows is not None else []
    first_identity: tuple[int, str, str, str, str, str] | None = None
    for index, candle in enumerate(candles):
        if not isinstance(candle, NormalizedSpotCandle):
            raise StrategyDataError(f"Strategy candle {index} is not a normalized spot candle.")
        identity = (
            candle.instrument_token,
            candle.tradingsymbol,
            candle.exchange,
            candle.segment,
            candle.instrument_type,
            candle.underlying_identity,
        )
        if first_identity is None:
            first_identity = identity
        elif identity != first_identity:
            raise StrategyDataError("Strategy candles contain mixed instrument identities.")
        open_at = candle.candle_open_at
        if session_windows is not None:
            window = session_windows.get(open_at.astimezone(_IST).date())
            if (
                window is None
                or open_at < window.open_at
                or candle.candle_close_at > window.close_at
            ):
                raise StrategyDataError("Strategy candle is outside its verified session.")
        if previous is not None and open_at <= previous:
            reason = "duplicate" if open_at == previous else "out-of-order"
            raise StrategyDataError(f"Strategy candles contain a {reason} timestamp.")
        if previous is not None:
            previous_date = previous.astimezone(_IST).date()
            current_date = open_at.astimezone(_IST).date()
            if previous_date == current_date:
                consecutive = open_at - previous == _CANDLE_DURATION
            else:
                consecutive = (
                    session_windows is not None
                    and previous_date in session_windows
                    and current_date in session_windows
                    and session_dates.index(previous_date) + 1
                    == session_dates.index(current_date)
                    and previous + _CANDLE_DURATION == session_windows[previous_date].close_at
                    and open_at == session_windows[current_date].open_at
                )
            if not consecutive:
                raise StrategyDataError(
                    "Strategy candles contain a missing bar or an unverified trading-session boundary."
                )
        local_open = open_at.astimezone(_IST)
        if (
            local_open.second != 0
            or local_open.microsecond != 0
            or local_open.minute % 15 != 0
            or candle.candle_close_at - open_at != _CANDLE_DURATION
        ):
            raise StrategyDataError("Strategy candle timestamp is not aligned to 15-minute bars.")
        previous = open_at


def _validate_ohlc(open_: float, high: float, low: float, close: float) -> None:
    values = (open_, high, low, close)
    if any(not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("Heikin Ashi OHLC values must be finite and positive.")
    if high < max(open_, close, low) or low > min(open_, close, high):
        raise ValueError("Heikin Ashi OHLC values do not form a valid candle.")
