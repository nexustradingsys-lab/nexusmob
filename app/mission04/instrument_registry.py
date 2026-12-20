"""Pure resolvers over caller-supplied Kite instrument-master records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from types import MappingProxyType
import unicodedata
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from app.mission04.futures_contract_schedule import (
    select_futures_contract_for_time,
)

_IST = ZoneInfo("Asia/Kolkata")
_SPOT_SYMBOL = "NIFTY 50"
_SPOT_EXCHANGE = "NSE"
_SPOT_SEGMENT = "INDICES"
_SPOT_TYPE = "EQ"
_SPOT_TOKEN = 256265
_FUTURES_EXCHANGE = "NFO"
_FUTURES_SEGMENT = "NFO-FUT"
_FUTURES_TYPE = "FUT"
_NIFTY_UNDERLYING = "NIFTY"
_MONTHLY_CYCLE = "MONTHLY"


class RegistryResolutionError(ValueError):
    """Raised when supplied instrument-master data cannot be trusted for selection."""


@dataclass(frozen=True)
class MasterFreshnessPolicy:
    max_age: timedelta

    def __post_init__(self) -> None:
        if not isinstance(self.max_age, timedelta) or self.max_age <= timedelta(0):
            raise ValueError("max_age must be a positive timedelta.")


@dataclass(frozen=True)
class SpotInstrument:
    exchange: str
    segment: str
    instrument_type: str
    tradingsymbol: str
    instrument_token: int
    underlying_identity: str


@dataclass(frozen=True)
class FuturesInstrument:
    exchange: str
    segment: str
    instrument_type: str
    tradingsymbol: str
    instrument_token: int
    underlying_identity: str
    expiry: date
    lot_size: int
    contract_cycle: str


@dataclass(frozen=True)
class RegistryMetadata:
    master_fetched_at: datetime
    master_fingerprint: str
    selection_date: date
    selection_reason: str


@dataclass(frozen=True)
class SelectedContract:
    exchange: str
    segment: str
    instrument_type: str
    tradingsymbol: str
    instrument_token: int
    underlying_identity: str
    expiry: date
    lot_size: int
    contract_cycle: str
    master_fetched_at: datetime
    master_fingerprint: str
    selection_date: date
    selection_reason: str


@dataclass(frozen=True)
class ResolvedInstrumentRegistry:
    spot: SpotInstrument
    futures: SelectedContract
    metadata: RegistryMetadata


@dataclass(frozen=True)
class _PreparedMaster:
    rows: tuple[Mapping[str, object], ...]
    fetched_at: datetime
    fingerprint: str


@dataclass(frozen=True)
class PreparedRegistryMaster:
    """Validated immutable master and indexes, built once per refresh."""

    _master: _PreparedMaster
    spot: SpotInstrument
    by_token: Mapping[int, Mapping[str, object]]
    by_symbol: Mapping[str, tuple[Mapping[str, object], ...]]

    @property
    def records(self) -> tuple[Mapping[str, object], ...]:
        return self._master.rows

    @property
    def fetched_at(self) -> datetime:
        return self._master.fetched_at


def prepare_registry_master(
    master_records: Iterable[Mapping[str, object]],
    *,
    master_fetched_at: datetime,
) -> PreparedRegistryMaster:
    if not isinstance(master_fetched_at, datetime) or not _is_aware(master_fetched_at):
        raise RegistryResolutionError("master_fetched_at must be supplied and timezone-aware")
    prepared = _validate_master_records(master_records, master_fetched_at)
    rows = tuple(_freeze_mapping(row) for row in prepared.rows)
    frozen = _PreparedMaster(rows, prepared.fetched_at, prepared.fingerprint)
    spot = _resolve_spot(rows)
    by_token = {int(row["instrument_token"]): row for row in rows}
    by_symbol: dict[str, list[Mapping[str, object]]] = {}
    for row in rows:
        by_symbol.setdefault(str(row["tradingsymbol"]), []).append(row)
    return PreparedRegistryMaster(
        frozen,
        spot,
        MappingProxyType(by_token),
        MappingProxyType({key: tuple(value) for key, value in by_symbol.items()}),
    )


def resolve_prepared_registry(
    prepared: PreparedRegistryMaster,
    *,
    trading_at: datetime,
    reference_at: datetime,
    freshness_policy: MasterFreshnessPolicy,
) -> ResolvedInstrumentRegistry:
    if not isinstance(prepared, PreparedRegistryMaster):
        raise RegistryResolutionError("a prepared instrument master is required")
    _check_master_freshness(prepared._master.fetched_at, reference_at, freshness_policy)
    trading_date = _trading_date(trading_at)
    futures = _select_contract(prepared._master, trading_at, prepared.by_symbol)
    return ResolvedInstrumentRegistry(
        prepared.spot,
        futures,
        RegistryMetadata(
            master_fetched_at=prepared._master.fetched_at,
            master_fingerprint=prepared._master.fingerprint,
            selection_date=trading_date,
            selection_reason=futures.selection_reason,
        ),
    )


def _freeze_value(value: object) -> object:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _freeze_mapping(row: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType({key: _freeze_value(value) for key, value in row.items()})


def resolve_spot_instrument(
    master_records: Iterable[Mapping[str, object]],
    *,
    master_fetched_at: datetime | None,
    reference_at: datetime,
    freshness_policy: MasterFreshnessPolicy,
) -> SpotInstrument:
    prepared = _prepare_master(
        master_records, master_fetched_at, reference_at, freshness_policy
    )
    return _resolve_spot(prepared.rows)


def select_monthly_futures_contract(
    master_records: Iterable[Mapping[str, object]],
    *,
    trading_at: datetime,
    master_fetched_at: datetime | None,
    reference_at: datetime,
    freshness_policy: MasterFreshnessPolicy,
) -> SelectedContract:
    prepared = _prepare_master(
        master_records, master_fetched_at, reference_at, freshness_policy
    )
    return _select_contract(prepared, trading_at)


def resolve_instrument_registry(
    master_records: Iterable[Mapping[str, object]],
    *,
    trading_at: datetime,
    master_fetched_at: datetime | None,
    reference_at: datetime,
    freshness_policy: MasterFreshnessPolicy,
) -> ResolvedInstrumentRegistry:
    prepared = _prepare_master(
        master_records, master_fetched_at, reference_at, freshness_policy
    )
    trading_date = _trading_date(trading_at)
    spot = _resolve_spot(prepared.rows)
    futures = _select_contract(prepared, trading_at)
    metadata = RegistryMetadata(
        master_fetched_at=prepared.fetched_at,
        master_fingerprint=prepared.fingerprint,
        selection_date=trading_date,
        selection_reason=futures.selection_reason,
    )
    return ResolvedInstrumentRegistry(spot, futures, metadata)


def _prepare_master(
    master_records: Iterable[Mapping[str, object]],
    master_fetched_at: datetime | None,
    reference_at: datetime,
    freshness_policy: MasterFreshnessPolicy,
) -> _PreparedMaster:
    _check_master_freshness(master_fetched_at, reference_at, freshness_policy)
    assert master_fetched_at is not None
    return _validate_master_records(master_records, master_fetched_at)


def _validate_master_records(
    master_records: Iterable[Mapping[str, object]],
    master_fetched_at: datetime,
) -> _PreparedMaster:
    try:
        rows = tuple(master_records)
    except TypeError as exc:
        raise RegistryResolutionError("instrument master must be an iterable of records") from exc
    if not rows:
        raise RegistryResolutionError("instrument master is empty")

    tokens: set[int] = set()
    canonical_rows: list[Mapping[str, object]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise RegistryResolutionError(f"instrument master row {index} is not an object")
        for field in ("exchange", "segment", "instrument_type", "tradingsymbol"):
            if not isinstance(row.get(field), str) or not str(row[field]).strip():
                raise RegistryResolutionError(
                    f"instrument master row {index} has an invalid {field}"
                )
        token = _positive_integer(row.get("instrument_token"), f"row {index} instrument_token")
        if token in tokens:
            raise RegistryResolutionError(f"instrument master has duplicate token {token}")
        tokens.add(token)
        canonical_rows.append(row)

    fingerprint = _fingerprint(canonical_rows)
    return _PreparedMaster(rows, master_fetched_at, fingerprint)


def _check_master_freshness(
    master_fetched_at: datetime | None,
    reference_at: datetime,
    freshness_policy: MasterFreshnessPolicy,
) -> None:
    if not isinstance(freshness_policy, MasterFreshnessPolicy):
        raise RegistryResolutionError("an explicit master freshness policy is required")
    if not isinstance(master_fetched_at, datetime) or not _is_aware(master_fetched_at):
        raise RegistryResolutionError("master_fetched_at must be supplied and timezone-aware")
    if not isinstance(reference_at, datetime) or not _is_aware(reference_at):
        raise RegistryResolutionError("reference_at must be timezone-aware")
    fetched_utc = master_fetched_at.astimezone(timezone.utc)
    reference_utc = reference_at.astimezone(timezone.utc)
    age = reference_utc - fetched_utc
    if age < timedelta(0):
        raise RegistryResolutionError("instrument master timestamp is in the future")
    if age > freshness_policy.max_age:
        raise RegistryResolutionError("instrument master is stale")


def _resolve_spot(rows: tuple[Mapping[str, object], ...]) -> SpotInstrument:
    candidates = [
        row
        for row in rows
        if _normalize(row["tradingsymbol"]) == _normalize(_SPOT_SYMBOL)
        and _normalize(row["exchange"]) == _SPOT_EXCHANGE
        and _normalize(row["segment"]) == _SPOT_SEGMENT
        and _normalize(row["instrument_type"]) == _SPOT_TYPE
        and row.get("instrument_token") == _SPOT_TOKEN
    ]
    if not candidates:
        raise RegistryResolutionError(
            "no valid NIFTY 50 spot instrument (expected NSE/INDICES/EQ, exact NIFTY 50 symbol, and token 256265)"
        )
    if len(candidates) != 1:
        raise RegistryResolutionError(
            f"ambiguous NIFTY 50 spot instrument: {len(candidates)} valid candidates"
        )
    row = candidates[0]
    return SpotInstrument(
        exchange=_SPOT_EXCHANGE,
        segment=_SPOT_SEGMENT,
        instrument_type=_SPOT_TYPE,
        tradingsymbol=_SPOT_SYMBOL,
        instrument_token=_positive_integer(row.get("instrument_token"), "spot instrument_token"),
        underlying_identity=_SPOT_SYMBOL,
    )


def _select_contract(
    prepared: _PreparedMaster,
    trading_at: datetime,
    by_symbol: Mapping[str, tuple[Mapping[str, object], ...]] | None = None,
) -> SelectedContract:
    try:
        selection = select_futures_contract_for_time(trading_at)
    except (TypeError, ValueError) as exc:
        raise RegistryResolutionError(str(exc)) from exc

    matches = (
        by_symbol.get(selection.tradingsymbol, ())
        if by_symbol is not None
        else tuple(row for row in prepared.rows if row.get("tradingsymbol") == selection.tradingsymbol)
    )
    if not matches:
        raise RegistryResolutionError(
            f"selected futures symbol {selection.tradingsymbol} is absent from the instrument master"
        )
    if len(matches) != 1:
        raise RegistryResolutionError(
            f"selected futures symbol {selection.tradingsymbol} is ambiguous in the instrument master"
        )
    row = matches[0]
    if (
        _normalize(row["exchange"]) != _FUTURES_EXCHANGE
        or _normalize(row["segment"]) != _FUTURES_SEGMENT
        or _normalize(row["instrument_type"]) != _FUTURES_TYPE
    ):
        raise RegistryResolutionError(
            f"selected futures symbol {selection.tradingsymbol} has invalid NFO futures identity"
        )

    expiry = _parse_expiry(row.get("expiry"), "selected futures expiry")
    if (expiry.year, expiry.month) != selection.contract_month:
        raise RegistryResolutionError(
            f"selected futures symbol {selection.tradingsymbol} has an expiry outside its mapped month"
        )
    if expiry < selection.trading_date:
        raise RegistryResolutionError(
            f"selected futures symbol {selection.tradingsymbol} is expired"
        )
    lot_size = _positive_integer(row.get("lot_size"), "selected futures lot_size")
    _positive_decimal(row.get("tick_size"), "selected futures tick_size")
    token = _positive_integer(row.get("instrument_token"), "selected futures instrument_token")

    return SelectedContract(
        exchange=_FUTURES_EXCHANGE,
        segment=_FUTURES_SEGMENT,
        instrument_type=_FUTURES_TYPE,
        tradingsymbol=selection.tradingsymbol,
        instrument_token=token,
        underlying_identity=_NIFTY_UNDERLYING,
        expiry=expiry,
        lot_size=lot_size,
        contract_cycle=_MONTHLY_CYCLE,
        master_fetched_at=prepared.fetched_at,
        master_fingerprint=prepared.fingerprint,
        selection_date=selection.trading_date,
        selection_reason=selection.selection_reason,
    )


def _trading_date(trading_at: datetime) -> date:
    if not isinstance(trading_at, datetime) or not _is_aware(trading_at):
        raise RegistryResolutionError("trading_at must be timezone-aware")
    return trading_at.astimezone(_IST).date()


def _parse_expiry(value: object, field: str) -> date:
    if isinstance(value, datetime):
        raise RegistryResolutionError(f"{field} must be a date, not a datetime")
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise RegistryResolutionError(f"{field} must be an ISO-8601 date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise RegistryResolutionError(f"{field} must be an ISO-8601 date") from exc
    if parsed.isoformat() != value:
        raise RegistryResolutionError(f"{field} must use YYYY-MM-DD format")
    return parsed


def _positive_integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RegistryResolutionError(f"{field} must be a positive integer")
    return value


def _positive_decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool):
        raise RegistryResolutionError(f"{field} must be a finite positive decimal")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise RegistryResolutionError(
            f"{field} must be a finite positive decimal"
        ) from exc
    if not parsed.is_finite() or parsed <= 0:
        raise RegistryResolutionError(f"{field} must be a finite positive decimal")
    return parsed


def _normalize(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value).strip().upper()
    return " ".join(normalized.split())


def _fingerprint(rows: list[Mapping[str, object]]) -> str:
    try:
        normalized = [_json_safe(row) for row in rows]
        encoded_rows = sorted(
            json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            for row in normalized
        )
    except (TypeError, ValueError) as exc:
        raise RegistryResolutionError(
            f"instrument master contains a non-serializable value: {exc}"
        ) from exc
    return hashlib.sha256("\n".join(encoded_rows).encode("utf-8")).hexdigest()


def _json_safe(value: object) -> object:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("record keys must be strings")
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"unsupported value type {type(value).__name__}")


def _is_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None
