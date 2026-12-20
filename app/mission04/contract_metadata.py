from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
from typing import Mapping

from app.mission04.futures_contract_schedule import (
    FUTURES_SYMBOLS_BY_MONTH,
    select_futures_contract_for_time,
)


_MAX_FILE_BYTES = 16_384


class ContractMetadataError(ValueError):
    pass


class ContractMetadataStaleError(ContractMetadataError):
    pass


@dataclass(frozen=True)
class ContractMetadata:
    symbol: str
    expiry: date
    lot_size: int
    tick_size: Decimal
    verified_at: datetime
    source: str


def load_contract_metadata(
    path: Path, *, trading_at: datetime, reference_at: datetime, max_age: timedelta | None
) -> ContractMetadata:
    if max_age is not None and (
        not isinstance(max_age, timedelta) or max_age <= timedelta(0)
    ):
        raise ContractMetadataError("Contract metadata freshness limit must be positive.")
    if not isinstance(reference_at, datetime) or reference_at.tzinfo is None or reference_at.utcoffset() is None:
        raise ContractMetadataError("Contract metadata reference time must be timezone-aware.")
    try:
        with path.open("rb") as metadata_file:
            content = metadata_file.read(_MAX_FILE_BYTES + 1)
        if len(content) > _MAX_FILE_BYTES:
            raise ContractMetadataError("Contract metadata file exceeds its size limit.")
        raw = json.loads(content, object_pairs_hook=_unique_object)
    except ContractMetadataError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractMetadataError("Contract metadata file is unavailable or malformed.") from exc
    if (
        not isinstance(raw, Mapping)
        or type(raw.get("schema_version")) is not int
        or raw["schema_version"] != 1
    ):
        raise ContractMetadataError("Contract metadata schema is invalid.")
    source = raw.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ContractMetadataError("Contract metadata verification source is required.")
    timestamp = raw.get("verified_at")
    try:
        verified_at = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else None
    except ValueError as exc:
        raise ContractMetadataError("Contract metadata verification time is invalid.") from exc
    if verified_at is None or verified_at.tzinfo is None or verified_at.utcoffset() is None:
        raise ContractMetadataError("Contract metadata verification time must be timezone-aware.")
    age = reference_at.astimezone(timezone.utc) - verified_at.astimezone(timezone.utc)
    if age < timedelta(0) or (max_age is not None and age > max_age):
        raise ContractMetadataStaleError("Contract metadata is future-dated or stale.")

    contracts = raw.get("contracts")
    if not isinstance(contracts, list) or not 1 <= len(contracts) <= len(FUTURES_SYMBOLS_BY_MONTH):
        raise ContractMetadataError("Contract metadata must contain a bounded approved contract list.")
    try:
        selection = select_futures_contract_for_time(trading_at)
    except (TypeError, ValueError) as exc:
        raise ContractMetadataError(str(exc)) from exc
    seen: set[str] = set()
    selected: ContractMetadata | None = None
    approved = set(FUTURES_SYMBOLS_BY_MONTH.values())
    for row in contracts:
        if not isinstance(row, Mapping):
            raise ContractMetadataError("Contract metadata entry must be an object.")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or symbol not in approved or symbol in seen:
            raise ContractMetadataError("Contract metadata contains an unapproved or duplicate symbol.")
        seen.add(symbol)
        if (
            row.get("exchange") != "NFO"
            or row.get("segment") != "NFO-FUT"
            or row.get("instrument_type") != "FUT"
        ):
            raise ContractMetadataError("Contract metadata has an invalid futures identity.")
        try:
            expiry = date.fromisoformat(row["expiry"]) if isinstance(row.get("expiry"), str) else None
            tick = Decimal(str(row.get("tick_size")))
        except (ValueError, InvalidOperation) as exc:
            raise ContractMetadataError("Contract expiry or tick size is invalid.") from exc
        lot_size = row.get("lot_size")
        month = next(key for key, value in FUTURES_SYMBOLS_BY_MONTH.items() if value == symbol)
        if (
            expiry is None
            or expiry.isoformat() != row["expiry"]
            or (expiry.year, expiry.month) != month
            or isinstance(lot_size, bool)
            or not isinstance(lot_size, int)
            or lot_size <= 0
            or not tick.is_finite()
            or tick <= 0
        ):
            raise ContractMetadataError("Contract expiry, lot size, or tick size is invalid.")
        if symbol == selection.tradingsymbol:
            if expiry < selection.trading_date:
                raise ContractMetadataError("Selected futures contract has expired.")
            selected = ContractMetadata(symbol, expiry, lot_size, tick, verified_at, source.strip())
    if selected is None:
        raise ContractMetadataError("Selected futures contract is missing from metadata.")
    return selected


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ContractMetadataError("Contract metadata contains duplicate object keys.")
        result[key] = value
    return result
