from datetime import date, datetime, timezone
from enum import StrEnum
import math
from typing import Any, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.acquisition.stage0 import SECTOR_SYMBOLS


IST = ZoneInfo("Asia/Kolkata")


class ValidationStatus(StrEnum):
    PRESENT = "PRESENT"
    MISSING = "MISSING"
    STALE = "STALE"
    INVALID = "INVALID"


class PreflightOutcome(StrEnum):
    READY_FOR_REASONING = "READY_FOR_REASONING"
    DATA_INSUFFICIENT = "DATA_INSUFFICIENT"
    TECHNICAL_FAILED = "TECHNICAL_FAILED"


class DiagnosticClassification(StrEnum):
    SOURCE_EXCEPTION = "SOURCE_EXCEPTION"
    UNAVAILABLE = "UNAVAILABLE"


class MarketPhase(StrEnum):
    PRE_MARKET = "PRE_MARKET"
    INTRADAY = "INTRADAY"
    POST_MARKET = "POST_MARKET"


class SessionContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trading_date: date
    previous_trading_date: date
    market_phase: MarketPhase


class InputValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    expected_json_path: Optional[str]
    actual_value: Any = None
    safe_summary: Optional[str] = None
    status: ValidationStatus
    additional_findings: list[ValidationStatus] = Field(default_factory=list)
    reason: str
    source_timestamp: Optional[str] = None
    mandatory: bool
    blocks_reasoning: bool


class SourceDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    classification: DiagnosticClassification
    code: str
    exception_type: Optional[str] = None
    message: Optional[str] = None


class TechnicalError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    source: Optional[str] = None


class Stage0PreflightReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "stage0_preflight_v1"
    run_id: str
    execution_timestamp: datetime
    acquisition_status: str
    source_diagnostics: list[SourceDiagnostic] = Field(default_factory=list)
    inputs: list[InputValidation]
    missing_inputs: list[str] = Field(default_factory=list)
    stale_inputs: list[str] = Field(default_factory=list)
    invalid_inputs: list[str] = Field(default_factory=list)
    technical_errors: list[TechnicalError] = Field(default_factory=list)
    reasoning_allowed: bool
    outcome: PreflightOutcome
    blocking_reasons: list[str] = Field(default_factory=list)


_INPUT_SPECS = (
    ("Nifty Spot", "raw_inputs.nifty.data.ltp", "nifty", "live_number"),
    ("Nifty Previous close", "raw_inputs.nifty.data.previous_close", "nifty", "previous_close"),
    ("Nifty Open", "raw_inputs.nifty.data.open", "nifty", "live_number"),
    ("Nifty High", "raw_inputs.nifty.data.high", "nifty", "live_number"),
    ("Nifty Low", "raw_inputs.nifty.data.low", "nifty", "live_number"),
    ("Nifty Current", "raw_inputs.nifty.data.ltp", "nifty", "live_number"),
    ("Nifty 15-minute structure", "raw_inputs.nifty.data.fifteen_minute_candles", "nifty", "intraday_candles"),
    ("Nifty Daily structure", "raw_inputs.nifty.data.daily_candles", "nifty", "daily_candles"),
    ("BankNifty Spot", "raw_inputs.banknifty.data.ltp", "banknifty", "live_number"),
    ("BankNifty Previous close", "raw_inputs.banknifty.data.previous_close", "banknifty", "previous_close"),
    ("BankNifty Open", "raw_inputs.banknifty.data.open", "banknifty", "live_number"),
    ("BankNifty High", "raw_inputs.banknifty.data.high", "banknifty", "live_number"),
    ("BankNifty Low", "raw_inputs.banknifty.data.low", "banknifty", "live_number"),
    ("BankNifty Current", "raw_inputs.banknifty.data.ltp", "banknifty", "live_number"),
    ("BankNifty 15-minute structure", "raw_inputs.banknifty.data.fifteen_minute_candles", "banknifty", "intraday_candles"),
    ("BankNifty Daily structure", "raw_inputs.banknifty.data.daily_candles", "banknifty", "daily_candles"),
    ("FinNifty", "raw_inputs.finnifty.data", "finnifty", "finnifty"),
    ("India VIX", "raw_inputs.india_vix.data", "india_vix", "live_dataset"),
    ("Nifty Advance/Decline", "raw_inputs.breadth.data.nifty", "breadth", "breadth"),
    ("Sector participation", "raw_inputs.sectors.data.observations", "sectors", "sectors"),
    ("Opening gap", None, None, "unsupported"),
    ("Opening-range behaviour", None, None, "unsupported"),
    ("Intraday price acceptance", None, None, "unsupported"),
)

_UNAVAILABLE_LEGACY_MESSAGES = {
    "NSE index record unavailable": "index_record_unavailable",
}


def _at_path(value: Any, path: str) -> Any:
    current = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            try:
                parsed = datetime.strptime(value, "%d-%b-%Y %H:%M")
            except ValueError:
                return None
            parsed = parsed.replace(tzinfo=IST)
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _date_of(value: Any) -> Optional[date]:
    parsed = _parse_timestamp(value)
    return parsed.astimezone(IST).date() if parsed else None


def infer_stage0_session_context(
    acquisition: Any,
    *,
    evaluation_time: Optional[datetime] = None,
) -> Optional[SessionContext]:
    if not isinstance(acquisition, dict):
        return None
    evaluated_at = evaluation_time or datetime.now(timezone.utc)
    if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
        return None
    current_date = evaluated_at.astimezone(IST).date()
    raw_inputs = acquisition.get("raw_inputs")
    if not isinstance(raw_inputs, dict):
        return None

    previous_dates = []
    for symbol in ("nifty", "banknifty"):
        source = raw_inputs.get(symbol)
        data = source.get("data") if isinstance(source, dict) else None
        if not isinstance(data, dict):
            return None
        source_date = _date_of(data.get("market_timestamp"))
        if source_date != current_date:
            return None

        intraday = data.get("fifteen_minute_candles")
        if not isinstance(intraday, list) or not any(
            _date_of(candle.get("timestamp")) == current_date
            for candle in intraday
            if isinstance(candle, dict)
        ):
            return None

        daily = data.get("daily_candles")
        if not isinstance(daily, list):
            return None
        prior_dates = [
            candle_date
            for candle in daily
            if isinstance(candle, dict)
            and (candle_date := _date_of(candle.get("timestamp"))) is not None
            and candle_date < current_date
        ]
        if not prior_dates:
            return None
        previous_dates.append(max(prior_dates))

    if previous_dates[0] != previous_dates[1]:
        return None
    return SessionContext(
        trading_date=current_date,
        previous_trading_date=previous_dates[0],
        market_phase=MarketPhase.INTRADAY,
    )


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _source(raw_inputs: dict, key: Optional[str]) -> dict:
    source = raw_inputs.get(key) if key else None
    return source if isinstance(source, dict) else {}


def _contains_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, dict):
        return any(_contains_value(item) for item in value.values())
    if isinstance(value, list):
        return bool(value)
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _diagnostics(acquisition: dict) -> tuple[list[SourceDiagnostic], list[TechnicalError]]:
    audit = acquisition.get("audit")
    if not isinstance(audit, dict):
        return [], [TechnicalError(code="invalid_audit_object")]

    result: list[SourceDiagnostic] = []
    errors: list[TechnicalError] = []
    structured = audit.get("source_diagnostics")
    if structured is not None:
        if not isinstance(structured, list):
            return [], [TechnicalError(code="invalid_source_diagnostics")]
        for item in structured:
            if not isinstance(item, dict):
                errors.append(TechnicalError(code="invalid_source_diagnostic"))
                continue
            try:
                diagnostic = SourceDiagnostic.model_validate(item)
            except ValidationError:
                errors.append(TechnicalError(code="invalid_source_diagnostic"))
                continue
            result.append(diagnostic)
            if diagnostic.classification == DiagnosticClassification.SOURCE_EXCEPTION:
                errors.append(
                    TechnicalError(
                        code=diagnostic.code,
                        source=diagnostic.source,
                    )
                )

    legacy = audit.get("source_errors", {})
    if not isinstance(legacy, dict):
        errors.append(TechnicalError(code="invalid_legacy_source_errors"))
    else:
        for source, message in legacy.items():
            if any(item.source == str(source) for item in result):
                continue
            unavailable_code = _UNAVAILABLE_LEGACY_MESSAGES.get(str(message))
            if unavailable_code:
                result.append(
                    SourceDiagnostic(
                        source=str(source),
                        classification=DiagnosticClassification.UNAVAILABLE,
                        code=unavailable_code,
                    )
                )
            else:
                diagnostic = SourceDiagnostic(
                    source=str(source),
                    classification=DiagnosticClassification.SOURCE_EXCEPTION,
                    code="legacy_source_error",
                )
                result.append(diagnostic)
                errors.append(
                    TechnicalError(code=diagnostic.code, source=diagnostic.source)
                )
    return result, errors


def _summary(value: Any) -> tuple[Any, Optional[str]]:
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return None, "non-finite numeric value: NaN"
        return None, "non-finite numeric value: Infinity"
    if value is None or isinstance(value, (str, bool, int, float)):
        return value, None
    if isinstance(value, list):
        return None, f"array length={len(value)}"
    if isinstance(value, dict):
        return None, f"object fields={','.join(sorted(value))}"
    return None, f"unsupported value type={type(value).__name__}"


def _candle_validation(
    value: Any,
    session_date: Optional[date],
    required_date: Optional[date],
    evaluation_time: datetime,
) -> tuple[ValidationStatus, str, Optional[str], list[ValidationStatus]]:
    if not isinstance(value, list) or not value:
        return ValidationStatus.MISSING, "Candle array is missing or empty.", None, []
    parsed: list[tuple[dict, datetime]] = []
    for candle in value:
        if not isinstance(candle, dict):
            return ValidationStatus.INVALID, "Candle record is not an object.", None, []
        if any(not _finite_number(candle.get(field)) for field in ("open", "high", "low", "close")):
            return ValidationStatus.INVALID, "Candle OHLC fields must be finite JSON numbers.", None, []
        if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
            return ValidationStatus.INVALID, "Candle high is inconsistent with OHLC values.", None, []
        if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
            return ValidationStatus.INVALID, "Candle low is inconsistent with OHLC values.", None, []
        raw_timestamp = candle.get("timestamp")
        if raw_timestamp is None or raw_timestamp == "":
            return ValidationStatus.MISSING, "Candle timestamp is missing.", None, []
        timestamp = _parse_timestamp(raw_timestamp)
        if timestamp is None:
            return ValidationStatus.INVALID, "Candle timestamp is invalid or timezone-naive.", None, []
        parsed.append((candle, timestamp))
    timestamps = [item[1] for item in parsed]
    if any(right <= left for left, right in zip(timestamps, timestamps[1:])):
        return ValidationStatus.INVALID, "Candle timestamps are not strictly increasing.", None, []
    if any(timestamp > evaluation_time for timestamp in timestamps):
        return ValidationStatus.INVALID, "A candle timestamp is later than preflight evaluation time.", None, []
    dated_candles = [
        (candle, timestamp, timestamp.astimezone(IST).date())
        for candle, timestamp in parsed
    ]
    matching = [
        (candle, timestamp)
        for candle, timestamp, candle_date in dated_candles
        if candle_date == required_date
    ] if required_date is not None else []
    if required_date is not None and not matching:
        return (
            ValidationStatus.STALE,
            "No candle is from the required official trading session.",
            parsed[-1][0].get("timestamp"),
            [],
        )
    if required_date is not None:
        selected_candle, _ = matching[-1]
        selected_timestamp = selected_candle.get("timestamp")
    elif session_date is None:
        return (
            ValidationStatus.STALE,
            "Trading-session calendar context is unavailable.",
            parsed[-1][0].get("timestamp"),
            [],
        )
    else:
        selected_timestamp = parsed[-1][0].get("timestamp")
    return (
        ValidationStatus.PRESENT,
        "Candle OHLC and timestamp records are valid.",
        selected_timestamp,
        [],
    )


def _make_input(
    *,
    label: str,
    path: Optional[str],
    value: Any,
    status: ValidationStatus,
    reason: str,
    source_timestamp: Optional[str] = None,
    safe_summary: Optional[str] = None,
    additional: Optional[list[ValidationStatus]] = None,
    mandatory: bool = True,
    blocks: bool = True,
) -> InputValidation:
    actual, summary = _summary(value)
    return InputValidation(
        label=label,
        expected_json_path=path,
        actual_value=actual,
        safe_summary=safe_summary or summary,
        status=status,
        additional_findings=additional or [],
        reason=reason,
        source_timestamp=source_timestamp,
        mandatory=mandatory,
        blocks_reasoning=blocks,
    )


def _quote_validation(data: Any) -> tuple[ValidationStatus, str]:
    if not isinstance(data, dict):
        return ValidationStatus.MISSING, "Quote data object is missing."
    fields = ("open", "high", "low", "ltp")
    missing = [field for field in fields if data.get(field) is None]
    if missing:
        return ValidationStatus.MISSING, "Quote fields are null or absent: " + ", ".join(missing) + "."
    invalid = [field for field in fields if not _finite_number(data.get(field))]
    if invalid:
        return ValidationStatus.INVALID, "Quote fields must be finite JSON numbers: " + ", ".join(invalid) + "."
    non_positive = [field for field in fields if data[field] <= 0]
    if non_positive:
        return ValidationStatus.INVALID, "Quote fields must be greater than zero: " + ", ".join(non_positive) + "."
    if data["high"] < data["open"]:
        return ValidationStatus.INVALID, "Quote high is below open."
    if data["high"] < data["low"]:
        return ValidationStatus.INVALID, "Quote high is below low."
    if data["high"] < data["ltp"]:
        return ValidationStatus.INVALID, "Quote high is below LTP."
    if data["low"] > data["open"]:
        return ValidationStatus.INVALID, "Quote low is above open."
    if data["low"] > data["high"]:
        return ValidationStatus.INVALID, "Quote low is above high."
    if data["low"] > data["ltp"]:
        return ValidationStatus.INVALID, "Quote low is above LTP."
    return ValidationStatus.PRESENT, "Quote OHLC and LTP are positive and internally consistent."


def _input_assessment(
    acquisition: dict,
    label: str,
    path: Optional[str],
    source_key: Optional[str],
    kind: str,
    session: Optional[SessionContext],
    evaluation_time: datetime,
) -> InputValidation:
    raw_inputs = acquisition.get("raw_inputs")
    raw_inputs = raw_inputs if isinstance(raw_inputs, dict) else {}
    source = _source(raw_inputs, source_key)
    data = source.get("data")
    value = _at_path(acquisition, path) if path else None
    source_timestamp = source.get("source_timestamp")
    if isinstance(data, dict):
        if kind == "finnifty" and data.get("market_timestamp_origin") == "LOCAL_ACQUISITION":
            source_timestamp = data.get("source_timestamp")
        elif "market_timestamp" in data:
            source_timestamp = data.get("market_timestamp")
        elif kind == "finnifty" and "timestamp" in data:
            source_timestamp = data.get("timestamp")
        if kind == "live_dataset" and "timestamp" in data:
            source_timestamp = data.get("timestamp")

    if kind == "unsupported":
        explanations = {
            "Opening gap": "No precomputed opening-gap field is supplied; the raw session candles are available to reasoning when present.",
            "Opening-range behaviour": "No precomputed opening-range result is supplied; assess only what the SOP and supplied candles support.",
            "Intraday price acceptance": "No precomputed price-acceptance result is supplied; assess only what the SOP and supplied candles support.",
        }
        return _make_input(
            label=label,
            path=None,
            value=None,
            status=ValidationStatus.MISSING,
            reason=explanations[label],
            safe_summary="Not precomputed; supplied raw market data is included for Stage 0 reasoning.",
            blocks=False,
        )

    if kind in {"daily_candles", "intraday_candles"}:
        candles = value
        required_date = (
            session.previous_trading_date
            if kind == "daily_candles" and session
            else session.trading_date
            if kind == "intraday_candles" and session and session.market_phase == MarketPhase.INTRADAY
            else None
        )
        status, reason, candle_timestamp, additional = _candle_validation(
            candles,
            session.trading_date if session else None,
            required_date,
            evaluation_time,
        )
        if kind == "daily_candles" and status == ValidationStatus.PRESENT:
            reason = "Valid daily history includes the previous completed trading session; this is context, not current-session data."
        elif kind == "intraday_candles" and session and session.market_phase != MarketPhase.INTRADAY:
            status = ValidationStatus.STALE
            reason = "Intraday structure is required for the active session; current market phase is not INTRADAY."
        actual, summary = _summary(candles)
        if isinstance(candles, list):
            summary = (
                f"array length={len(candles)}; "
                f"volume_zero_count={sum(item.get('volume') == 0 for item in candles if isinstance(item, dict))}; "
                f"current_session_count={sum(_date_of(item.get('timestamp')) == session.trading_date for item in candles if isinstance(item, dict)) if session else 0}"
            )
        return InputValidation(
            label=label,
            expected_json_path=path,
            actual_value=actual,
            safe_summary=summary,
            status=status,
            additional_findings=additional,
            reason=reason,
            source_timestamp=candle_timestamp or source_timestamp,
            mandatory=True,
            blocks_reasoning=True,
        )

    if kind == "finnifty":
        if not isinstance(data, dict):
            status, reason = ValidationStatus.MISSING, "FinNifty data object is unavailable."
        elif not _finite_number(data.get("ltp")):
            status = ValidationStatus.MISSING if data.get("ltp") is None else ValidationStatus.INVALID
            reason = "FinNifty LTP must be a non-null finite JSON number."
        else:
            status, reason = _live_freshness(source_timestamp, session, evaluation_time)
        summary = None
        if isinstance(data, dict):
            summary = "object fields=" + ",".join(
                f"{key}:{'null' if data.get(key) is None else type(data.get(key)).__name__}"
                for key in ("ltp", "previous_close", "open", "high", "low", "timestamp")
            )
        return InputValidation(
            label=label,
            expected_json_path=path,
            safe_summary=summary,
            status=status,
            reason=reason,
            source_timestamp=source_timestamp,
            mandatory=True,
            blocks_reasoning=True,
        )

    if kind == "breadth":
        if not isinstance(value, dict):
            return _make_input(
                label=label, path=path, value=value,
                status=ValidationStatus.MISSING, reason="Nifty breadth object is missing.",
                source_timestamp=source_timestamp,
            )
        fields = ("advances", "declines", "unchanged")
        if any(value.get(field) is None for field in fields):
            status, reason = ValidationStatus.MISSING, "One or more Nifty breadth counts are null or absent."
        elif any(not _finite_number(value.get(field)) for field in fields):
            status, reason = ValidationStatus.INVALID, "Breadth counts must be finite JSON numbers; numeric strings are not coerced."
        else:
            status, reason = _live_freshness(source_timestamp, session, evaluation_time)
        if not value.get("timestamp"):
            reason += " Nested breadth timestamp is null; only the outer dataset timestamp is available."
        if source_timestamp and session and _date_of(source_timestamp) != session.trading_date:
            status = ValidationStatus.INVALID if status == ValidationStatus.INVALID else ValidationStatus.STALE
            reason += " Outer breadth timestamp is from a different trading session."
        return _make_input(
            label=label, path=path, value=value, status=status, reason=reason,
            source_timestamp=source_timestamp,
        )

    if kind == "sectors":
        if not isinstance(value, list) or not value:
            status, reason = ValidationStatus.MISSING, "Sector observation array is missing or empty."
        else:
            missing_timestamp = any(
                item.get("timestamp") is None or item.get("timestamp") == ""
                for item in value
                if isinstance(item, dict)
            )
            valid = all(
                isinstance(item, dict)
                and isinstance(item.get("symbol"), str)
                and all(_finite_number(item.get(key)) for key in ("ltp", "previous_close", "change_percent"))
                and _parse_timestamp(item.get("timestamp")) is not None
                for item in value
            )
            if missing_timestamp:
                status, reason = ValidationStatus.MISSING, "One or more sector observation timestamps are missing."
            elif not valid:
                status, reason = ValidationStatus.INVALID, "Sector observations contain missing, invalid, or untyped values/timestamps."
            elif any(_parse_timestamp(item["timestamp"]) > evaluation_time for item in value):
                status, reason = ValidationStatus.INVALID, "A sector timestamp is later than preflight evaluation time."
            elif len({item["symbol"] for item in value}) != len(value):
                status, reason = ValidationStatus.INVALID, "Sector observations contain duplicate symbols."
            elif set(item["symbol"] for item in value) - set(SECTOR_SYMBOLS):
                status, reason = ValidationStatus.INVALID, "Sector observations contain symbols outside the acquired sector set."
            elif set(SECTOR_SYMBOLS) - {item["symbol"] for item in value}:
                missing_symbols = sorted(set(SECTOR_SYMBOLS) - {item["symbol"] for item in value})
                status = ValidationStatus.MISSING
                reason = "Required sector observations are absent: " + ", ".join(missing_symbols) + "."
            else:
                status, reason = _live_freshness(source_timestamp, session, evaluation_time)
                if session and any(
                    _date_of(item["timestamp"]) != session.trading_date
                    for item in value
                ):
                    status = ValidationStatus.STALE
                    reason = "One or more sector observations are not from the current official trading session."
        summary = f"array length={len(value)}" if isinstance(value, list) else None
        return InputValidation(
            label=label, expected_json_path=path, safe_summary=summary,
            status=status, reason=reason, source_timestamp=source_timestamp,
            mandatory=True, blocks_reasoning=True,
        )

    if kind == "live_dataset":
        if not isinstance(data, dict):
            status, reason = ValidationStatus.MISSING, "India VIX dataset is missing."
        else:
            required = ("current", "previous_close", "open", "high", "low", "change", "change_percent")
            nulls = [field for field in required if data.get(field) is None]
            invalid = [field for field in required if data.get(field) is not None and not _finite_number(data.get(field))]
            if nulls:
                status, reason = ValidationStatus.MISSING, "India VIX fields are null or absent: " + ", ".join(nulls) + "."
            elif invalid:
                status, reason = ValidationStatus.INVALID, "India VIX fields are not finite JSON numbers: " + ", ".join(invalid) + "."
            else:
                status, reason = _live_freshness(source_timestamp, session, evaluation_time)
        return _make_input(
            label=label, path=path, value=data, status=status, reason=reason,
            source_timestamp=source_timestamp,
        )

    if kind in {"live_number", "previous_close"}:
        if value is None:
            status, reason = ValidationStatus.MISSING, "Required numeric value is null or absent."
        elif not _finite_number(value):
            status, reason = ValidationStatus.INVALID, "Required value must be a finite JSON number; numeric strings are not coerced."
        elif source_key in {"nifty", "banknifty"} and kind == "live_number":
            status, reason = _quote_validation(data)
            if status == ValidationStatus.PRESENT:
                status, timestamp_reason = _live_freshness(
                    source_timestamp,
                    session,
                    evaluation_time,
                )
                reason = reason + " " + timestamp_reason
        elif source_key in {"nifty", "banknifty"} and value <= 0:
            status, reason = ValidationStatus.INVALID, "Required index quote values must be greater than zero."
        elif kind == "previous_close":
            if source_key in {"nifty", "banknifty"}:
                status, reason = _quote_validation(data)
                if status == ValidationStatus.PRESENT:
                    status, timestamp_reason = _live_freshness(
                        source_timestamp,
                        session,
                        evaluation_time,
                    )
                    reason = (
                        "Previous close is positive; quote OHLC and LTP are internally consistent. "
                        + timestamp_reason
                    )
            else:
                status, reason = _live_freshness(source_timestamp, session, evaluation_time)
                if status == ValidationStatus.PRESENT:
                    reason = "Previous close was supplied by a source observed in the current official session; its value represents prior-session context."
        else:
            status, reason = _live_freshness(source_timestamp, session, evaluation_time)
            if label in {"Nifty Current", "BankNifty Current"}:
                reason = "This value shares the same mobile_raw_v2 LTP path as Spot. " + reason
        return _make_input(
            label=label, path=path, value=value, status=status, reason=reason,
            source_timestamp=source_timestamp,
        )

    return _make_input(
        label=label, path=path, value=value,
        status=ValidationStatus.INVALID,
        reason="Unknown preflight input validation rule.",
    )


def _live_freshness(
    source_timestamp: Any,
    session: Optional[SessionContext],
    evaluation_time: datetime,
) -> tuple[ValidationStatus, str]:
    parsed = _parse_timestamp(source_timestamp)
    if parsed is None:
        if source_timestamp is None or source_timestamp == "":
            return ValidationStatus.MISSING, "A source timestamp is required."
        return ValidationStatus.INVALID, "Source timestamp is invalid or timezone-naive."
    if parsed > evaluation_time:
        return ValidationStatus.INVALID, "Source timestamp is later than preflight evaluation time."
    if session is None:
        return ValidationStatus.STALE, "Official trading-session context is unavailable."
    if session.market_phase != MarketPhase.INTRADAY:
        return ValidationStatus.STALE, "Live market data is not valid for an active intraday scoring session."
    if parsed.astimezone(IST).date() != session.trading_date:
        return ValidationStatus.STALE, "Source timestamp is not from the current official trading session."
    return ValidationStatus.PRESENT, "Source timestamp belongs to the current official trading session."


def _technical_report(
    run_id: str,
    acquisition_status: str,
    evaluation_time: datetime,
    code: str,
) -> Stage0PreflightReport:
    inputs = [
        _make_input(
            label=label,
            path=path,
            value=None,
            status=ValidationStatus.MISSING,
            reason="No usable acquisition payload is available for this required input.",
            safe_summary="Not assessed because the acquisition payload is unusable.",
        )
        for label, path, _, _ in _INPUT_SPECS
    ]
    return Stage0PreflightReport(
        run_id=run_id,
        execution_timestamp=evaluation_time,
        acquisition_status=acquisition_status,
        inputs=inputs,
        missing_inputs=[item.label for item in inputs],
        technical_errors=[TechnicalError(code=code)],
        reasoning_allowed=False,
        outcome=PreflightOutcome.TECHNICAL_FAILED,
        blocking_reasons=[code],
    )


def failed_stage0_preflight(
    run_id: str,
    code: str,
    *,
    acquisition_status: str = "UNAVAILABLE",
    evaluation_time: Optional[datetime] = None,
) -> Stage0PreflightReport:
    evaluated_at = evaluation_time or datetime.now(timezone.utc)
    if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
        raise ValueError("evaluation_time must be timezone-aware.")
    return _technical_report(
        run_id,
        acquisition_status,
        evaluated_at.astimezone(timezone.utc),
        code,
    )


def evaluate_stage0_preflight(
    run_id: str,
    acquisition: Any,
    *,
    session: Optional[SessionContext] = None,
    evaluation_time: Optional[datetime] = None,
) -> Stage0PreflightReport:
    evaluated_at = evaluation_time or datetime.now(timezone.utc)
    if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
        raise ValueError("evaluation_time must be timezone-aware.")
    evaluated_at = evaluated_at.astimezone(timezone.utc)
    if not isinstance(acquisition, dict):
        return _technical_report(run_id, "UNUSABLE", evaluated_at, "invalid_acquisition_object")
    if (
        acquisition.get("schema_version") != "mobile_raw_v2"
        or acquisition.get("stage") != 0
        or acquisition.get("status") not in {"SUCCESS", "ERROR"}
        or not isinstance(acquisition.get("execution"), dict)
        or _parse_timestamp(acquisition["execution"].get("timestamp")) is None
        or not isinstance(acquisition.get("raw_inputs"), dict)
    ):
        return _technical_report(run_id, "UNUSABLE", evaluated_at, "invalid_acquisition_envelope")

    diagnostics, technical_errors = _diagnostics(acquisition)
    raw_inputs = acquisition["raw_inputs"]
    for source_name in (
        "nifty",
        "banknifty",
        "finnifty",
        "india_vix",
        "breadth",
        "sectors",
    ):
        source = raw_inputs.get(source_name)
        if source is None:
            continue
        if not isinstance(source, dict):
            technical_errors.append(
                TechnicalError(code="invalid_dataset_wrapper", source=source_name)
            )
            continue
        if source.get("status") not in {"AVAILABLE", "UNAVAILABLE"}:
            technical_errors.append(
                TechnicalError(code="invalid_dataset_status", source=source_name)
            )
            continue
        has_data = _contains_value(source.get("data"))
        if source["status"] == "AVAILABLE" and not has_data:
            technical_errors.append(
                TechnicalError(code="inconsistent_dataset_status", source=source_name)
            )
        elif source["status"] == "UNAVAILABLE" and has_data:
            technical_errors.append(
                TechnicalError(code="inconsistent_dataset_status", source=source_name)
            )
        elif source["status"] == "UNAVAILABLE" and not any(
            item.source.split(".", 1)[0] == source_name
            and item.classification == DiagnosticClassification.UNAVAILABLE
            for item in diagnostics
        ):
            diagnostics.append(
                SourceDiagnostic(
                    source=f"{source_name}.dataset",
                    classification=DiagnosticClassification.UNAVAILABLE,
                    code="dataset_unavailable",
                )
            )
    inputs = [
        _input_assessment(
            acquisition,
            label,
            path,
            source_key,
            kind,
            session,
            evaluated_at,
        )
        for label, path, source_key, kind in _INPUT_SPECS
    ]

    optional_volume_records = []
    for symbol in ("nifty", "banknifty"):
        for candle_key in ("daily_candles", "fifteen_minute_candles"):
            candles = _at_path(
                acquisition,
                f"raw_inputs.{symbol}.data.{candle_key}",
            )
            volumes = [
                candle.get("volume")
                for candle in candles
                if isinstance(candles, list) and isinstance(candle, dict)
            ] if isinstance(candles, list) else []
            if volumes and all(_finite_number(volume) and volume == 0 for volume in volumes):
                optional_volume_records.append(
                    InputValidation(
                        label=f"{symbol.title()} {candle_key} volume confirmation (supplemental)",
                        expected_json_path=f"raw_inputs.{symbol}.data.{candle_key}[].volume",
                        safe_summary=f"all {len(volumes)} volume values are zero",
                        status=ValidationStatus.INVALID,
                        reason="Zero candle volume is not valid volume confirmation.",
                        mandatory=False,
                        blocks_reasoning=False,
                    )
                )
    inputs.extend(optional_volume_records)

    diagnostics_technical = bool(technical_errors)
    has_unavailable = any(
        item.classification == DiagnosticClassification.UNAVAILABLE
        for item in diagnostics
    )
    if acquisition["status"] == "ERROR" and not diagnostics_technical and not has_unavailable:
        technical_errors.append(TechnicalError(code="inconsistent_acquisition_status"))
        diagnostics_technical = True
    if diagnostics_technical:
        outcome = PreflightOutcome.TECHNICAL_FAILED
        blocking_reasons = ["technical_source_or_acquisition_error"]
    else:
        blocking_reasons = []
        for item in inputs:
            if item.mandatory and item.blocks_reasoning and item.status != ValidationStatus.PRESENT:
                blocking_reasons.append(f"{item.label}:{item.status.value}")
            for finding in item.additional_findings:
                if item.mandatory and item.blocks_reasoning and finding != ValidationStatus.PRESENT:
                    blocking_reasons.append(f"{item.label}:{finding.value}")
        outcome = (
            PreflightOutcome.DATA_INSUFFICIENT
            if blocking_reasons or acquisition["status"] == "ERROR"
            else PreflightOutcome.READY_FOR_REASONING
        )

    missing = []
    stale = []
    invalid = []
    for item in inputs:
        statuses = {item.status, *item.additional_findings}
        if ValidationStatus.MISSING in statuses:
            missing.append(item.label)
        if ValidationStatus.STALE in statuses:
            stale.append(item.label)
        if ValidationStatus.INVALID in statuses:
            invalid.append(item.label)

    return Stage0PreflightReport(
        run_id=run_id,
        execution_timestamp=evaluated_at,
        acquisition_status=acquisition["status"],
        source_diagnostics=diagnostics,
        inputs=inputs,
        missing_inputs=missing,
        stale_inputs=stale,
        invalid_inputs=invalid,
        technical_errors=technical_errors,
        reasoning_allowed=outcome == PreflightOutcome.READY_FOR_REASONING,
        outcome=outcome,
        blocking_reasons=sorted(set(blocking_reasons)),
    )
