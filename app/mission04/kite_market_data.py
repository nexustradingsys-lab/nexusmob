from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from enum import Enum
import hashlib
import json
import math
from typing import Protocol
from uuid import uuid4
import time
from zoneinfo import ZoneInfo

from kiteconnect.exceptions import KiteException, TokenException

from app.auth.zerodha import KiteAuthenticationError
from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    SpotInstrument,
    resolve_spot_instrument,
)
from app.mission04.market_data import (
    HistoricalCandleBatch,
    MarketDataMalformedError,
    MarketDataStaleError,
    MarketDataUnavailableError,
    SPOT_CANDLE_INTERVAL,
    SpotQuote,
    require_fresh_quote,
    validate_spot_instrument,
)
from app.mission04.models import SelectedFuturesContract, require_aware
from app.mission04.paper_execution import (
    FuturesQuote,
    FuturesQuoteError,
    FuturesQuoteMalformedError,
    FuturesQuoteStaleError,
    FuturesQuoteUnavailableError,
    PaperExecutionPolicy,
    require_fresh_futures_quote,
)


_IST = ZoneInfo("Asia/Kolkata")
_SPOT_SYMBOL = "NIFTY 50"
_MAX_RAW_CANDLE_SAMPLE_SIZE = 32


class CandleTimestampSemantics(str, Enum):
    UNVERIFIED = "UNVERIFIED"
    CANDLE_OPEN = "CANDLE_OPEN"


class FuturesMetadataResolver(Protocol):
    def __call__(
        self, record: Mapping[str, object]
    ) -> Mapping[str, object] | None: ...


class _KiteReadOnlyClientView:
    """Expose only the Kite data methods used by Mission 04."""

    def __init__(self, client: object) -> None:
        self.__client = client

    def instruments(self):
        return self.__client.instruments()

    def historical_data(self, instrument_token, from_date, to_date, interval):
        return self.__client.historical_data(
            instrument_token, from_date, to_date, interval
        )

    def ltp(self, instrument_key):
        return self.__client.ltp(instrument_key)


class KiteAuthSession(Protocol):
    def create_kite_client(self, *, verify_profile: bool = False) -> object: ...


@dataclass(frozen=True)
class KiteInstrumentMasterSnapshot:
    records: tuple[Mapping[str, object], ...]
    fetched_at: datetime
    master_fingerprint: str
    source_fingerprint: str
    source: str = "kite-instruments"

    def __post_init__(self) -> None:
        require_aware(self.fetched_at, "fetched_at")
        if not self.records:
            raise ValueError("Instrument master snapshot cannot be empty.")
        if not self.master_fingerprint or not self.source_fingerprint:
            raise ValueError("Instrument master fingerprints are required.")


@dataclass(frozen=True)
class RawKiteInstrumentMasterSnapshot:
    records: tuple[Mapping[str, object], ...]
    fetched_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.fetched_at, "fetched_at")
        if not isinstance(self.records, tuple):
            raise TypeError("Raw instrument-master records must be supplied as a tuple.")


@dataclass(frozen=True)
class RawHistoricalCandleSample:
    instrument: SpotInstrument
    fetched_at: datetime
    candles: tuple[Mapping[str, object], ...]

    def __post_init__(self) -> None:
        require_aware(self.fetched_at, "fetched_at")


@dataclass(frozen=True)
class KiteMarketDataPolicy:
    expected_spot_instrument_type: str
    candle_timestamp_semantics: CandleTimestampSemantics
    naive_timestamp_timezone: tzinfo | None
    master_freshness: MasterFreshnessPolicy
    execution: PaperExecutionPolicy
    spot_quote_max_age: timedelta
    maximum_history_range: timedelta

    def __post_init__(self) -> None:
        if self.expected_spot_instrument_type != "EQ":
            raise ValueError(
                "The existing Mission 04 candle and registry contracts accept "
                "NIFTY 50 spot instrument_type EQ only; confirm actual Kite identity "
                "before changing this policy."
            )
        if not isinstance(self.candle_timestamp_semantics, CandleTimestampSemantics):
            raise TypeError("An explicit candle timestamp semantics value is required.")
        if not isinstance(self.master_freshness, MasterFreshnessPolicy):
            raise TypeError("An explicit master freshness policy is required.")
        if not isinstance(self.execution, PaperExecutionPolicy):
            raise TypeError("The centralized PaperExecutionPolicy is required.")
        if (
            not isinstance(self.spot_quote_max_age, timedelta)
            or self.spot_quote_max_age <= timedelta(0)
        ):
            raise ValueError("spot_quote_max_age must be positive.")
        if (
            not isinstance(self.maximum_history_range, timedelta)
            or self.maximum_history_range <= timedelta(0)
        ):
            raise ValueError("maximum_history_range must be positive.")


class KiteReadOnlyMarketDataAdapter:
    """Dependency-injected Kite market-data adapter with no order interface.

    Identity classification and timestamp interpretation are explicit inputs.
    No client is created until ``verify`` is explicitly called.
    """

    def __init__(
        self,
        auth_session: KiteAuthSession,
        *,
        clock: Callable[[], datetime],
        policy: KiteMarketDataPolicy | None = None,
        diagnostic_only: bool = False,
        futures_metadata_resolver: FuturesMetadataResolver | None = None,
        deadline_at: float | None = None,
    ) -> None:
        if not isinstance(diagnostic_only, bool):
            raise TypeError("diagnostic_only must be a bool.")
        if diagnostic_only and policy is not None:
            raise ValueError("A diagnostic-only adapter cannot accept trading policy.")
        if not diagnostic_only and policy is None:
            raise ValueError("Trading market-data operations require an explicit policy.")
        self._auth_session = auth_session
        self._clock = clock
        self._policy = policy
        self._diagnostic_only = diagnostic_only
        self._futures_metadata_resolver = futures_metadata_resolver
        self._deadline_at = deadline_at
        self._client: _KiteReadOnlyClientView | None = None
        self._authenticated = False
        self._session_epoch: str | None = None
        self._master: KiteInstrumentMasterSnapshot | None = None

    @classmethod
    def for_instrument_master_diagnostic(
        cls,
        auth_session: KiteAuthSession,
        *,
        clock: Callable[[], datetime],
        deadline_at: float | None = None,
    ) -> KiteReadOnlyMarketDataAdapter:
        return cls(
            auth_session,
            clock=clock,
            diagnostic_only=True,
            deadline_at=deadline_at,
        )

    @property
    def policy(self) -> KiteMarketDataPolicy:
        policy = self._policy
        if policy is None:
            raise MarketDataMalformedError(
                "Trading market-data policy is unavailable in diagnostic-only mode."
            )
        return policy

    def verify(self, reference_at: datetime):
        from app.mission04.worker import AuthenticationStatus

        require_aware(reference_at, "reference_at")
        self._ensure_before_deadline()
        try:
            client = self._auth_session.create_kite_client(verify_profile=True)
        except KiteAuthenticationError:
            self._client = None
            self._master = None
            self._authenticated = False
            self._session_epoch = None
            return AuthenticationStatus(False, None, None)

        self._ensure_before_deadline()
        if not self._authenticated or self._session_epoch is None:
            self._session_epoch = str(uuid4())
        self._client = _KiteReadOnlyClientView(client)
        self._authenticated = True
        return AuthenticationStatus(True, reference_at, self._session_epoch)

    def fetch_master(self, reference_at: datetime) -> KiteInstrumentMasterSnapshot:
        if self._diagnostic_only:
            raise MarketDataMalformedError(
                "Canonical trading master access is unavailable in diagnostic-only mode."
            )
        require_aware(reference_at, "reference_at")
        response = self._call("instruments")
        if not isinstance(response, Sequence) or isinstance(response, (str, bytes)):
            raise MarketDataMalformedError(
                "Kite instruments response must be a sequence of instrument records."
            )
        if not response:
            raise MarketDataUnavailableError("Kite returned an empty instrument master.")

        source_rows: list[Mapping[str, object]] = []
        canonical_rows: list[Mapping[str, object]] = []
        for index, record in enumerate(response):
            if not isinstance(record, Mapping):
                raise MarketDataMalformedError(
                    f"Kite instrument record {index} is not a mapping."
                )
            source_rows.append(record)
            canonical_rows.append(self._canonical_master_record(record, index))

        fetched_at = self._now()
        source_fingerprint = _fingerprint(source_rows)
        master_fingerprint = _fingerprint(canonical_rows)
        snapshot = KiteInstrumentMasterSnapshot(
            records=tuple(canonical_rows),
            fetched_at=fetched_at,
            master_fingerprint=master_fingerprint,
            source_fingerprint=source_fingerprint,
        )
        self._master = snapshot
        try:
            self._resolve_spot(reference_at=fetched_at)
        except (MarketDataMalformedError, MarketDataStaleError):
            self._master = None
            raise
        return snapshot

    def fetch_raw_instrument_master_for_diagnostic(
        self, reference_at: datetime
    ) -> RawKiteInstrumentMasterSnapshot:
        """Read raw rows for the sanitized diagnostic, not trading selection."""
        if not self._diagnostic_only:
            raise MarketDataMalformedError(
                "Raw instrument-master reads require a diagnostic-only adapter."
            )
        require_aware(reference_at, "reference_at")
        response = self._call("instruments")
        if not isinstance(response, Sequence) or isinstance(response, (str, bytes)):
            raise MarketDataMalformedError(
                "Kite instruments response must be a sequence of instrument records."
            )
        if not response:
            raise MarketDataUnavailableError("Kite returned an empty instrument master.")

        records: list[Mapping[str, object]] = []
        for index, record in enumerate(response):
            if not isinstance(record, Mapping):
                raise MarketDataMalformedError(
                    f"Kite instrument record {index} is not a mapping."
                )
            records.append(record)
        return RawKiteInstrumentMasterSnapshot(
            records=tuple(records),
            fetched_at=self._now(),
        )

    def fetch_historical_spot_candles(
        self,
        instrument: SpotInstrument,
        *,
        start_at: datetime,
        end_at: datetime,
        interval: str = SPOT_CANDLE_INTERVAL,
    ) -> HistoricalCandleBatch:
        instrument = validate_spot_instrument(instrument)
        if self.policy.candle_timestamp_semantics is not CandleTimestampSemantics.CANDLE_OPEN:
            raise MarketDataMalformedError(
                "Kite candle timestamp semantics are unverified; refusing to pass "
                "timestamps into strategy calculations."
            )
        master, rows = self._historical_spot_rows(
            instrument,
            start_at=start_at,
            end_at=end_at,
            interval=interval,
        )
        normalized_rows: list[Mapping[str, object]] = []
        for index, row in enumerate(rows):
            timestamp = row.get("date")
            parsed_timestamp = _parse_timestamp(
                timestamp,
                naive_timezone=self.policy.naive_timestamp_timezone,
                field=f"Kite historical candle {index} date",
            )
            normalized_rows.append(
                {
                    "timestamp": parsed_timestamp,
                    "open": row["open"],
                    "high": row["high"],
                    "low": row["low"],
                    "close": row["close"],
                    "volume": row.get("volume"),
                    "interval": SPOT_CANDLE_INTERVAL,
                }
            )

        fetched_at = self._now()
        self._assert_fresh_snapshot(master, fetched_at)
        return HistoricalCandleBatch(
            instrument=instrument,
            interval=SPOT_CANDLE_INTERVAL,
            requested_start_at=start_at,
            requested_end_at=end_at,
            fetched_at=fetched_at,
            source="kite-connect-readonly",
            candles=tuple(normalized_rows),
        )

    def inspect_historical_spot_candles(
        self,
        instrument: SpotInstrument,
        *,
        start_at: datetime,
        end_at: datetime,
        interval: str = SPOT_CANDLE_INTERVAL,
    ) -> RawHistoricalCandleSample:
        instrument = validate_spot_instrument(instrument)
        master, rows = self._historical_spot_rows(
            instrument,
            start_at=start_at,
            end_at=end_at,
            interval=interval,
        )
        inspected_rows: list[Mapping[str, object]] = []
        for index, row in enumerate(rows):
            timestamp = row.get("date")
            if not isinstance(timestamp, (datetime, str)):
                raise MarketDataMalformedError(
                    f"Kite historical candle {index} has an unsupported date field."
                )
            required = ("open", "high", "low", "close")
            if any(field not in row for field in required):
                raise MarketDataMalformedError(
                    f"Kite historical candle {index} is missing OHLC fields."
                )
            inspected_rows.append(
                {
                    "date": timestamp,
                    "open": row["open"],
                    "high": row["high"],
                    "low": row["low"],
                    "close": row["close"],
                    "volume": row.get("volume"),
                }
            )
            if len(inspected_rows) > _MAX_RAW_CANDLE_SAMPLE_SIZE:
                raise MarketDataMalformedError(
                    "Kite raw candle sample exceeds the diagnostic size limit."
                )

        fetched_at = self._now()
        self._assert_fresh_snapshot(master, fetched_at)
        return RawHistoricalCandleSample(
            instrument=instrument,
            fetched_at=fetched_at,
            candles=tuple(inspected_rows),
        )

    def _historical_spot_rows(
        self,
        instrument: SpotInstrument,
        *,
        start_at: datetime,
        end_at: datetime,
        interval: str,
    ) -> tuple[KiteInstrumentMasterSnapshot, Sequence[Mapping[str, object]]]:
        if interval != SPOT_CANDLE_INTERVAL:
            raise MarketDataMalformedError(
                f"Mission 04 only accepts {SPOT_CANDLE_INTERVAL} candles."
            )
        require_aware(start_at, "start_at")
        require_aware(end_at, "end_at")
        if end_at < start_at:
            raise MarketDataMalformedError("Candle request end precedes its start.")
        if end_at - start_at > self.policy.maximum_history_range:
            raise MarketDataMalformedError("Candle request exceeds the configured history bound.")
        master = self._require_fresh_master(reference_at=self._now())
        resolved_spot = self._resolve_spot(reference_at=self._now())
        if instrument != resolved_spot:
            raise MarketDataMalformedError(
                "Historical candles may only be requested for the resolved NIFTY 50 spot."
            )

        rows = self._call(
            "historical_data",
            instrument.instrument_token,
            start_at.astimezone(_IST).replace(tzinfo=None),
            end_at.astimezone(_IST).replace(tzinfo=None),
            SPOT_CANDLE_INTERVAL,
        )
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise MarketDataMalformedError("Kite historical response is not a candle sequence.")
        validated_rows: list[Mapping[str, object]] = []
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                raise MarketDataMalformedError(
                    f"Kite historical candle {index} is not a mapping."
                )
            if row.get("date") is None:
                raise MarketDataMalformedError(
                    f"Kite historical candle {index} has no date field."
                )
            required = ("open", "high", "low", "close")
            if any(field not in row for field in required):
                raise MarketDataMalformedError(
                    f"Kite historical candle {index} is missing OHLC fields."
                )
            validated_rows.append(row)
        return master, validated_rows

    def fetch_latest_spot_quote(self, instrument: SpotInstrument) -> SpotQuote:
        instrument = validate_spot_instrument(instrument)
        master = self._require_fresh_master(reference_at=self._now())
        resolved_spot = self._resolve_spot(reference_at=self._now())
        if instrument != resolved_spot:
            raise MarketDataMalformedError(
                "Spot quote identity does not match the verified NIFTY 50 instrument."
            )
        key = f"{instrument.exchange}:{instrument.tradingsymbol}"
        quote = self._quote_payload(key, instrument.instrument_token)
        last_price = _positive_float(quote.get("last_price"), "spot last_price")
        received_at = self._now()
        result = SpotQuote(
            instrument=instrument,
            last_price=last_price,
            source_timestamp=_quote_source_timestamp(quote),
            received_at=received_at,
            source="kite-connect-readonly",
        )
        self._assert_fresh_snapshot(master, received_at)
        return require_fresh_quote(
            result,
            reference_at=received_at,
            max_age=self.policy.spot_quote_max_age,
        )

    def fetch_futures_quote(self, instrument: SelectedFuturesContract) -> FuturesQuote:
        if not isinstance(instrument, SelectedFuturesContract):
            raise FuturesQuoteMalformedError(
                "Futures CMP requires the persisted selected NIFTY futures contract."
            )
        try:
            reference_at = self._now()
            master = self._require_fresh_master(reference_at=reference_at)
            row = self._match_futures_record(instrument, master)
            tick_size = _positive_decimal(
                row.get("tick_size"), "selected futures tick_size"
            )
            if tick_size != self.policy.execution.price_tick:
                raise FuturesQuoteMalformedError(
                    "Selected futures tick size does not match the centralized quote policy."
                )
            key = f"{instrument.exchange}:{instrument.tradingsymbol}"
            quote_payload = self._quote_payload(key, instrument.instrument_token)
            last_price = _positive_decimal(
                quote_payload.get("last_price"), "futures last_price"
            )
            result = FuturesQuote(
                instrument=instrument,
                last_price=last_price,
                source_timestamp=_quote_source_timestamp(quote_payload),
                received_at=self._now(),
                source="kite-connect-readonly",
            )
            return require_fresh_futures_quote(
                result,
                expected_instrument=instrument,
                reference_at=result.received_at,
                max_age=self.policy.execution.futures_quote_max_age,
                clock_skew=self.policy.execution.quote_clock_skew,
            )
        except KiteAuthenticationError:
            raise FuturesQuoteUnavailableError(
                "Kite authentication expired before the futures quote was available."
            ) from None
        except FuturesQuoteError:
            raise
        except MarketDataUnavailableError as exc:
            raise FuturesQuoteUnavailableError(
                "Kite futures quote is unavailable."
            ) from exc
        except MarketDataStaleError as exc:
            raise FuturesQuoteStaleError(str(exc)) from exc
        except MarketDataMalformedError as exc:
            raise FuturesQuoteMalformedError(str(exc)) from exc
        except ValueError as exc:
            raise FuturesQuoteMalformedError(
                "Kite futures quote validation failed."
            ) from exc

    def _canonical_master_record(
        self, record: Mapping[str, object], index: int
    ) -> Mapping[str, object]:
        required = (
            "exchange",
            "segment",
            "instrument_type",
            "tradingsymbol",
            "instrument_token",
        )
        if any(
            not isinstance(record.get(field), str) or not record[field].strip()
            for field in required[:-1]
        ):
            raise MarketDataMalformedError(
                f"Kite instrument record {index} is missing required identity fields."
            )
        token = record.get("instrument_token")
        if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
            raise MarketDataMalformedError(
                f"Kite instrument record {index} has an invalid instrument_token."
            )

        canonical = dict(record)
        if _normalize(record.get("instrument_type")) == "FUT":
            metadata = None
            if self._futures_metadata_resolver is not None:
                metadata = self._futures_metadata_resolver(record)
                if metadata is not None and not isinstance(metadata, Mapping):
                    raise MarketDataMalformedError(
                        f"Futures metadata resolver returned an invalid record at row {index}."
                    )
            for field in ("underlying", "contract_cycle"):
                resolved = metadata.get(field) if metadata is not None else None
                existing = canonical.get(field)
                if existing is not None and resolved is not None and (
                    _normalize(existing) != _normalize(resolved)
                ):
                    raise MarketDataMalformedError(
                        f"Futures metadata conflicts with Kite field {field} at row {index}."
                    )
                if existing is None and resolved is not None:
                    canonical[field] = resolved
            if not isinstance(canonical.get("underlying"), str) or not isinstance(
                canonical.get("contract_cycle"), str
            ):
                raise MarketDataMalformedError(
                    "Kite futures records lack explicit underlying and MONTHLY/WEEKLY "
                    "metadata; no symbol-prefix inference is permitted."
                )
            if _normalize(canonical["contract_cycle"]) not in {"MONTHLY", "WEEKLY"}:
                raise MarketDataMalformedError(
                    f"Kite futures record {index} has an unsupported contract cycle."
                )
            _positive_decimal(canonical.get("tick_size"), f"row {index} tick_size")
        return canonical

    def _resolve_spot(self, *, reference_at: datetime) -> SpotInstrument:
        master = self._master
        if master is None:
            raise MarketDataUnavailableError("A verified Kite instrument master is required.")
        self._assert_fresh_snapshot(master, reference_at)
        try:
            instrument = resolve_spot_instrument(
                master.records,
                master_fetched_at=master.fetched_at,
                reference_at=reference_at,
                freshness_policy=self.policy.master_freshness,
            )
        except ValueError as exc:
            raise MarketDataMalformedError(
                str(exc)
            ) from exc
        row = self._row_for_token(instrument.instrument_token, master)
        identity = row.get("name") or row.get("underlying")
        if _normalize(identity) != _SPOT_SYMBOL:
            raise MarketDataMalformedError(
                "Kite NIFTY 50 spot name/underlying metadata is missing or ambiguous."
            )
        return instrument

    def _match_futures_record(
        self,
        instrument: SelectedFuturesContract,
        master: KiteInstrumentMasterSnapshot,
    ) -> Mapping[str, object]:
        self._assert_fresh_snapshot(master, self._now())
        row = self._row_for_token(instrument.instrument_token, master)
        identity_matches = (
            row.get("exchange") == instrument.exchange
            and row.get("segment") == instrument.segment
            and row.get("instrument_type") == instrument.instrument_type
            and row.get("tradingsymbol") == instrument.tradingsymbol
            and row.get("underlying") == instrument.underlying
            and row.get("expiry") == instrument.expiry
            and row.get("lot_size") == instrument.lot_size
            and row.get("contract_cycle") == "MONTHLY"
        )
        if not identity_matches:
            raise FuturesQuoteMalformedError(
                "The current Kite master does not verify the persisted futures contract identity."
            )
        return row

    def _row_for_token(
        self, token: int, master: KiteInstrumentMasterSnapshot
    ) -> Mapping[str, object]:
        rows = [
            row
            for row in master.records
            if row.get("instrument_token") == token
        ]
        if len(rows) != 1:
            raise MarketDataMalformedError(
                "Kite master has a missing or ambiguous instrument token."
            )
        return rows[0]

    def _quote_payload(
        self, key: str, expected_token: int
    ) -> Mapping[str, object]:
        response = self._call("ltp", key)
        if not isinstance(response, Mapping) or set(response) != {key}:
            raise MarketDataMalformedError(
                "Kite quote response is missing or ambiguous for the requested instrument."
            )
        payload = response[key]
        if not isinstance(payload, Mapping):
            raise MarketDataMalformedError("Kite quote payload is not a mapping.")
        response_token = payload.get("instrument_token")
        if response_token is not None and response_token != expected_token:
            raise MarketDataMalformedError(
                "Kite quote instrument token does not match the selected instrument."
            )
        return payload

    def _require_fresh_master(
        self, *, reference_at: datetime
    ) -> KiteInstrumentMasterSnapshot:
        master = self._master
        if master is None:
            raise MarketDataUnavailableError("No verified Kite instrument master is loaded.")
        self._assert_fresh_snapshot(master, reference_at)
        return master

    def _assert_fresh_snapshot(
        self, master: KiteInstrumentMasterSnapshot, reference_at: datetime
    ) -> None:
        require_aware(reference_at, "reference_at")
        age = reference_at.astimezone(timezone.utc) - master.fetched_at.astimezone(
            timezone.utc
        )
        if age < timedelta(0) or age > self.policy.master_freshness.max_age:
            raise MarketDataStaleError("Kite instrument master is future-dated or stale.")

    def _call(self, method: str, *args):
        self._ensure_before_deadline()
        client = self._client
        if client is None or not self._authenticated:
            raise KiteAuthenticationError(
                "Kite market-data access requires a profile-verified session."
            )
        try:
            result = getattr(client, method)(*args)
        except TokenException:
            self._client = None
            self._master = None
            self._authenticated = False
            self._session_epoch = None
            raise KiteAuthenticationError(
                "Kite session expired; profile verification is required."
            ) from None
        except KiteException:
            raise MarketDataUnavailableError(
                "Kite read-only market-data request failed."
            ) from None
        self._ensure_before_deadline()
        return result

    def _ensure_before_deadline(self) -> None:
        if self._deadline_at is not None and time.monotonic() >= self._deadline_at:
            raise MarketDataUnavailableError(
                "Mission 04 diagnostic deadline exceeded."
            )

    def _now(self) -> datetime:
        value = self._clock()
        require_aware(value, "clock")
        return value


def _quote_source_timestamp(payload: Mapping[str, object]) -> datetime | None:
    for field in ("exchange_timestamp", "last_trade_time", "timestamp"):
        value = payload.get(field)
        if value is None:
            continue
        try:
            return _parse_timestamp(value, naive_timezone=None, field=field)
        except MarketDataMalformedError:
            continue
    return None


def _parse_timestamp(
    value: object, *, naive_timezone: tzinfo | None, field: str
) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise MarketDataMalformedError(f"{field} is not a valid ISO timestamp.") from exc
    else:
        raise MarketDataMalformedError(f"{field} has an unsupported timestamp type.")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        if naive_timezone is None:
            raise MarketDataMalformedError(f"{field} is naive without an explicit timezone.")
        parsed = parsed.replace(tzinfo=naive_timezone)
    return parsed.astimezone(timezone.utc)


def _positive_float(value: object, field: str) -> float:
    if isinstance(value, bool):
        raise MarketDataMalformedError(f"{field} must be finite and positive.")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MarketDataMalformedError(f"{field} must be numeric.") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise MarketDataMalformedError(f"{field} must be finite and positive.")
    return parsed


def _positive_decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool):
        raise MarketDataMalformedError(f"{field} must be finite and positive.")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise MarketDataMalformedError(f"{field} must be numeric.") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise MarketDataMalformedError(f"{field} must be finite and positive.")
    return parsed


def _normalize(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.strip().upper().split())


def _fingerprint(records: Sequence[Mapping[str, object]]) -> str:
    encoded = []
    for row in records:
        try:
            serialized = json.dumps(
                row,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
                default=_json_default,
            )
        except (TypeError, ValueError) as exc:
            raise MarketDataMalformedError(
                "Instrument master contains a non-serializable value."
            ) from exc
        encoded.append(serialized)
    return hashlib.sha256("\n".join(sorted(encoded)).encode("utf-8")).hexdigest()


def _json_default(value: object) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Unsupported instrument-master value {type(value).__name__}.")
