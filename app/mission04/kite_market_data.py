from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import math
from pathlib import Path
from types import MappingProxyType
from typing import Protocol
from uuid import uuid4
import time
from zoneinfo import ZoneInfo

from kiteconnect.exceptions import KiteException, TokenException

from app.auth.zerodha import KiteAuthenticationError
from app.mission04.contract_metadata import (
    ContractMetadataError,
    ContractMetadataStaleError,
    load_contract_metadata,
)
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
from app.mission04.request_limiter import SharedQuoteLimiter


_IST = ZoneInfo("Asia/Kolkata")
_SPOT_SYMBOL = "NIFTY 50"
_MAX_RAW_CANDLE_SAMPLE_SIZE = 32


class CandleTimestampSemantics(str, Enum):
    UNVERIFIED = "UNVERIFIED"
    CANDLE_OPEN = "CANDLE_OPEN"


class _KiteReadOnlyClientView:
    """Expose only the Kite data methods used by Mission 04."""

    def __init__(self, client: object) -> None:
        self.__client = client

    def historical_data(self, instrument_token, from_date, to_date, interval):
        return self.__client.historical_data(
            instrument_token, from_date, to_date, interval
        )

    def quote(self, instrument_key):
        return self.__client.quote(instrument_key)


class KiteAuthSession(Protocol):
    def create_kite_client(self, *, verify_profile: bool = False) -> object: ...


@dataclass(frozen=True)
class ContractMetadataSnapshot:
    records: tuple[Mapping[str, object], ...]
    fetched_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.fetched_at, "fetched_at")
        if (
            not isinstance(self.records, tuple)
            or len(self.records) != 2
            or any(not isinstance(row, Mapping) for row in self.records)
        ):
            raise ValueError("Contract metadata must contain spot and selected futures records.")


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
    master_freshness: MasterFreshnessPolicy
    execution: PaperExecutionPolicy
    candle_timestamp_semantics: CandleTimestampSemantics = (
        CandleTimestampSemantics.CANDLE_OPEN
    )
    naive_timestamp_timezone: None = None

    def __post_init__(self) -> None:
        if self.expected_spot_instrument_type != "EQ":
            raise ValueError(
                "The existing Mission 04 candle and registry contracts accept "
                "NIFTY 50 spot instrument_type EQ only; confirm actual Kite identity "
                "before changing this policy."
            )
        if not isinstance(self.master_freshness, MasterFreshnessPolicy):
            raise TypeError("An explicit master freshness policy is required.")
        if not isinstance(self.execution, PaperExecutionPolicy):
            raise TypeError("The centralized PaperExecutionPolicy is required.")
        if self.candle_timestamp_semantics is not CandleTimestampSemantics.CANDLE_OPEN:
            raise ValueError("Mission 04 only accepts verified candle-open timestamps.")
        if self.naive_timestamp_timezone is not None:
            raise ValueError("Naive Kite timestamps are rejected; no timezone fallback is allowed.")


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
        deadline_at: float | None = None,
        contract_metadata_path: Path,
        quote_limiter: SharedQuoteLimiter | None = None,
    ) -> None:
        if policy is None:
            raise ValueError("Trading market-data operations require an explicit policy.")
        if not isinstance(contract_metadata_path, Path):
            raise TypeError("A contract metadata path is required.")
        self._auth_session = auth_session
        self._clock = clock
        self._policy = policy
        self._deadline_at = deadline_at
        self._contract_metadata_path = contract_metadata_path
        self._quote_limiter = quote_limiter
        self._client: _KiteReadOnlyClientView | None = None
        self._authenticated = False
        self._session_epoch: str | None = None
        self._metadata: ContractMetadataSnapshot | None = None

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
            self._metadata = None
            self._authenticated = False
            self._session_epoch = None
            return AuthenticationStatus(False, None, None)

        self._ensure_before_deadline()
        if not self._authenticated or self._session_epoch is None:
            self._session_epoch = str(uuid4())
        self._client = _KiteReadOnlyClientView(client)
        self._authenticated = True
        return AuthenticationStatus(True, reference_at, self._session_epoch)

    def fetch_contract_metadata(self, reference_at: datetime) -> ContractMetadataSnapshot:
        require_aware(reference_at, "reference_at")
        self._ensure_before_deadline()
        self._metadata = None
        if self._client is None or not self._authenticated:
            raise KiteAuthenticationError(
                "Kite market-data access requires a profile-verified session."
            )
        try:
            selected = load_contract_metadata(
                self._contract_metadata_path,
                trading_at=reference_at,
                reference_at=reference_at,
                max_age=self.policy.master_freshness.max_age,
            )
        except ContractMetadataStaleError as exc:
            raise MarketDataStaleError(str(exc)) from exc
        except ContractMetadataError as exc:
            raise MarketDataMalformedError(str(exc)) from exc
        key = f"NFO:{selected.symbol}"
        response = self._call("quote", key)
        if not isinstance(response, Mapping) or set(response) != {key}:
            raise MarketDataMalformedError(
                "Kite quote response is missing or ambiguous for the selected futures symbol."
            )
        payload = response[key]
        token = payload.get("instrument_token") if isinstance(payload, Mapping) else None
        if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
            raise MarketDataMalformedError(
                "Kite quote did not provide a valid selected futures token."
            )
        spot = MappingProxyType({
            "exchange": "NSE", "segment": "INDICES", "instrument_type": "EQ",
            "tradingsymbol": _SPOT_SYMBOL, "instrument_token": 256265,
        })
        future = MappingProxyType({
            "exchange": "NFO", "segment": "NFO-FUT", "instrument_type": "FUT",
            "tradingsymbol": selected.symbol, "instrument_token": token,
            "expiry": selected.expiry, "lot_size": selected.lot_size,
            "tick_size": str(selected.tick_size),
        })
        snapshot = ContractMetadataSnapshot(
            records=(spot, future), fetched_at=selected.verified_at
        )
        self._assert_fresh_snapshot(snapshot, self._now())
        self._metadata = snapshot
        return snapshot

    def fetch_historical_spot_candles(
        self,
        instrument: SpotInstrument,
        *,
        start_at: datetime,
        end_at: datetime,
        interval: str = SPOT_CANDLE_INTERVAL,
    ) -> HistoricalCandleBatch:
        instrument = validate_spot_instrument(instrument)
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
                field=f"Kite historical candle {index} date",
            )
            normalized_rows.append(
                {
                    "timestamp": parsed_timestamp,
                    "api_timestamp": parsed_timestamp,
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
    ) -> tuple[ContractMetadataSnapshot, Sequence[Mapping[str, object]]]:
        if interval != SPOT_CANDLE_INTERVAL:
            raise MarketDataMalformedError(
                f"Mission 04 only accepts {SPOT_CANDLE_INTERVAL} candles."
            )
        require_aware(start_at, "start_at")
        require_aware(end_at, "end_at")
        if end_at < start_at:
            raise MarketDataMalformedError("Candle request end precedes its start.")
        if end_at - start_at > timedelta(days=17):
            raise MarketDataMalformedError(
                "Candle request exceeds the fixed 16-day history safety bound."
            )
        master = self._require_fresh_metadata(reference_at=self._now())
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
        master = self._require_fresh_metadata(reference_at=self._now())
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
            max_age=self.policy.execution.quote_max_age,
            clock_skew=self.policy.execution.quote_clock_skew,
        )

    def fetch_futures_quote(self, instrument: SelectedFuturesContract) -> FuturesQuote:
        if not isinstance(instrument, SelectedFuturesContract):
            raise FuturesQuoteMalformedError(
                "Futures CMP requires the persisted selected NIFTY futures contract."
            )
        try:
            reference_at = self._now()
            master = self._require_fresh_metadata(reference_at=reference_at)
            row = self._match_futures_record(instrument, master)
            tick_size = _positive_decimal(row.get("tick_size"), "selected futures tick_size")
            key = f"{instrument.exchange}:{instrument.tradingsymbol}"
            quote_payload = self._quote_payload(key, instrument.instrument_token)
            last_price = _positive_decimal(
                quote_payload.get("last_price"), "futures last_price"
            )
            result = FuturesQuote(
                instrument=instrument,
                last_price=last_price,
                tick_size=tick_size,
                source_timestamp=_quote_source_timestamp(quote_payload),
                received_at=self._now(),
                source="kite-connect-readonly",
            )
            return require_fresh_futures_quote(
                result,
                expected_instrument=instrument,
                reference_at=result.received_at,
                max_age=self.policy.execution.quote_max_age,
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

    def _resolve_spot(self, *, reference_at: datetime) -> SpotInstrument:
        master = self._metadata
        if master is None:
            raise MarketDataUnavailableError("Verified contract metadata is required.")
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
        if (
            (
                identity is not None
                and _normalize(identity) != _SPOT_SYMBOL
            )
            or instrument.exchange != "NSE"
            or instrument.tradingsymbol != _SPOT_SYMBOL
            or instrument.instrument_token != 256265
        ):
            raise MarketDataMalformedError(
                "Kite NIFTY 50 spot identity does not match NSE:NIFTY 50 token 256265."
            )
        return instrument

    def _match_futures_record(
        self,
        instrument: SelectedFuturesContract,
        master: ContractMetadataSnapshot,
    ) -> Mapping[str, object]:
        self._assert_fresh_snapshot(master, self._now())
        row = self._row_for_token(instrument.instrument_token, master)
        identity_matches = (
            _normalize(row.get("exchange")) == instrument.exchange
            and _normalize(row.get("segment")) == instrument.segment
            and _normalize(row.get("instrument_type")) == instrument.instrument_type
            and row.get("tradingsymbol") == instrument.tradingsymbol
            and _parse_master_expiry(row.get("expiry")) == instrument.expiry
            and row.get("lot_size") == instrument.lot_size
        )
        if not identity_matches:
            raise FuturesQuoteMalformedError(
                "Current contract metadata does not verify the persisted futures identity."
            )
        return row

    def _row_for_token(
        self, token: int, master: ContractMetadataSnapshot
    ) -> Mapping[str, object]:
        rows = [
            row
            for row in master.records
            if row.get("instrument_token") == token
        ]
        if len(rows) != 1:
            raise MarketDataMalformedError(
                "Contract metadata has a missing or ambiguous instrument token."
            )
        return rows[0]

    def _quote_payload(
        self, key: str, expected_token: int
    ) -> Mapping[str, object]:
        response = self._call("quote", key)
        if not isinstance(response, Mapping) or set(response) != {key}:
            raise MarketDataMalformedError(
                "Kite quote response is missing or ambiguous for the requested instrument."
            )
        payload = response[key]
        if not isinstance(payload, Mapping):
            raise MarketDataMalformedError("Kite quote payload is not a mapping.")
        response_token = payload.get("instrument_token")
        if (
            isinstance(response_token, bool)
            or not isinstance(response_token, int)
            or response_token != expected_token
        ):
            raise MarketDataMalformedError(
                "Kite quote instrument token does not match the selected instrument."
            )
        return payload

    def _require_fresh_metadata(
        self, *, reference_at: datetime
    ) -> ContractMetadataSnapshot:
        master = self._metadata
        if master is None:
            raise MarketDataUnavailableError("No verified contract metadata is loaded.")
        self._assert_fresh_snapshot(master, reference_at)
        return master

    def _assert_fresh_snapshot(
        self, master: ContractMetadataSnapshot, reference_at: datetime
    ) -> None:
        require_aware(reference_at, "reference_at")
        age = reference_at.astimezone(timezone.utc) - master.fetched_at.astimezone(
            timezone.utc
        )
        max_age = self.policy.master_freshness.max_age
        if age < timedelta(0) or (max_age is not None and age > max_age):
            raise MarketDataStaleError("Contract metadata is future-dated or stale.")
        expiry = _parse_master_expiry(master.records[1].get("expiry"))
        if expiry is None or expiry < reference_at.astimezone(_IST).date():
            raise MarketDataStaleError("Selected futures contract metadata has expired.")

    def _call(self, method: str, *args):
        self._ensure_before_deadline()
        client = self._client
        if client is None or not self._authenticated:
            raise KiteAuthenticationError(
                "Kite market-data access requires a profile-verified session."
            )
        def operation():
            self._ensure_before_deadline()
            return getattr(client, method)(*args)

        try:
            result = (
                self._quote_limiter.call(operation)
                if method == "quote" and self._quote_limiter is not None
                else operation()
            )
        except TokenException:
            self._client = None
            self._metadata = None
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
    for field in ("timestamp", "exchange_timestamp", "last_trade_time"):
        value = payload.get(field)
        if value is None:
            continue
        if field == "timestamp":
            try:
                parsed = (
                    value
                    if isinstance(value, datetime)
                    else datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if isinstance(value, str)
                    else None
                )
            except ValueError:
                continue
            if parsed is not None:
                # Kite REST quote timestamps were cross-checked against UTC WebSocket ticks.
                return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=_IST)
        try:
            return _parse_timestamp(value, field=field)
        except MarketDataMalformedError:
            continue
    return None


def _parse_timestamp(
    value: object, *, field: str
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
        raise MarketDataMalformedError(f"{field} is naive without a verified timezone.")
    return parsed


def _parse_master_expiry(value: object) -> date | None:
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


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
