from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from enum import Enum
import hashlib
import json
import math
from typing import Iterable, Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo

from app.mission04.calendar import CalendarResult, CalendarStatus
from app.mission04.instrument_registry import SpotInstrument
from app.mission04.market_data import (
    HistoricalCandleBatch,
    MarketDataError,
    MarketDataMalformedError,
    MarketDataStaleError,
    MarketDataUnavailableError,
    SPOT_CANDLE_INTERVAL,
    validate_spot_instrument,
)
from app.mission04.models import SpotCandle, require_aware, utc_iso
from app.mission04.repository import CandleConflictError


_IST = ZoneInfo("Asia/Kolkata")
_CANDLE_DURATION = timedelta(minutes=15)
_CANDLE_DURATION_SECONDS = int(_CANDLE_DURATION.total_seconds())


class CandleEngineError(ValueError):
    pass


class CandleRejectionCode(str, Enum):
    MALFORMED_RECORD = "MALFORMED_RECORD"
    MISSING_TIMESTAMP = "MISSING_TIMESTAMP"
    INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
    NAIVE_TIMESTAMP = "NAIVE_TIMESTAMP"
    OUTSIDE_REQUEST_RANGE = "OUTSIDE_REQUEST_RANGE"
    MISSING_OHLC_FIELD = "MISSING_OHLC_FIELD"
    INVALID_PRICE = "INVALID_PRICE"
    INVALID_OHLC = "INVALID_OHLC"
    INVALID_VOLUME = "INVALID_VOLUME"
    INVALID_SOURCE_TIMESTAMP = "INVALID_SOURCE_TIMESTAMP"
    INSTRUMENT_MISMATCH = "INSTRUMENT_MISMATCH"
    INTERVAL_MISMATCH = "INTERVAL_MISMATCH"
    CONFLICTING_DUPLICATE = "CONFLICTING_DUPLICATE"
    FUTURE_CANDLE = "FUTURE_CANDLE"
    FUTURE_DATA_TIMESTAMP = "FUTURE_DATA_TIMESTAMP"
    INCOMPLETE_CANDLE = "INCOMPLETE_CANDLE"
    OUTSIDE_SESSION = "OUTSIDE_SESSION"


class CoverageStatus(str, Enum):
    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    CONFLICTING = "CONFLICTING"


class RecoveryStatus(str, Enum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    CONFLICTING = "CONFLICTING"
    UNAVAILABLE = "UNAVAILABLE"
    INVALID_INSTRUMENT = "INVALID_INSTRUMENT"


@dataclass(frozen=True)
class NormalizedSpotCandle:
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
    volume: float | None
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
            raise ValueError("instrument_token must be positive.")
        if (
            self.tradingsymbol != "NIFTY 50"
            or self.exchange != "NSE"
            or self.segment != "INDICES"
            or self.instrument_type != "EQ"
            or self.underlying_identity != "NIFTY 50"
        ):
            raise ValueError("Normalized candle must identify NIFTY 50 spot.")
        if self.interval != SPOT_CANDLE_INTERVAL:
            raise ValueError("Mission 04 only normalizes 15-minute candles.")
        for field in ("candle_open_at", "candle_close_at", "received_at"):
            require_aware(getattr(self, field), field)
        if self.source_timestamp is not None:
            require_aware(self.source_timestamp, "source_timestamp")
        for field in ("candle_open_at", "candle_close_at", "received_at"):
            object.__setattr__(
                self, field, getattr(self, field).astimezone(_IST)
            )
        if self.api_timestamp is not None:
            require_aware(self.api_timestamp, "api_timestamp")
        if self.candle_close_at - self.candle_open_at != _CANDLE_DURATION:
            raise ValueError("Candle close must be exactly 15 minutes after its open.")
        _validate_ohlc(self.open, self.high, self.low, self.close)
        if self.volume is not None and (
            not math.isfinite(self.volume) or self.volume < 0
        ):
            raise ValueError("volume must be finite and non-negative.")
        if (
            not isinstance(self.data_source, str)
            or not self.data_source.strip()
            or not isinstance(self.payload_fingerprint, str)
            or not self.payload_fingerprint.strip()
        ):
            raise ValueError("Candle source and payload fingerprint are required.")

    def to_persistence_model(self) -> SpotCandle:
        identity = f"{self.instrument_token}|{self.interval}|{utc_iso(self.candle_open_at)}"
        candle_id = "spot-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return SpotCandle(
            candle_id=candle_id,
            instrument_token=self.instrument_token,
            interval=self.interval,
            candle_open_at=self.candle_open_at,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
            source=self.data_source,
            received_at=self.received_at,
            api_timestamp=self.api_timestamp,
        )


@dataclass(frozen=True)
class CandleRejection:
    record_index: int
    code: CandleRejectionCode
    message: str
    candle_open_at: datetime | None = None


@dataclass(frozen=True)
class CandleIntegrityEvent:
    code: str
    candle_open_at: datetime
    record_indices: tuple[int, ...]
    detail: str


@dataclass(frozen=True)
class CandleNormalizationResult:
    accepted: tuple[NormalizedSpotCandle, ...]
    rejected: tuple[CandleRejection, ...]
    deduplicated_timestamps: tuple[datetime, ...]
    conflicting_timestamps: tuple[datetime, ...]
    out_of_order_timestamps: tuple[datetime, ...]
    integrity_events: tuple[CandleIntegrityEvent, ...]


@dataclass(frozen=True)
class CandleSelectionResult:
    accepted: tuple[NormalizedSpotCandle, ...]
    rejected: tuple[CandleRejection, ...]
    integrity_events: tuple[CandleIntegrityEvent, ...]


@dataclass(frozen=True)
class TradingSessionWindow:
    trading_date: date
    open_at: datetime
    close_at: datetime
    calendar_version: str
    source_reference: str

    def __post_init__(self) -> None:
        if not isinstance(self.trading_date, date) or isinstance(self.trading_date, datetime):
            raise TypeError("trading_date must be a date.")
        for field in ("open_at", "close_at"):
            require_aware(getattr(self, field), field)
        local_open = self.open_at.astimezone(_IST)
        local_close = self.close_at.astimezone(_IST)
        if local_open.date() != self.trading_date or local_close.date() != self.trading_date:
            raise ValueError("Session window must begin and end on its Asia/Kolkata trading date.")
        duration_seconds = (local_close - local_open).total_seconds()
        if duration_seconds <= 0 or duration_seconds % _CANDLE_DURATION_SECONDS:
            raise ValueError("Session window duration must contain whole 15-minute candles.")
        if (
            local_open.second != 0
            or local_open.microsecond != 0
            or local_open.minute % 15 != 0
            or local_close.second != 0
            or local_close.microsecond != 0
            or local_close.minute % 15 != 0
        ):
            raise ValueError("Session window boundaries must align to the 15-minute grid.")
        if (
            not isinstance(self.calendar_version, str)
            or not self.calendar_version.strip()
            or not isinstance(self.source_reference, str)
            or not self.source_reference.strip()
        ):
            raise ValueError("Session window requires verified calendar provenance.")
        object.__setattr__(self, "open_at", local_open)
        object.__setattr__(self, "close_at", local_close)


@dataclass(frozen=True)
class CandleGapReport:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    segment: str
    interval: str
    trading_date: date
    expected_timestamps: tuple[datetime, ...]
    missing_timestamps: tuple[datetime, ...]
    unexpected_timestamps: tuple[datetime, ...]
    duplicate_timestamps: tuple[datetime, ...]
    conflicting_timestamps: tuple[datetime, ...]
    out_of_order_timestamps: tuple[datetime, ...]
    status: CoverageStatus


@dataclass(frozen=True)
class RecoveryResult:
    status: RecoveryStatus
    reports: tuple[CandleGapReport, ...]
    persisted_count: int
    already_present_count: int
    rejected: tuple[CandleRejection, ...]
    integrity_events: tuple[CandleIntegrityEvent, ...]
    errors: tuple[str, ...]
    deduplicated_timestamps: tuple[datetime, ...] = ()
    out_of_order_timestamps: tuple[datetime, ...] = ()


class SpotCandleRepository(Protocol):
    def persist_candle(self, candle: SpotCandle) -> bool: ...

    def spot_candles_between(
        self,
        instrument_token: int,
        *,
        start_at: datetime,
        end_at: datetime,
        limit: int = 2_000,
    ) -> tuple[SpotCandle, ...]: ...


class _RecordFailure(ValueError):
    def __init__(
        self,
        code: CandleRejectionCode,
        message: str,
        candle_open_at: datetime | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.candle_open_at = candle_open_at


def session_window_from_calendar(
    result: CalendarResult,
    *,
    regular_open_time: time | None = None,
    regular_close_time: time | None = None,
    regular_source_reference: str | None = None,
    allow_provisional: bool = False,
) -> TradingSessionWindow:
    if getattr(result, "provisional", False) and not allow_provisional:
        raise CandleEngineError(
            "A provisional operator-provided calendar cannot define verified trading session hours."
        )
    if result.status is not CalendarStatus.OPEN or result.calendar_version is None:
        raise CandleEngineError("A verified OPEN calendar result is required for candle coverage.")
    if result.special_session is not None:
        session = result.special_session
        if session.session_date != result.trading_date:
            raise CandleEngineError("Special session date does not match the calendar result.")
        if session.timezone_name != "Asia/Kolkata":
            raise CandleEngineError("Special session timezone must be Asia/Kolkata.")
        if (
            not isinstance(session.open_time, time)
            or not isinstance(session.close_time, time)
            or session.open_time.tzinfo is not None
            or session.close_time.tzinfo is not None
            or session.open_time >= session.close_time
        ):
            raise CandleEngineError("Special session times must be valid IST wall-clock times.")
        session_date = session.session_date
        open_time = session.open_time
        close_time = session.close_time
        source_reference = session.source_reference
    else:
        if (
            regular_open_time is None
            or regular_close_time is None
            or not regular_source_reference
        ):
            raise CandleEngineError(
                "Regular session hours and their verified source reference must be supplied."
            )
        if not isinstance(regular_open_time, time) or not isinstance(regular_close_time, time):
            raise CandleEngineError("Regular session hours must be time values.")
        if regular_open_time.tzinfo is not None or regular_close_time.tzinfo is not None:
            raise CandleEngineError("Regular session hours must be Asia/Kolkata wall-clock times.")
        session_date = result.trading_date
        open_time = regular_open_time
        close_time = regular_close_time
        source_reference = regular_source_reference
    try:
        open_at = datetime.combine(session_date, open_time, tzinfo=_IST)
        close_at = datetime.combine(session_date, close_time, tzinfo=_IST)
        return TradingSessionWindow(
            trading_date=session_date,
            open_at=open_at,
            close_at=close_at,
            calendar_version=result.calendar_version,
            source_reference=source_reference,
        )
    except (TypeError, ValueError) as exc:
        raise CandleEngineError(f"Invalid verified session window: {exc}") from exc


def normalize_batch(
    batch: HistoricalCandleBatch,
    *,
    naive_timezone: tzinfo | None = None,
) -> CandleNormalizationResult:
    return normalize_spot_candles(
        batch.candles,
        instrument=batch.instrument,
        received_at=batch.fetched_at,
        data_source=batch.source,
        interval=batch.interval,
        requested_start_at=batch.requested_start_at,
        requested_end_at=batch.requested_end_at,
        batch_source_timestamp=batch.source_timestamp,
        naive_timezone=naive_timezone,
    )


def normalize_spot_candles(
    records: Iterable[Mapping[str, object]],
    *,
    instrument: SpotInstrument,
    received_at: datetime,
    data_source: str,
    interval: str = SPOT_CANDLE_INTERVAL,
    requested_start_at: datetime | None = None,
    requested_end_at: datetime | None = None,
    batch_source_timestamp: datetime | None = None,
    naive_timezone: tzinfo | None = None,
) -> CandleNormalizationResult:
    instrument = validate_spot_instrument(instrument)
    if naive_timezone is not None:
        raise CandleEngineError("Naive candle timestamps are rejected without a verified API timezone.")
    if interval != SPOT_CANDLE_INTERVAL:
        raise CandleEngineError("Mission 04 candle interval must be 15minute.")
    _require_source(data_source, "data_source")
    received_ist = received_at.astimezone(_IST)
    if (requested_start_at is None) != (requested_end_at is None):
        raise ValueError("Both requested_start_at and requested_end_at must be supplied together.")
    request_start = requested_start_at.astimezone(_IST) if requested_start_at else None
    request_end = requested_end_at.astimezone(_IST) if requested_end_at else None
    if request_start is not None and request_end is not None and request_end < request_start:
        raise ValueError("requested_end_at must not precede requested_start_at.")
    batch_source_utc = (
        batch_source_timestamp
        if batch_source_timestamp is not None
        else None
    )
    try:
        input_records = tuple(records)
    except TypeError as exc:
        raise CandleEngineError("Candle records must be iterable.") from exc

    valid: list[tuple[int, NormalizedSpotCandle]] = []
    rejected: list[CandleRejection] = []
    identity_mismatches: dict[datetime, list[int]] = {}
    out_of_order: list[datetime] = []
    previous_open: datetime | None = None

    for index, raw in enumerate(input_records):
        if not isinstance(raw, Mapping):
            rejected.append(
                CandleRejection(index, CandleRejectionCode.MALFORMED_RECORD, "Record must be a mapping.")
            )
            continue
        try:
            candle_open_at = _record_timestamp(
                raw.get("timestamp", raw.get("date")),
                "timestamp",
            )
            api_timestamp = _parse_api_timestamp(
                raw.get("api_timestamp", raw.get("timestamp", raw.get("date"))),
                "api_timestamp",
            )
        except _RecordFailure as exc:
            rejected.append(CandleRejection(index, exc.code, str(exc)))
            continue
        if previous_open is not None and candle_open_at < previous_open:
            out_of_order.append(candle_open_at)
        previous_open = candle_open_at

        if request_start is not None and request_end is not None:
            if candle_open_at < request_start or candle_open_at > request_end:
                rejected.append(
                    CandleRejection(
                        index,
                        CandleRejectionCode.OUTSIDE_REQUEST_RANGE,
                        "Candle open is outside the requested range.",
                        candle_open_at,
                    )
                )
                continue
        record_interval = raw.get("interval", interval)
        if record_interval != interval:
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.INTERVAL_MISMATCH,
                    f"Expected interval {interval}.",
                    candle_open_at,
                )
            )
            continue

        source_timestamp_value = raw.get("source_timestamp", batch_source_utc)
        try:
            source_timestamp = (
                _record_timestamp(
                    source_timestamp_value,
                    "source_timestamp",
                )
                if source_timestamp_value is not None
                else None
            )
        except _RecordFailure as exc:
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.INVALID_SOURCE_TIMESTAMP,
                    str(exc),
                    candle_open_at,
                )
            )
            continue

        identity_error = _identity_mismatch(raw, instrument)
        if identity_error is not None:
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.INSTRUMENT_MISMATCH,
                    identity_error,
                    candle_open_at,
                )
            )
            identity_mismatches.setdefault(candle_open_at, []).append(index)
            continue

        try:
            open_price = _number(raw, "open", positive=True)
            high_price = _number(raw, "high", positive=True)
            low_price = _number(raw, "low", positive=True)
            close_price = _number(raw, "close", positive=True)
            try:
                _validate_ohlc(open_price, high_price, low_price, close_price)
            except ValueError as exc:
                raise _RecordFailure(
                    CandleRejectionCode.INVALID_OHLC, str(exc)
                ) from exc
            volume_value = raw.get("volume")
            volume = (
                None
                if volume_value is None
                else _coerce_number(volume_value, "volume", allow_zero=True)
            )
        except _RecordFailure as exc:
            rejected.append(
                CandleRejection(index, exc.code, str(exc), candle_open_at)
            )
            continue

        payload_fingerprint = _fingerprint_candle(
            instrument=instrument,
            interval=interval,
            candle_open_at=candle_open_at,
            source_timestamp=source_timestamp,
            api_timestamp=api_timestamp,
            open_price=open_price,
            high_price=high_price,
            low_price=low_price,
            close_price=close_price,
            volume=volume,
            data_source=data_source,
        )
        try:
            candle = NormalizedSpotCandle(
                instrument_token=instrument.instrument_token,
                tradingsymbol=instrument.tradingsymbol,
                exchange=instrument.exchange,
                segment=instrument.segment,
                instrument_type=instrument.instrument_type,
                underlying_identity=instrument.underlying_identity,
                interval=interval,
                candle_open_at=candle_open_at,
                candle_close_at=candle_open_at + _CANDLE_DURATION,
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume=volume,
                source_timestamp=source_timestamp,
                received_at=received_ist,
                data_source=data_source,
                payload_fingerprint=payload_fingerprint,
                api_timestamp=api_timestamp,
            )
        except ValueError as exc:
            rejected.append(
                CandleRejection(
                    index, CandleRejectionCode.INVALID_OHLC, str(exc), candle_open_at
                )
            )
            continue
        valid.append((index, candle))

    grouped: dict[datetime, list[tuple[int, NormalizedSpotCandle]]] = {}
    for item in valid:
        grouped.setdefault(item[1].candle_open_at, []).append(item)

    accepted: dict[datetime, tuple[int, NormalizedSpotCandle]] = {}
    duplicates: list[datetime] = []
    conflicts: list[datetime] = []
    events: list[CandleIntegrityEvent] = []
    for candle_open_at, group in grouped.items():
        fingerprints = {candle.payload_fingerprint for _, candle in group}
        if len(fingerprints) == 1:
            accepted[candle_open_at] = group[0]
            if len(group) > 1:
                duplicates.append(candle_open_at)
        else:
            conflicts.append(candle_open_at)
            indices = tuple(index for index, _ in group)
            rejected.extend(
                CandleRejection(
                    index,
                    CandleRejectionCode.CONFLICTING_DUPLICATE,
                    "Different payloads share the same spot instrument, interval and candle open.",
                    candle_open_at,
                )
                for index in indices
            )
            events.append(
                CandleIntegrityEvent(
                    "CONFLICTING_DUPLICATE",
                    candle_open_at,
                    indices,
                    "Conflicting spot payloads were rejected; no record was selected.",
                )
            )

    for candle_open_at, bad_indices in identity_mismatches.items():
        accepted_item = accepted.pop(candle_open_at, None)
        if accepted_item is None:
            continue
        accepted_index, _ = accepted_item
        conflicts.append(candle_open_at)
        affected = tuple([accepted_index, *bad_indices])
        rejected = [
            CandleRejection(
                item.record_index,
                CandleRejectionCode.CONFLICTING_DUPLICATE,
                "Different instrument identities share the same candle timestamp.",
                candle_open_at,
            )
            if item.record_index in affected and item.candle_open_at == candle_open_at
            else item
            for item in rejected
        ]
        rejected.append(
            CandleRejection(
                accepted_index,
                CandleRejectionCode.CONFLICTING_DUPLICATE,
                "Different instrument identities share the same candle timestamp.",
                candle_open_at,
            )
        )
        events.append(
            CandleIntegrityEvent(
                "INSTRUMENT_IDENTITY_CONFLICT",
                candle_open_at,
                affected,
                "Spot identity mismatch invalidated every row for this logical candle.",
            )
        )

    return CandleNormalizationResult(
        accepted=tuple(
            candle for _, candle in sorted(accepted.values(), key=lambda item: item[1].candle_open_at)
        ),
        rejected=tuple(sorted(rejected, key=lambda item: item.record_index)),
        deduplicated_timestamps=tuple(sorted(set(duplicates))),
        conflicting_timestamps=tuple(sorted(set(conflicts))),
        out_of_order_timestamps=tuple(sorted(set(out_of_order))),
        integrity_events=tuple(events),
    )


def select_completed_candles(
    normalized: CandleNormalizationResult,
    *,
    reference_at: datetime,
    session_windows: Mapping[date, TradingSessionWindow] | TradingSessionWindow,
) -> CandleSelectionResult:
    reference_utc = _to_utc(reference_at, "reference_at")
    windows = (
        {session_windows.trading_date: session_windows}
        if isinstance(session_windows, TradingSessionWindow)
        else session_windows
    )
    accepted: list[NormalizedSpotCandle] = []
    rejected = list(normalized.rejected)
    for index, candle in enumerate(normalized.accepted):
        if candle.candle_open_at > reference_utc:
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.FUTURE_CANDLE,
                    "Candle opens after the explicit reference time.",
                    candle.candle_open_at,
                )
            )
            continue
        if candle.received_at > reference_utc or (
            candle.source_timestamp is not None
            and candle.source_timestamp > reference_utc
        ):
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.FUTURE_DATA_TIMESTAMP,
                    "Candle receipt or source timestamp is after the explicit reference time.",
                    candle.candle_open_at,
                )
            )
            continue
        if candle.candle_close_at > reference_utc:
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.INCOMPLETE_CANDLE,
                    "Candle has not closed by the explicit reference time.",
                    candle.candle_open_at,
                )
            )
            continue
        local_date = candle.candle_open_at.astimezone(_IST).date()
        window = windows.get(local_date)
        if window is None or not _is_in_window(candle, window):
            rejected.append(
                CandleRejection(
                    index,
                    CandleRejectionCode.OUTSIDE_SESSION,
                    "Candle is outside a verified session window.",
                    candle.candle_open_at,
                )
            )
            continue
        accepted.append(candle)
    return CandleSelectionResult(
        accepted=tuple(sorted(accepted, key=lambda item: item.candle_open_at)),
        rejected=tuple(sorted(rejected, key=lambda item: item.record_index)),
        integrity_events=normalized.integrity_events,
    )


def expected_candle_openings(window: TradingSessionWindow) -> tuple[datetime, ...]:
    openings: list[datetime] = []
    current = window.open_at
    while current + _CANDLE_DURATION <= window.close_at:
        openings.append(current)
        current += _CANDLE_DURATION
    return tuple(openings)


def detect_candle_gaps(
    candles: Iterable[NormalizedSpotCandle],
    *,
    instrument: SpotInstrument,
    session_window: TradingSessionWindow,
    reference_at: datetime,
    requested_start_at: datetime | None = None,
    requested_end_at: datetime | None = None,
    conflicting_timestamps: Iterable[datetime] = (),
    out_of_order_timestamps: Iterable[datetime] = (),
) -> CandleGapReport:
    instrument = validate_spot_instrument(instrument)
    reference_utc = _to_utc(reference_at, "reference_at")
    request_start = (
        _to_utc(requested_start_at, "requested_start_at")
        if requested_start_at is not None
        else None
    )
    request_end = (
        _to_utc(requested_end_at, "requested_end_at")
        if requested_end_at is not None
        else None
    )
    if (request_start is None) != (request_end is None):
        raise ValueError("Both requested range endpoints must be supplied together.")
    if request_start is not None and request_end is not None and request_end < request_start:
        raise ValueError("requested_end_at must not precede requested_start_at.")

    expected = tuple(
        timestamp
        for timestamp in expected_candle_openings(session_window)
        if timestamp + _CANDLE_DURATION <= reference_utc
        and (request_start is None or timestamp >= request_start)
        and (request_end is None or timestamp <= request_end)
    )
    expected_set = set(expected)
    all_actual: dict[datetime, list[NormalizedSpotCandle]] = {}
    actual: dict[datetime, list[NormalizedSpotCandle]] = {}
    unexpected: set[datetime] = set()
    out_of_order: list[datetime] = [
        _to_utc(item, "out_of_order_timestamp") for item in out_of_order_timestamps
    ]
    previous: datetime | None = None
    for candle in candles:
        _require_same_spot(candle, instrument)
        timestamp = candle.candle_open_at
        if previous is not None and timestamp < previous:
            out_of_order.append(timestamp)
        previous = timestamp
        all_actual.setdefault(timestamp, []).append(candle)
        if timestamp not in expected_set or candle.candle_close_at > reference_utc:
            unexpected.add(timestamp)
            continue
        actual.setdefault(timestamp, []).append(candle)

    duplicates = {
        timestamp for timestamp, items in all_actual.items() if len(items) > 1
    }
    conflicting = {
        timestamp
        for timestamp, items in all_actual.items()
        if len({item.payload_fingerprint for item in items}) > 1
    }
    conflicting.update(_to_utc(item, "conflicting_timestamp") for item in conflicting_timestamps)
    missing = expected_set - actual.keys()

    if conflicting:
        status = CoverageStatus.CONFLICTING
    elif missing or unexpected or duplicates or out_of_order:
        status = CoverageStatus.INCOMPLETE
    else:
        status = CoverageStatus.COMPLETE
    return CandleGapReport(
        instrument_token=instrument.instrument_token,
        tradingsymbol=instrument.tradingsymbol,
        exchange=instrument.exchange,
        segment=instrument.segment,
        interval=SPOT_CANDLE_INTERVAL,
        trading_date=session_window.trading_date,
        expected_timestamps=expected,
        missing_timestamps=tuple(sorted(missing)),
        unexpected_timestamps=tuple(sorted(unexpected)),
        duplicate_timestamps=tuple(sorted(duplicates)),
        conflicting_timestamps=tuple(sorted(conflicting)),
        out_of_order_timestamps=tuple(sorted(set(out_of_order))),
        status=status,
    )


def require_complete_session_coverage(
    normalized: CandleNormalizationResult,
    selected: CandleSelectionResult,
    *,
    instrument: SpotInstrument,
    session_window: TradingSessionWindow,
    reference_at: datetime,
) -> None:
    if any(
        rejection.code is not CandleRejectionCode.INCOMPLETE_CANDLE
        for rejection in selected.rejected
    ):
        raise CandleEngineError("Spot candle coverage contains rejected data.")
    coverage = detect_candle_gaps(
        selected.accepted,
        instrument=instrument,
        session_window=session_window,
        reference_at=reference_at,
        conflicting_timestamps=normalized.conflicting_timestamps,
        out_of_order_timestamps=normalized.out_of_order_timestamps,
    )
    if coverage.status is not CoverageStatus.COMPLETE:
        raise CandleEngineError(
            f"Spot candle coverage is {coverage.status.value}; "
            f"{len(coverage.missing_timestamps)} completed candles are missing."
        )


def persist_normalized_candles(
    repository: SpotCandleRepository,
    candles: Iterable[NormalizedSpotCandle],
) -> tuple[int, int]:
    inserted = 0
    already_present = 0
    for candle in candles:
        if repository.persist_candle(candle.to_persistence_model()):
            inserted += 1
        else:
            already_present += 1
    return inserted, already_present


def recover_historical_spot_candles(
    repository: SpotCandleRepository,
    instrument: SpotInstrument,
    *,
    requested_start_at: datetime,
    requested_end_at: datetime,
    batches: Iterable[HistoricalCandleBatch | MarketDataError],
    session_windows: Sequence[TradingSessionWindow],
    reference_at: datetime,
    naive_timezone: tzinfo | None = None,
) -> RecoveryResult:
    try:
        instrument = validate_spot_instrument(instrument)
    except MarketDataMalformedError as exc:
        return RecoveryResult(
            RecoveryStatus.INVALID_INSTRUMENT, (), 0, 0, (), (), (str(exc),)
        )
    start_utc = _to_utc(requested_start_at, "requested_start_at")
    end_utc = _to_utc(requested_end_at, "requested_end_at")
    reference_utc = _to_utc(reference_at, "reference_at")
    if end_utc < start_utc:
        raise ValueError("requested_end_at must not precede requested_start_at.")
    windows = {window.trading_date: window for window in session_windows}
    if not windows:
        raise CandleEngineError("Historical recovery requires verified session windows.")
    if len(windows) != len(session_windows):
        raise CandleEngineError("Recovery session windows must have unique trading dates.")

    existing_rows = repository.spot_candles_between(
        instrument.instrument_token,
        start_at=start_utc,
        end_at=end_utc,
        limit=10_000,
    )
    if len(existing_rows) == 10_000:
        raise CandleEngineError("Recovery range exceeds the repository's bounded read limit.")
    merged: dict[datetime, NormalizedSpotCandle] = {
        row.candle_open_at.astimezone(timezone.utc): _from_persisted(row, instrument)
        for row in existing_rows
    }
    persisted_count = 0
    already_present_count = len(existing_rows)
    rejected: list[CandleRejection] = []
    events: list[CandleIntegrityEvent] = []
    conflicts: set[datetime] = set()
    deduplicated: set[datetime] = set()
    out_of_order: set[datetime] = set()
    errors: list[str] = []
    received_batch_count = 0
    downloaded: dict[datetime, NormalizedSpotCandle] = {}
    unavailable = False
    malformed_input = False

    try:
        input_batches = tuple(batches)
    except TypeError as exc:
        raise CandleEngineError("Recovery batches must be iterable.") from exc
    for batch in input_batches:
        if isinstance(batch, MarketDataUnavailableError):
            unavailable = True
            errors.append(str(batch))
            continue
        if isinstance(batch, (MarketDataStaleError, MarketDataMalformedError)):
            errors.append(str(batch))
            if isinstance(batch, MarketDataStaleError):
                unavailable = True
            else:
                malformed_input = True
            continue
        if isinstance(batch, MarketDataError):
            errors.append(str(batch))
            malformed_input = True
            continue
        if not isinstance(batch, HistoricalCandleBatch):
            errors.append("Recovery input contains an unsupported batch value.")
            malformed_input = True
            continue
        received_batch_count += 1
        if batch.instrument != instrument:
            return RecoveryResult(
                RecoveryStatus.INVALID_INSTRUMENT,
                (),
                persisted_count,
                already_present_count,
                tuple(rejected),
                tuple(events),
                ("Historical batch instrument does not match the requested NIFTY 50 spot instrument.",),
            )
        batch_start = batch.requested_start_at.astimezone(timezone.utc)
        batch_end = batch.requested_end_at.astimezone(timezone.utc)
        if batch_start < start_utc or batch_end > end_utc:
            errors.append("Historical batch range exceeds the requested recovery bounds.")
            malformed_input = True
            continue

        normalized = normalize_batch(batch, naive_timezone=naive_timezone)
        rejected.extend(normalized.rejected)
        events.extend(normalized.integrity_events)
        conflicts.update(normalized.conflicting_timestamps)
        deduplicated.update(normalized.deduplicated_timestamps)
        out_of_order.update(normalized.out_of_order_timestamps)
        selected = select_completed_candles(
            normalized,
            reference_at=reference_utc,
            session_windows=windows,
        )
        rejected.extend(
            item
            for item in selected.rejected
            if item not in normalized.rejected
        )

        for candle in selected.accepted:
            timestamp = candle.candle_open_at
            previous = downloaded.get(timestamp)
            if previous is not None:
                if previous.payload_fingerprint == candle.payload_fingerprint:
                    continue
                conflicts.add(timestamp)
                events.append(
                    CandleIntegrityEvent(
                        "CONFLICTING_RECOVERY_BATCHES",
                        timestamp,
                        (),
                        "Recovery batches supplied different payloads for one candle.",
                    )
                )
                continue
            persisted = merged.get(timestamp)
            if persisted is not None:
                if _same_persisted_payload(persisted, candle):
                    downloaded[timestamp] = candle
                    continue
                conflicts.add(timestamp)
                events.append(
                    CandleIntegrityEvent(
                        "CONFLICTING_PERSISTED_CANDLE",
                        timestamp,
                        (),
                        "Recovered payload differs from the verified persisted candle.",
                    )
                )
                continue
            try:
                inserted = repository.persist_candle(candle.to_persistence_model())
            except CandleConflictError:
                conflicts.add(timestamp)
                events.append(
                    CandleIntegrityEvent(
                        "CONCURRENT_PERSISTED_CANDLE_CONFLICT",
                        timestamp,
                        (),
                        "Repository contains a conflicting candle written during recovery.",
                    )
                )
                continue
            if inserted:
                persisted_count += 1
            merged[timestamp] = candle
            downloaded[timestamp] = candle

    reports: list[CandleGapReport] = []
    for window in sorted(session_windows, key=lambda item: item.trading_date):
        in_range = any(
            timestamp >= start_utc and timestamp <= end_utc
            for timestamp in expected_candle_openings(window)
        )
        if not in_range:
            continue
        report = detect_candle_gaps(
            merged.values(),
            instrument=instrument,
            session_window=window,
            reference_at=reference_utc,
            requested_start_at=start_utc,
            requested_end_at=end_utc,
            conflicting_timestamps=conflicts,
            out_of_order_timestamps=out_of_order,
        )
        reports.append(report)

    if any(report.status is CoverageStatus.CONFLICTING for report in reports) or conflicts:
        status = RecoveryStatus.CONFLICTING
    elif (
        reports
        and all(report.status is CoverageStatus.COMPLETE for report in reports)
        and not out_of_order
    ):
        status = RecoveryStatus.COMPLETE
    elif (
        not downloaded
        and not existing_rows
        and not malformed_input
        and (
            unavailable
            or received_batch_count == 0
            or all(
                not batch.candles
                for batch in input_batches
                if isinstance(batch, HistoricalCandleBatch)
            )
        )
    ):
        status = RecoveryStatus.UNAVAILABLE
    else:
        status = RecoveryStatus.PARTIAL
    return RecoveryResult(
        status=status,
        reports=tuple(reports),
        persisted_count=persisted_count,
        already_present_count=already_present_count,
        rejected=tuple(rejected),
        integrity_events=tuple(events),
        errors=tuple(errors),
        deduplicated_timestamps=tuple(sorted(deduplicated)),
        out_of_order_timestamps=tuple(sorted(out_of_order)),
    )


def _record_timestamp(
    value: object,
    field: str,
    *,
    naive_timezone: tzinfo | None = None,
) -> datetime:
    if value is None:
        code = (
            CandleRejectionCode.MISSING_TIMESTAMP
            if field == "timestamp"
            else CandleRejectionCode.INVALID_SOURCE_TIMESTAMP
        )
        raise _RecordFailure(code, f"{field} is required.")
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
            )
        except ValueError as exc:
            raise _RecordFailure(
                CandleRejectionCode.INVALID_TIMESTAMP, f"{field} is not a valid ISO-8601 timestamp."
            ) from exc
    else:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_TIMESTAMP, f"{field} must be a datetime or ISO-8601 string."
        )
    try:
        offset = parsed.utcoffset()
    except (OverflowError, TypeError, ValueError) as exc:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_TIMESTAMP, f"{field} has an invalid timezone."
        ) from exc
    if parsed.tzinfo is None or offset is None:
        raise _RecordFailure(
            CandleRejectionCode.NAIVE_TIMESTAMP,
            f"{field} is naive; Mission 04 requires timezone-aware timestamps.",
        )
    try:
        offset = parsed.utcoffset()
    except (OverflowError, TypeError, ValueError) as exc:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_TIMESTAMP, f"{field} has an invalid timezone."
        ) from exc
    if offset is None:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_TIMESTAMP, f"{field} has an invalid timezone."
        )
    return parsed.astimezone(_IST)


def _parse_api_timestamp(value: object, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
            )
        except ValueError as exc:
            raise _RecordFailure(
                CandleRejectionCode.INVALID_TIMESTAMP,
                f"{field} is not a valid ISO-8601 timestamp.",
            ) from exc
    else:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_TIMESTAMP,
            f"{field} must be a datetime or ISO-8601 string.",
        )
    try:
        offset = parsed.utcoffset()
    except (OverflowError, TypeError, ValueError) as exc:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_TIMESTAMP,
            f"{field} has an invalid timezone.",
        ) from exc
    if parsed.tzinfo is None or offset is None:
        raise _RecordFailure(
            CandleRejectionCode.NAIVE_TIMESTAMP,
            f"{field} is naive; Mission 04 requires timezone-aware timestamps.",
        )
    return parsed


def _identity_mismatch(raw: Mapping[str, object], instrument: SpotInstrument) -> str | None:
    expected = {
        "instrument_token": instrument.instrument_token,
        "tradingsymbol": instrument.tradingsymbol,
        "exchange": instrument.exchange,
        "segment": instrument.segment,
        "instrument_type": instrument.instrument_type,
        "underlying_identity": instrument.underlying_identity,
    }
    for field, value in expected.items():
        if field not in raw:
            continue
        observed = raw[field]
        if field == "instrument_token":
            matches = (
                isinstance(observed, int)
                and not isinstance(observed, bool)
                and observed == value
            )
        elif isinstance(observed, str):
            matches = " ".join(observed.strip().upper().split()) == value
        else:
            matches = False
        if not matches:
            return f"Record {field} does not match the validated NIFTY 50 spot instrument."
    return None


def _number(
    raw: Mapping[str, object], field: str, *, positive: bool = False
) -> float:
    if field not in raw or raw[field] is None:
        raise _RecordFailure(
            CandleRejectionCode.MISSING_OHLC_FIELD, f"Required field {field} is missing."
        )
    try:
        value = _coerce_number(raw[field], field, allow_zero=not positive)
    except _RecordFailure as exc:
        raise _RecordFailure(CandleRejectionCode.INVALID_PRICE, str(exc)) from exc
    if positive and value <= 0:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_PRICE, f"{field} must be positive."
        )
    return value


def _coerce_number(value: object, field: str, *, allow_zero: bool) -> float:
    if isinstance(value, bool):
        raise _RecordFailure(CandleRejectionCode.INVALID_VOLUME, f"{field} must be numeric.")
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _RecordFailure(
            CandleRejectionCode.INVALID_VOLUME, f"{field} must be numeric."
        ) from exc
    if not math.isfinite(converted) or (converted < 0 if allow_zero else converted <= 0):
        raise _RecordFailure(
            CandleRejectionCode.INVALID_VOLUME,
            f"{field} must be finite and {'non-negative' if allow_zero else 'positive'}.",
        )
    return converted


def _validate_ohlc(open_price: float, high: float, low: float, close: float) -> None:
    values = (open_price, high, low, close)
    if any(not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("OHLC values must be finite and positive.")
    if high < open_price or high < close or low > open_price or low > close or high < low:
        raise ValueError("OHLC relationship is invalid.")


def _fingerprint_candle(
    *,
    instrument: SpotInstrument,
    interval: str,
    candle_open_at: datetime,
    source_timestamp: datetime | None,
    api_timestamp: datetime | None,
    open_price: float,
    high_price: float,
    low_price: float,
    close_price: float,
    volume: float | None,
    data_source: str,
) -> str:
    payload = {
        "instrument_token": instrument.instrument_token,
        "tradingsymbol": instrument.tradingsymbol,
        "exchange": instrument.exchange,
        "segment": instrument.segment,
        "instrument_type": instrument.instrument_type,
        "interval": interval,
        "candle_open_at": utc_iso(candle_open_at),
        "candle_close_at": utc_iso(candle_open_at + _CANDLE_DURATION),
        "open": open_price,
        "high": high_price,
        "low": low_price,
        "close": close_price,
        "volume": volume,
        "source_timestamp": utc_iso(source_timestamp) if source_timestamp else None,
        "api_timestamp": api_timestamp.isoformat() if api_timestamp else None,
        "data_source": data_source,
    }
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _to_utc(value: datetime, field: str) -> datetime:
    require_aware(value, field)
    return value.astimezone(timezone.utc)


def _is_in_window(candle: NormalizedSpotCandle, window: TradingSessionWindow) -> bool:
    return (
        candle.candle_open_at >= window.open_at
        and candle.candle_close_at <= window.close_at
        and candle.candle_open_at.astimezone(_IST).date() == window.trading_date
    )


def _require_same_spot(candle: NormalizedSpotCandle, instrument: SpotInstrument) -> None:
    if (
        candle.instrument_token != instrument.instrument_token
        or candle.tradingsymbol != instrument.tradingsymbol
        or candle.exchange != instrument.exchange
        or candle.segment != instrument.segment
        or candle.instrument_type != instrument.instrument_type
        or candle.underlying_identity != instrument.underlying_identity
        or candle.interval != SPOT_CANDLE_INTERVAL
    ):
        raise CandleEngineError("Candle identity does not match the validated NIFTY 50 spot instrument.")


def _from_persisted(row: SpotCandle, instrument: SpotInstrument) -> NormalizedSpotCandle:
    if row.instrument_token != instrument.instrument_token:
        raise CandleEngineError("Persisted candle token does not match the requested spot instrument.")
    payload_fingerprint = _fingerprint_candle(
        instrument=instrument,
        interval=row.interval,
        candle_open_at=row.candle_open_at.astimezone(timezone.utc),
        source_timestamp=None,
        api_timestamp=row.api_timestamp,
        open_price=row.open,
        high_price=row.high,
        low_price=row.low,
        close_price=row.close,
        volume=row.volume,
        data_source=row.source,
    )
    return NormalizedSpotCandle(
        instrument_token=row.instrument_token,
        tradingsymbol=instrument.tradingsymbol,
        exchange=instrument.exchange,
        segment=instrument.segment,
        instrument_type=instrument.instrument_type,
        underlying_identity=instrument.underlying_identity,
        interval=row.interval,
        candle_open_at=row.candle_open_at.astimezone(timezone.utc),
        candle_close_at=row.candle_open_at.astimezone(timezone.utc) + _CANDLE_DURATION,
        open=row.open,
        high=row.high,
        low=row.low,
        close=row.close,
        volume=row.volume,
        source_timestamp=None,
        received_at=row.received_at.astimezone(timezone.utc),
        data_source=row.source,
        payload_fingerprint=payload_fingerprint,
        api_timestamp=row.api_timestamp,
    )


def _same_persisted_payload(
    persisted: NormalizedSpotCandle, recovered: NormalizedSpotCandle
) -> bool:
    return (
        persisted.instrument_token == recovered.instrument_token
        and persisted.interval == recovered.interval
        and persisted.candle_open_at == recovered.candle_open_at
        and persisted.open == recovered.open
        and persisted.high == recovered.high
        and persisted.low == recovered.low
        and persisted.close == recovered.close
        and persisted.volume == recovered.volume
    )


def _require_source(value: str, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string.")
