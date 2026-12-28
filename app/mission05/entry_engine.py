from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import math
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import TradingSessionWindow
from app.mission04.dwma_strategy import HeikinAshiCandle, PreparedStrategyInput
from app.mission04.market_data import SpotQuote, require_fresh_quote
from app.mission04.models import Direction, require_aware


STRATEGY_VERSION = "mission05-options-v1"
_IST = ZoneInfo("Asia/Kolkata")
_BAR = timedelta(minutes=15)
_ENTRY_START = time(9, 45)
_ENTRY_CUTOFF = time(14, 30)


class EntryDataError(ValueError):
    """Entry data cannot be verified for the current opportunity."""


@dataclass(frozen=True)
class IntrabarSetup:
    candle: HeikinAshiCandle
    dwma: float
    direction: Direction

    def __post_init__(self) -> None:
        if not isinstance(self.candle, HeikinAshiCandle):
            raise TypeError("Setup requires a completed Heikin Ashi candle.")
        if isinstance(self.dwma, bool) or not isinstance(self.dwma, (int, float)):
            raise TypeError("Setup DWMA must be numeric.")
        if not math.isfinite(self.dwma) or self.dwma <= 0:
            raise EntryDataError("Setup DWMA must be finite and positive.")
        if self.direction is Direction.LONG:
            valid = self.candle.open < self.dwma < self.candle.close
        elif self.direction is Direction.SHORT:
            valid = self.candle.open > self.dwma > self.candle.close
        else:
            raise TypeError("Setup direction must be LONG or SHORT.")
        if not valid:
            raise EntryDataError("Setup does not strictly cross DWMA.")

    @property
    def confirmation_open_at(self) -> datetime:
        return self.candle.candle_close_at

    @property
    def confirmation_close_at(self) -> datetime:
        return self.confirmation_open_at + _BAR

    @property
    def breakout_level(self) -> Decimal:
        return Decimal(
            str(self.candle.high if self.direction is Direction.LONG else self.candle.low)
        )


def current_setup(
    prepared: PreparedStrategyInput,
    *,
    session_window: TradingSessionWindow,
    evaluated_at: datetime,
    cutoff: time = _ENTRY_CUTOFF,
) -> IntrabarSetup | None:
    """Identify a completed crossover whose following candle is still forming."""
    require_aware(evaluated_at, "evaluated_at")
    if not isinstance(prepared, PreparedStrategyInput):
        raise TypeError("A prepared strategy history is required.")
    if not isinstance(session_window, TradingSessionWindow):
        raise TypeError("A verified trading session window is required.")
    now = evaluated_at.astimezone(_IST)
    if now.date() != session_window.trading_date:
        raise EntryDataError("Evaluation is outside the trading date.")
    if prepared.reference_at > now:
        raise EntryDataError("Strategy history was prepared after evaluation.")
    if not prepared.heikin_ashi_candles:
        raise EntryDataError("Completed strategy history is unavailable.")
    candle = prepared.heikin_ashi_candles[-1]
    value = prepared.dwma_values[-1]
    if prepared.reference_at < candle.candle_close_at:
        raise EntryDataError("Strategy history contains an incomplete setup.")
    if candle.candle_open_at.date() != session_window.trading_date:
        raise EntryDataError("The setup is not from the current trading session.")
    if (
        candle.candle_open_at < session_window.open_at
        or candle.candle_close_at > session_window.close_at
    ):
        raise EntryDataError("The setup is outside the verified session.")
    if not candle.candle_close_at <= now < candle.candle_close_at + _BAR:
        raise EntryDataError("The setup is not the latest completed candle.")
    if not _ENTRY_START <= now.time() < cutoff:
        raise EntryDataError("Evaluation is outside the entry window.")
    if value is None:
        raise EntryDataError("The setup DWMA has not warmed up.")
    if candle.open < value < candle.close:
        return IntrabarSetup(candle, value, Direction.LONG)
    if candle.open > value > candle.close:
        return IntrabarSetup(candle, value, Direction.SHORT)
    return None


def evaluate_spot_tick(
    setup: IntrabarSetup,
    quote: SpotQuote,
    *,
    auth_baseline_at: datetime,
    evaluated_at: datetime,
    max_age: timedelta,
    clock_skew: timedelta,
    cutoff: time = _ENTRY_CUTOFF,
) -> bool:
    """Use a fresh post-authentication spot tick, never a reconstructed breach."""
    if not isinstance(setup, IntrabarSetup):
        raise TypeError("A verified intrabar setup is required.")
    if not isinstance(quote, SpotQuote):
        raise TypeError("A NIFTY 50 spot quote is required.")
    require_aware(auth_baseline_at, "auth_baseline_at")
    require_aware(evaluated_at, "evaluated_at")
    now = evaluated_at.astimezone(_IST)
    baseline = auth_baseline_at.astimezone(_IST)
    if baseline.date() != now.date() or baseline > now:
        raise EntryDataError("Authentication baseline is not valid for this session.")
    if (
        not setup.confirmation_open_at <= now < setup.confirmation_close_at
        or not _ENTRY_START <= now.time() < cutoff
    ):
        raise EntryDataError("The confirmation candle is no longer eligible.")
    require_fresh_quote(quote, reference_at=now, max_age=max_age, clock_skew=clock_skew)
    source = quote.source_timestamp
    if source is None:
        raise EntryDataError("A source timestamp is required.")
    source = source.astimezone(timezone.utc)
    received = quote.received_at.astimezone(timezone.utc)
    if (
        source <= auth_baseline_at.astimezone(timezone.utc)
        or source < setup.confirmation_open_at.astimezone(timezone.utc)
        or source >= setup.confirmation_close_at.astimezone(timezone.utc)
        or source > now.astimezone(timezone.utc)
        or received > now.astimezone(timezone.utc)
        or received <= auth_baseline_at.astimezone(timezone.utc)
    ):
        raise EntryDataError("The spot tick is not a current post-authentication observation.")
    price = Decimal(str(quote.last_price))
    return (
        price > setup.breakout_level
        if setup.direction is Direction.LONG
        else price < setup.breakout_level
    )
