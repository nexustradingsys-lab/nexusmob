"""Pure resolvers over caller-supplied, canonicalized instrument-master records.

The shared Kite field names follow the repository's market-data code. Futures
records additionally require explicit ``underlying`` and ``contract_cycle``
metadata; the latter must be supplied by an audited normalizer, not inferred
from a symbol prefix.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import unicodedata
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")
_SPOT_SYMBOL = "NIFTY 50"
_SPOT_EXCHANGE = "NSE"
_SPOT_SEGMENT = "INDICES"
_SPOT_TYPE = "EQ"
_FUTURES_EXCHANGE = "NFO"
_FUTURES_SEGMENT = "NFO-FUT"
_FUTURES_TYPE = "FUT"
_NIFTY_UNDERLYING = "NIFTY"
_MONTHLY_CYCLE = "MONTHLY"
_WEEKLY_CYCLE = "WEEKLY"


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
        if _normalize(row["instrument_type"]) == _FUTURES_TYPE:
            _validate_futures_master_row(row, index)
        canonical_rows.append(row)

    fingerprint = _fingerprint(canonical_rows)
    return _PreparedMaster(rows, master_fetched_at, fingerprint)


def _validate_futures_master_row(row: Mapping[str, object], index: int) -> None:
    underlying = row.get("underlying")
    if not isinstance(underlying, str) or not underlying.strip():
        raise RegistryResolutionError(
            f"futures row {index} is missing canonical underlying metadata"
        )
    cycle = _normalize(row.get("contract_cycle"))
    if cycle not in {_MONTHLY_CYCLE, _WEEKLY_CYCLE}:
        raise RegistryResolutionError(
            f"futures row {index} must identify MONTHLY or WEEKLY contract_cycle"
        )
    _parse_expiry(row.get("expiry"), f"futures row {index} expiry")
    _positive_integer(row.get("lot_size"), f"futures row {index} lot_size")


def _resolve_spot(rows: tuple[Mapping[str, object], ...]) -> SpotInstrument:
    candidates = [
        row
        for row in rows
        if _normalize(row["tradingsymbol"]) == _normalize(_SPOT_SYMBOL)
        and _normalize(row["exchange"]) == _SPOT_EXCHANGE
        and _normalize(row["segment"]) == _SPOT_SEGMENT
        and _normalize(row["instrument_type"]) == _SPOT_TYPE
    ]
    if not candidates:
        raise RegistryResolutionError(
            "no valid NIFTY 50 spot instrument (expected NSE/INDICES/EQ and exact NIFTY 50 symbol)"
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


def _select_contract(prepared: _PreparedMaster, trading_at: datetime) -> SelectedContract:
    selection_date = _trading_date(trading_at)
    candidates: list[FuturesInstrument] = []
    for index, row in enumerate(prepared.rows):
        if (
            _normalize(row["exchange"]) != _FUTURES_EXCHANGE
            or _normalize(row["segment"]) != _FUTURES_SEGMENT
            or _normalize(row["instrument_type"]) != _FUTURES_TYPE
            or _normalize(row.get("underlying")) != _NIFTY_UNDERLYING
            or _normalize(row.get("contract_cycle")) != _MONTHLY_CYCLE
        ):
            continue
        candidates.append(
            FuturesInstrument(
                exchange=_FUTURES_EXCHANGE,
                segment=_FUTURES_SEGMENT,
                instrument_type=_FUTURES_TYPE,
                tradingsymbol=str(row["tradingsymbol"]).strip(),
                instrument_token=_positive_integer(
                    row.get("instrument_token"), f"futures row {index} instrument_token"
                ),
                underlying_identity=_NIFTY_UNDERLYING,
                expiry=_parse_expiry(row.get("expiry"), f"futures row {index} expiry"),
                lot_size=_positive_integer(
                    row.get("lot_size"), f"futures row {index} lot_size"
                ),
                contract_cycle=_MONTHLY_CYCLE,
            )
        )

    if not candidates:
        raise RegistryResolutionError(
            "no NFO/NFO-FUT NIFTY monthly futures candidates in the supplied master"
        )
    _reject_ambiguous_contracts(candidates)

    preferred_month = _preferred_month(selection_date)
    eligible = [
        candidate
        for candidate in candidates
        if candidate.expiry >= selection_date
        and _month_index(candidate.expiry) >= _month_index(preferred_month)
    ]
    if not eligible:
        raise RegistryResolutionError(
            f"no unexpired monthly NIFTY futures contract on or after preferred month "
            f"{preferred_month:%Y-%m}"
        )
    selected = min(eligible, key=lambda candidate: candidate.expiry)
    reason = (
        "PREFERRED_MONTH"
        if (selected.expiry.year, selected.expiry.month)
        == (preferred_month.year, preferred_month.month)
        else "NEXT_VALID_MONTH_FALLBACK"
    )
    return SelectedContract(
        exchange=selected.exchange,
        segment=selected.segment,
        instrument_type=selected.instrument_type,
        tradingsymbol=selected.tradingsymbol,
        instrument_token=selected.instrument_token,
        underlying_identity=selected.underlying_identity,
        expiry=selected.expiry,
        lot_size=selected.lot_size,
        contract_cycle=selected.contract_cycle,
        master_fetched_at=prepared.fetched_at,
        master_fingerprint=prepared.fingerprint,
        selection_date=selection_date,
        selection_reason=reason,
    )


def _reject_ambiguous_contracts(candidates: list[FuturesInstrument]) -> None:
    seen_months: set[tuple[int, int]] = set()
    seen_symbols: set[str] = set()
    for candidate in candidates:
        month = (candidate.expiry.year, candidate.expiry.month)
        symbol = _normalize(candidate.tradingsymbol)
        if month in seen_months:
            raise RegistryResolutionError(
                f"duplicate or ambiguous NIFTY monthly futures contracts for {month[0]:04d}-{month[1]:02d}"
            )
        if symbol in seen_symbols:
            raise RegistryResolutionError(
                f"duplicate NIFTY monthly futures tradingsymbol {candidate.tradingsymbol}"
            )
        seen_months.add(month)
        seen_symbols.add(symbol)


def _preferred_month(trading_date: date) -> date:
    if trading_date.day <= 23:
        return trading_date.replace(day=1)
    year = trading_date.year + (1 if trading_date.month == 12 else 0)
    month = 1 if trading_date.month == 12 else trading_date.month + 1
    return date(year, month, 1)


def _month_index(value: date) -> int:
    return value.year * 12 + value.month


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
