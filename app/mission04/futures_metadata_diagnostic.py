from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Mapping

from app.mission04.kite_market_data import RawKiteInstrumentMasterSnapshot


_REPORTED_FIELDS = (
    "exchange",
    "segment",
    "instrument_type",
    "tradingsymbol",
    "instrument_token",
    "expiry",
    "lot_size",
    "tick_size",
    "underlying",
    "contract_cycle",
)
_TEXT_FIELDS = (
    "exchange",
    "segment",
    "instrument_type",
    "tradingsymbol",
    "underlying",
    "contract_cycle",
)
_SAFE_TEXT = re.compile(r"^[A-Za-z0-9 ._-]{1,80}$")
_SUPPORTED_CYCLES = frozenset({"MONTHLY", "WEEKLY"})
_NIFTY_NAMES = frozenset({"NIFTY"})


def build_futures_metadata_report(
    snapshot: RawKiteInstrumentMasterSnapshot,
) -> dict[str, object]:
    """Return sanitized NFO futures metadata without symbol-based classification."""
    token_classifications: dict[
        int, set[tuple[str | None, str | None, str | None, str | None]]
    ] = defaultdict(set)
    token_rows: dict[int, list[int]] = defaultdict(list)
    nfo_futures: list[tuple[int, Mapping[str, object]]] = []
    candidate_indexes: set[int] = set()
    unclassified_count = 0

    for index, record in enumerate(snapshot.records):
        if not _is_nfo_future(record):
            continue
        nfo_futures.append((index, record))
        underlying = _normalized_text(record.get("underlying"))
        name = _normalized_text(record.get("name"))
        if underlying == "NIFTY" or name in _NIFTY_NAMES:
            candidate_indexes.add(index)
        elif underlying is None:
            unclassified_count += 1

        token = _valid_token(record.get("instrument_token"))
        if token is not None:
            token_rows[token].append(index)
            comparable_name = "NIFTY" if name in _NIFTY_NAMES else name
            token_classifications[token].add(
                (
                    underlying,
                    comparable_name,
                    _normalized_text(record.get("contract_cycle")),
                    _normalized_expiry(record.get("expiry")),
                )
            )

    inconsistent_tokens = {
        token
        for token, classifications in token_classifications.items()
        if len(token_rows[token]) > 1 and len(classifications) > 1
    }

    records = [
        _sanitize_record(index, record, inconsistent_tokens)
        for index, record in nfo_futures
        if index in candidate_indexes
    ]
    return {
        "captured_at_utc": _utc_timestamp(snapshot.fetched_at),
        "filter": {
            "exchange": "NFO",
            "instrument_type": "FUT",
            "segment": "NFO-FUT",
            "identity_fields": ["underlying", "name"],
            "tradingsymbol_used_for_identity": False,
        },
        "duplicate_token_classification_inconsistency_count": len(
            inconsistent_tokens
        ),
        "nfo_futures_count": len(nfo_futures),
        "nifty_records_count": len(records),
        "records": records,
        "status": "OK",
        "unclassified_nfo_futures_count": unclassified_count,
    }


def _sanitize_record(
    index: int,
    record: Mapping[str, object],
    inconsistent_tokens: set[int],
) -> dict[str, object]:
    missing_fields = [
        field
        for field in _REPORTED_FIELDS
        if field not in record or record[field] is None
    ]
    invalid_fields: list[str] = []
    metadata: dict[str, object] = {}

    for field in _TEXT_FIELDS:
        raw_value = record.get(field)
        value = _safe_text(raw_value)
        metadata[field] = value
        if raw_value is not None and value is None:
            invalid_fields.append(field)

    token_raw = record.get("instrument_token")
    token = _valid_token(token_raw)
    if token_raw is not None and token is None:
        invalid_fields.append("instrument_token")

    expiry_raw = record.get("expiry")
    expiry = _normalized_expiry(expiry_raw)
    metadata["expiry"] = expiry
    if expiry_raw is not None and expiry is None:
        invalid_fields.append("expiry")

    lot_size = record.get("lot_size")
    metadata["lot_size"] = lot_size if _valid_lot_size(lot_size) else None
    if lot_size is not None and metadata["lot_size"] is None:
        invalid_fields.append("lot_size")

    tick_size = _normalized_decimal(record.get("tick_size"))
    metadata["tick_size"] = tick_size
    if record.get("tick_size") is not None and tick_size is None:
        invalid_fields.append("tick_size")

    cycle = _normalized_text(record.get("contract_cycle"))
    if cycle is not None and cycle not in _SUPPORTED_CYCLES:
        invalid_fields.append("contract_cycle")

    conflicts: list[str] = []
    underlying = _normalized_text(record.get("underlying"))
    name = _normalized_text(record.get("name"))
    comparable_name = "NIFTY" if name in _NIFTY_NAMES else name
    if underlying is not None and comparable_name is not None:
        if underlying != comparable_name:
            conflicts.append("underlying_name_mismatch")
    if token is not None and token in inconsistent_tokens:
        conflicts.append("duplicate_token_classification_inconsistency")

    return {
        "classification_conflicts": sorted(conflicts),
        "field_presence": {
            field: field in record and record[field] is not None
            for field in _REPORTED_FIELDS
        },
        "invalid_fields": sorted(invalid_fields),
        "metadata": metadata,
        "missing_fields": missing_fields,
        "record_index": index,
        "instrument_token_present": token_raw is not None,
    }


def _is_nfo_future(record: Mapping[str, object]) -> bool:
    return (
        _normalized_text(record.get("exchange")) == "NFO"
        and _normalized_text(record.get("segment")) == "NFO-FUT"
        and _normalized_text(record.get("instrument_type")) == "FUT"
    )


def _safe_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or _SAFE_TEXT.fullmatch(cleaned) is None:
        return None
    return cleaned


def _normalized_text(value: object) -> str | None:
    cleaned = _safe_text(value)
    return cleaned.upper() if cleaned is not None else None


def _valid_token(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _valid_lot_size(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _normalized_expiry(value: object) -> str | None:
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            return None
        return parsed.isoformat() if parsed.isoformat() == value else None
    return None


def _normalized_decimal(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite() or parsed <= 0:
        return None
    return format(parsed.normalize(), "f")


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
