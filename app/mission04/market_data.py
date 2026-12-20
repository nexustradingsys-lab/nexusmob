from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo

from app.mission04.instrument_registry import SpotInstrument
from app.mission04.models import require_aware


SPOT_CANDLE_INTERVAL = "15minute"
_IST = ZoneInfo("Asia/Kolkata")


class MarketDataError(RuntimeError):
    """Base class for explicit market-data failures."""


class MarketDataUnavailableError(MarketDataError):
    pass


class MarketDataStaleError(MarketDataError):
    pass


class MarketDataMalformedError(MarketDataError):
    pass


def validate_spot_instrument(instrument: object) -> SpotInstrument:
    if not isinstance(instrument, SpotInstrument):
        raise MarketDataMalformedError("Mission 04 market data requires a SpotInstrument.")
    if (
        instrument.tradingsymbol != "NIFTY 50"
        or instrument.exchange != "NSE"
        or instrument.segment != "INDICES"
        or instrument.instrument_type != "EQ"
        or instrument.underlying_identity != "NIFTY 50"
        or isinstance(instrument.instrument_token, bool)
        or not isinstance(instrument.instrument_token, int)
        or instrument.instrument_token != 256265
    ):
        raise MarketDataMalformedError("Spot instrument identity failed validation.")
    return instrument


@dataclass(frozen=True)
class HistoricalCandleBatch:
    instrument: SpotInstrument
    interval: str
    requested_start_at: datetime
    requested_end_at: datetime
    fetched_at: datetime
    source: str
    candles: Sequence[Mapping[str, object]]
    source_timestamp: datetime | None = None

    def __post_init__(self) -> None:
        validate_spot_instrument(self.instrument)
        if self.interval != SPOT_CANDLE_INTERVAL:
            raise MarketDataMalformedError(
                f"Mission 04 only accepts {SPOT_CANDLE_INTERVAL} spot candles."
            )
        for field in ("requested_start_at", "requested_end_at", "fetched_at"):
            try:
                require_aware(getattr(self, field), field)
            except ValueError as exc:
                raise MarketDataMalformedError(str(exc)) from exc
        if self.source_timestamp is not None:
            try:
                require_aware(self.source_timestamp, "source_timestamp")
            except ValueError as exc:
                raise MarketDataMalformedError(str(exc)) from exc
        if self.requested_end_at < self.requested_start_at:
            raise MarketDataMalformedError("Requested end must not precede requested start.")
        for field in ("requested_start_at", "requested_end_at", "fetched_at"):
            object.__setattr__(self, field, getattr(self, field).astimezone(_IST))
        if not isinstance(self.source, str) or not self.source.strip():
            raise MarketDataMalformedError("Market-data source must be a non-empty string.")
        if not isinstance(self.candles, Sequence):
            raise MarketDataMalformedError("Historical candles must be a sequence.")
        if any(not isinstance(row, Mapping) for row in self.candles):
            raise MarketDataMalformedError("Historical candle records must be mappings.")


@dataclass(frozen=True)
class SpotQuote:
    instrument: SpotInstrument
    last_price: float
    source_timestamp: datetime | None
    received_at: datetime
    source: str

    def __post_init__(self) -> None:
        validate_spot_instrument(self.instrument)
        if isinstance(self.last_price, bool) or not isinstance(self.last_price, (int, float)):
            raise MarketDataMalformedError("Quote last_price must be numeric.")
        if not math.isfinite(float(self.last_price)) or self.last_price <= 0:
            raise MarketDataMalformedError("Quote last_price must be finite and positive.")
        try:
            require_aware(self.received_at, "received_at")
            if self.source_timestamp is not None:
                require_aware(self.source_timestamp, "source_timestamp")
        except ValueError as exc:
            raise MarketDataMalformedError(str(exc)) from exc
        if not isinstance(self.source, str) or not self.source.strip():
            raise MarketDataMalformedError("Market-data source must be a non-empty string.")
        object.__setattr__(self, "received_at", self.received_at.astimezone(_IST))


class SpotMarketDataProvider(Protocol):
    def fetch_historical_spot_candles(
        self,
        instrument: SpotInstrument,
        *,
        start_at: datetime,
        end_at: datetime,
        interval: str = SPOT_CANDLE_INTERVAL,
    ) -> HistoricalCandleBatch: ...

    def fetch_latest_spot_quote(self, instrument: SpotInstrument) -> SpotQuote: ...


def require_fresh_quote(
    quote: SpotQuote,
    *,
    reference_at: datetime,
    max_age: timedelta,
    clock_skew: timedelta = timedelta(0),
) -> SpotQuote:
    try:
        require_aware(reference_at, "reference_at")
    except ValueError as exc:
        raise MarketDataMalformedError(str(exc)) from exc
    if not isinstance(max_age, timedelta) or max_age <= timedelta(0):
        raise ValueError("max_age must be a positive timedelta.")
    if not isinstance(clock_skew, timedelta) or clock_skew < timedelta(0):
        raise ValueError("clock_skew must be a non-negative timedelta.")
    if quote.source_timestamp is None:
        raise MarketDataStaleError("Quote has no verified source timestamp.")
    reference = reference_at.astimezone(timezone.utc)
    received = quote.received_at.astimezone(timezone.utc)
    source = quote.source_timestamp.astimezone(timezone.utc)
    age = reference - source
    if (
        received > reference + clock_skew
        or source > reference + clock_skew
        or age < -clock_skew
        or age > max_age
    ):
        raise MarketDataStaleError("Quote source timestamp is future-dated or stale.")
    return quote
