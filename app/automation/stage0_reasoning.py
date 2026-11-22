import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from app.automation.schemas import RunStatus
from app.automation.sop_context import Stage, StageSopContext
from app.automation.stage0_preflight import Stage0PreflightReport


OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"


class Stage0ReasoningError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        http_status: Optional[int] = None,
        response_record: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.response_record = response_record


class Stage0EvidenceInsufficient(Stage0ReasoningError):
    def __init__(self, code: str) -> None:
        super().__init__(
            code,
            response_record={"evidence_status": "INSUFFICIENT"},
        )


class FactorName(StrEnum):
    PRICE_OPENING_STRUCTURE = "PRICE_OPENING_STRUCTURE"
    BREADTH = "BREADTH"
    VIX_CONFIRMATION = "VIX_CONFIRMATION"
    BANKNIFTY_CONFIRMATION = "BANKNIFTY_CONFIRMATION"
    SECTOR_PARTICIPATION = "SECTOR_PARTICIPATION"


class FactorResult(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"


class MarketType(StrEnum):
    BUYER_DAY = "BUYER DAY"
    SELLER_DAY = "SELLER DAY"
    NEUTRAL = "NEUTRAL"
    CONFLICTED = "CONFLICTED"


class PriceAcceptanceDirection(StrEnum):
    UPSIDE = "UPSIDE"
    DOWNSIDE = "DOWNSIDE"
    NONE = "None"


class Stage0Status(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"


class Stage0AssessmentStatus(StrEnum):
    ASSESSED = "ASSESSED"
    DATA_INSUFFICIENT = "DATA_INSUFFICIENT"


class Stage1Handoff(StrEnum):
    PROCEED = "PROCEED TO STAGE 1"
    STOP = "STOP — DO NOT PROCEED"


class Stage0FactorAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    factor: FactorName
    buyer: FactorResult
    buyer_explanation: str
    buyer_evidence: list[str]
    seller: FactorResult
    seller_explanation: str
    seller_evidence: list[str]


class Stage0PriceAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    direction: PriceAcceptanceDirection
    explanation: str
    evidence: list[str]


class Stage0MarketAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Stage0AssessmentStatus
    explanation: str
    evidence: list[str]


class Stage0ReasoningOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stage: Literal["STAGE_0"]
    sop_version: Literal["6.0"]
    analysis_date: date
    market_type: Optional[MarketType]
    buyer_score: Annotated[StrictInt, Field(ge=0, le=5)] | None
    seller_score: Annotated[StrictInt, Field(ge=0, le=5)] | None
    market_score: Annotated[StrictInt, Field(ge=0, le=5)] | None
    factor_assessments: list[Stage0FactorAssessment]
    opening_gap_assessment: Stage0MarketAssessment
    opening_range_assessment: Stage0MarketAssessment
    price_acceptance: Stage0PriceAcceptance
    mandatory_data_sufficiency: Literal["SUFFICIENT", "INSUFFICIENT"]
    missing_mandatory_inputs: list[str]
    market_summary: list[str]
    stage0_status: Stage0Status
    stage1_handoff: Stage1Handoff


class Stage0ReasoningResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output: Stage0ReasoningOutput
    request_id: str
    requested_at_utc: datetime
    received_at_utc: datetime
    model: str
    context_id: str
    context_version: str
    context_sha256: str
    response_id: Optional[str] = None


class Stage0Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["stage0_decision_v1"] = "stage0_decision_v1"
    run_id: str
    stage: Literal["STAGE_0"] = "STAGE_0"
    outcome: Literal["DATA_INSUFFICIENT", "PASS", "FAIL"]
    market_type: Optional[MarketType] = None
    buyer_score: Optional[StrictInt] = None
    seller_score: Optional[StrictInt] = None
    market_score: Optional[StrictInt] = None
    stage1_direction: Literal["LONG", "SHORT", "NOT_EVALUATED"]
    stage1_handoff: Stage1Handoff
    blocking_inputs: list[dict[str, Any]] = Field(default_factory=list)
    blocking_reasons: list[str] = Field(default_factory=list)
    reasoning_performed: bool


class Stage0AnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    preflight: Stage0PreflightReport
    reasoning: Optional[Stage0ReasoningResult] = None
    decision: Optional[Stage0Decision] = None
    run_status: RunStatus
    failure_code: Optional[str] = None


def _schema_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def stage0_json_schema() -> dict[str, Any]:
    string_list = {"type": "array", "items": {"type": "string"}}
    factor_result = {"type": "string", "enum": [item.value for item in FactorResult]}
    factor_assessment = _schema_object(
        {
            "factor": {
                "type": "string",
                "enum": [item.value for item in FactorName],
            },
            "buyer": factor_result,
            "buyer_explanation": {"type": "string"},
            "buyer_evidence": string_list,
            "seller": factor_result,
            "seller_explanation": {"type": "string"},
            "seller_evidence": string_list,
        }
    )
    market_assessment = _schema_object(
        {
            "status": {
                "type": "string",
                "enum": [item.value for item in Stage0AssessmentStatus],
            },
            "explanation": {"type": "string"},
            "evidence": string_list,
        }
    )
    return _schema_object(
        {
            "stage": {"type": "string", "enum": ["STAGE_0"]},
            "sop_version": {"type": "string", "enum": ["6.0"]},
            "analysis_date": {"type": "string", "format": "date"},
            "market_type": {
                "type": ["string", "null"],
                "enum": [item.value for item in MarketType] + [None],
            },
            "buyer_score": {"type": ["integer", "null"], "minimum": 0, "maximum": 5},
            "seller_score": {"type": ["integer", "null"], "minimum": 0, "maximum": 5},
            "market_score": {
                "type": ["integer", "null"],
                "minimum": 0,
                "maximum": 5,
            },
            "factor_assessments": {
                "type": "array",
                "items": factor_assessment,
            },
            "opening_gap_assessment": market_assessment,
            "opening_range_assessment": market_assessment,
            "price_acceptance": _schema_object(
                {
                    "direction": {
                        "type": "string",
                        "enum": [item.value for item in PriceAcceptanceDirection],
                    },
                    "explanation": {"type": "string"},
                    "evidence": string_list,
                }
            ),
            "mandatory_data_sufficiency": {
                "type": "string",
                "enum": ["SUFFICIENT", "INSUFFICIENT"],
            },
            "missing_mandatory_inputs": {
                "type": "array",
                "items": {"type": "string"},
            },
            "market_summary": string_list,
            "stage0_status": {
                "type": "string",
                "enum": [item.value for item in Stage0Status],
            },
            "stage1_handoff": {
                "type": "string",
                "enum": [item.value for item in Stage1Handoff],
            },
        }
    )


def _path_value(raw_inputs: dict[str, Any], path: str) -> Any:
    if not path.startswith("raw_inputs.") or any(
        part in {"", ".", ".."} for part in path.split(".")
    ):
        raise Stage0EvidenceInsufficient("invalid_evidence_reference")
    value: Any = raw_inputs
    for part in path.removeprefix("raw_inputs.").split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdecimal() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise Stage0EvidenceInsufficient("invalid_evidence_reference")
    if value is None or value == "" or value == [] or value == {}:
        raise Stage0EvidenceInsufficient("empty_evidence_reference")
    return value


def _validate_response_evidence(
    raw_inputs: dict[str, Any],
    evidence_groups: list[list[str]],
) -> None:
    for evidence in evidence_groups:
        for path in evidence:
            try:
                _path_value(raw_inputs, path)
            except Stage0EvidenceInsufficient:
                raise Stage0ReasoningError(
                    "stage0_evidence_reference_invalid"
                ) from None


def _validate_evidence_source(factor: FactorName, path: str) -> None:
    parts = path.split(".")
    valid = False
    if factor in {
        FactorName.PRICE_OPENING_STRUCTURE,
        FactorName.VIX_CONFIRMATION,
        FactorName.BANKNIFTY_CONFIRMATION,
    }:
        valid = (
            len(parts) == 6
            and parts[0:3] == ["raw_inputs", "nifty", "data"]
            and parts[3] == "fifteen_minute_candles"
            and parts[4].isdecimal()
            and parts[5] in {"open", "high", "low", "close", "timestamp"}
        )
        if factor == FactorName.VIX_CONFIRMATION:
            valid = valid or (
                len(parts) == 4
                and parts[:4] == ["raw_inputs", "india_vix", "data", "current"]
            ) or (
                len(parts) == 4
                and parts[:4] == ["raw_inputs", "india_vix", "data", "open"]
            ) or (
                len(parts) == 4
                and parts[:4] == ["raw_inputs", "india_vix", "data", "timestamp"]
            )
        if factor == FactorName.BANKNIFTY_CONFIRMATION:
            valid = valid or (
                len(parts) == 4
                and parts == ["raw_inputs", "banknifty", "data", "ltp"]
            )
    elif factor == FactorName.BREADTH:
        valid = (
            len(parts) == 5
            and parts[:4] == ["raw_inputs", "breadth", "data", "nifty"]
            and parts[4] in {"advances", "declines", "unchanged"}
        )
    elif factor == FactorName.SECTOR_PARTICIPATION:
        valid = (
            len(parts) == 6
            and parts[:4] == ["raw_inputs", "sectors", "data", "observations"]
            and parts[4].isdecimal()
            and parts[5] in {"symbol", "change_percent"}
        )
    if not valid:
        raise Stage0EvidenceInsufficient("stage0_evidence_source_mismatch")


_CANDLE_FIELDS = {"open", "high", "low", "close", "timestamp"}
_CANDLE_PATH = re.compile(
    r"^raw_inputs\.nifty\.data\.fifteen_minute_candles\.(\d+)\."
    r"(open|high|low|close|timestamp)$"
)


def _finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _candle_evidence(
    evidence: list[str],
    raw_inputs: dict[str, Any],
) -> list[dict[str, Any]]:
    grouped: dict[int, set[str]] = {}
    for path in evidence:
        match = _CANDLE_PATH.fullmatch(path)
        if match:
            grouped.setdefault(int(match.group(1)), set()).add(match.group(2))
    indices = sorted(grouped)
    if (
        len(indices) != 4
        or indices != list(range(indices[0], indices[0] + 4))
        or any(grouped[index] != _CANDLE_FIELDS for index in indices)
        or sum(len(fields) for fields in grouped.values()) != len(evidence)
    ):
        raise Stage0EvidenceInsufficient("stage0_price_sequence_evidence_incomplete")

    candles = raw_inputs.get("nifty", {}).get("data", {}).get(
        "fifteen_minute_candles"
    )
    if not isinstance(candles, list) or indices[-1] >= len(candles):
        raise Stage0EvidenceInsufficient("stage0_price_sequence_evidence_unavailable")

    selected: list[dict[str, Any]] = []
    timestamps: list[datetime] = []
    for index in indices:
        candle = candles[index]
        if not isinstance(candle, dict) or any(
            not _finite_number(candle.get(field))
            for field in ("open", "high", "low", "close")
        ):
            raise Stage0EvidenceInsufficient("stage0_price_sequence_candle_invalid")
        if (
            candle["high"] < max(candle["open"], candle["close"], candle["low"])
            or candle["low"] > min(candle["open"], candle["close"], candle["high"])
        ):
            raise Stage0EvidenceInsufficient("stage0_price_sequence_candle_invalid")
        timestamp = candle.get("timestamp")
        if isinstance(timestamp, str):
            try:
                timestamp = datetime.fromisoformat(timestamp)
            except ValueError:
                timestamp = None
        if (
            not isinstance(timestamp, datetime)
            or timestamp.tzinfo is None
            or timestamp.utcoffset() is None
        ):
            raise Stage0EvidenceInsufficient("stage0_price_sequence_timestamp_invalid")
        selected.append(candle)
        timestamps.append(timestamp)
    if any(
        right - left != timedelta(minutes=15)
        for left, right in zip(timestamps, timestamps[1:])
    ):
        raise Stage0EvidenceInsufficient("stage0_price_sequence_order_invalid")
    return selected


def _sequence_supports(
    candles: list[dict[str, Any]],
    direction: PriceAcceptanceDirection,
) -> bool:
    """Match the SOP sequence against observed OHLC levels, without fixed thresholds."""
    first, pullback_or_recovery, hold_or_failure, renewed = candles
    if direction == PriceAcceptanceDirection.UPSIDE:
        return (
            first["close"] > first["open"]
            and pullback_or_recovery["close"] < first["close"]
            and hold_or_failure["low"] >= pullback_or_recovery["low"]
            and hold_or_failure["close"] >= pullback_or_recovery["close"]
            and renewed["close"] > first["high"]
        )
    if direction == PriceAcceptanceDirection.DOWNSIDE:
        return (
            first["close"] < first["open"]
            and pullback_or_recovery["close"] > first["close"]
            and hold_or_failure["high"] <= pullback_or_recovery["high"]
            and hold_or_failure["close"] <= pullback_or_recovery["close"]
            and renewed["close"] < first["low"]
        )
    return False


def _validate_acceptance_sequence(
    evidence: list[str],
    raw_inputs: dict[str, Any],
    direction: PriceAcceptanceDirection,
) -> list[dict[str, Any]]:
    candles = _candle_evidence(evidence, raw_inputs)
    if not _sequence_supports(candles, direction):
        raise Stage0EvidenceInsufficient("stage0_price_sequence_not_supported")
    return candles


def _required_evidence(
    paths: list[str],
    *,
    required: set[str],
    raw_inputs: dict[str, Any],
) -> None:
    if len(paths) != len(set(paths)) or not required.issubset(paths):
        raise Stage0EvidenceInsufficient("stage0_factor_evidence_incomplete")
    for path in paths:
        _path_value(raw_inputs, path)


def _factor_evidence_supports(
    factor: FactorName,
    direction: PriceAcceptanceDirection,
    evidence: list[str],
    raw_inputs: dict[str, Any],
) -> bool:
    for path in evidence:
        _validate_evidence_source(factor, path)

    if factor == FactorName.PRICE_OPENING_STRUCTURE:
        try:
            _validate_acceptance_sequence(evidence, raw_inputs, direction)
        except Stage0EvidenceInsufficient:
            return False
        return True

    if factor == FactorName.BREADTH:
        required = {
            "raw_inputs.breadth.data.nifty.advances",
            "raw_inputs.breadth.data.nifty.declines",
        }
        if not required.issubset(evidence):
            return False
        _required_evidence(evidence, required=required, raw_inputs=raw_inputs)
        breadth = raw_inputs["breadth"]["data"]["nifty"]
        advances, declines = breadth.get("advances"), breadth.get("declines")
        if not _finite_number(advances) or not _finite_number(declines):
            raise Stage0EvidenceInsufficient("stage0_breadth_values_invalid")
        supports = (
            advances > declines
            if direction == PriceAcceptanceDirection.UPSIDE
            else declines > advances
        )
        return supports

    if factor == FactorName.VIX_CONFIRMATION:
        required = {
            "raw_inputs.india_vix.data.open",
            "raw_inputs.india_vix.data.current",
            "raw_inputs.india_vix.data.timestamp",
        }
        sequence_paths = [
            path for path in evidence if _CANDLE_PATH.fullmatch(path)
        ]
        if not required.issubset(evidence):
            return False
        vix = raw_inputs.get("india_vix", {}).get("data")
        if not isinstance(vix, dict) or not all(
            _finite_number(vix.get(field)) for field in ("open", "current")
        ):
            raise Stage0EvidenceInsufficient("stage0_vix_values_invalid")
        try:
            sequence = _validate_acceptance_sequence(
                sequence_paths,
                raw_inputs,
                direction,
            )
        except Stage0EvidenceInsufficient:
            return False
        vix_timestamp = vix.get("timestamp")
        if isinstance(vix_timestamp, str):
            try:
                vix_timestamp = datetime.fromisoformat(vix_timestamp)
            except ValueError:
                try:
                    vix_timestamp = datetime.strptime(
                        vix_timestamp,
                        "%d-%b-%Y %H:%M",
                    ).replace(tzinfo=ZoneInfo("Asia/Kolkata"))
                except ValueError:
                    vix_timestamp = None
        last_candle_timestamp = sequence[-1]["timestamp"]
        if isinstance(last_candle_timestamp, str):
            last_candle_timestamp = datetime.fromisoformat(last_candle_timestamp)
        if (
            not isinstance(vix_timestamp, datetime)
            or vix_timestamp.tzinfo is None
            or vix_timestamp.utcoffset() is None
            or vix_timestamp < last_candle_timestamp
        ):
            return False
        supports = (
            vix["current"] <= vix["open"]
            if direction == PriceAcceptanceDirection.UPSIDE
            else vix["current"] > vix["open"]
        )
        return supports

    if factor == FactorName.BANKNIFTY_CONFIRMATION:
        return False

    if factor == FactorName.SECTOR_PARTICIPATION:
        observations = raw_inputs.get("sectors", {}).get("data", {}).get(
            "observations"
        )
        if not isinstance(observations, list) or not observations:
            raise Stage0EvidenceInsufficient("stage0_sector_data_unavailable")
        required: set[str] = set()
        symbols: set[str] = set()
        aligned = 0
        for index, item in enumerate(observations):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("symbol"), str)
                or not _finite_number(item.get("change_percent"))
            ):
                raise Stage0EvidenceInsufficient("stage0_sector_data_invalid")
            symbol_path = f"raw_inputs.sectors.data.observations.{index}.symbol"
            change_path = (
                f"raw_inputs.sectors.data.observations.{index}.change_percent"
            )
            required.update((symbol_path, change_path))
            symbols.add(item["symbol"])
            if (
                direction == PriceAcceptanceDirection.UPSIDE
                and item["change_percent"] > 0
            ) or (
                direction == PriceAcceptanceDirection.DOWNSIDE
                and item["change_percent"] < 0
            ):
                aligned += 1
        if len(symbols) != len(observations):
            raise Stage0EvidenceInsufficient("stage0_sector_symbols_duplicated")
        if not required.issubset(evidence):
            return False
        _required_evidence(evidence, required=required, raw_inputs=raw_inputs)
        return aligned >= 2
    return False


def validate_stage0_output(
    output_text: str,
    *,
    raw_inputs: dict[str, Any],
    preflight: Stage0PreflightReport,
    analysis_date: Optional[date] = None,
) -> Stage0ReasoningOutput:
    try:
        output = Stage0ReasoningOutput.model_validate_json(output_text)
    except ValidationError as exc:
        sanitized_errors = [
            {"location": list(error["loc"]), "type": error["type"]}
            for error in exc.errors(include_url=False)
        ]
        raise Stage0ReasoningError(
            "stage0_response_schema_invalid",
            response_record={"validation_errors": sanitized_errors},
        ) from None

    if (
        preflight.outcome.value != "READY_FOR_REASONING"
        or not preflight.reasoning_allowed
        or not raw_inputs
    ):
        raise Stage0ReasoningError("stage0_preflight_not_ready")

    expected_date = analysis_date or preflight.execution_timestamp.astimezone(
        ZoneInfo("Asia/Kolkata")
    ).date()
    if output.analysis_date != expected_date:
        raise Stage0ReasoningError("stage0_analysis_date_mismatch")

    mandatory_data_insufficient = (
        output.mandatory_data_sufficiency == "INSUFFICIENT"
        or bool(output.missing_mandatory_inputs)
    )
    derived_assessment_insufficient = (
        output.opening_gap_assessment.status
        == Stage0AssessmentStatus.DATA_INSUFFICIENT
        or output.opening_range_assessment.status
        == Stage0AssessmentStatus.DATA_INSUFFICIENT
    )
    if mandatory_data_insufficient:
        if (
            output.stage0_status != Stage0Status.FAIL
            or output.stage1_handoff != Stage1Handoff.STOP
            or output.market_type is not None
            or output.buyer_score is not None
            or output.seller_score is not None
            or output.market_score is not None
        ):
            raise Stage0ReasoningError("stage0_insufficient_decision_inconsistent")
        raise Stage0EvidenceInsufficient("stage0_mandatory_data_insufficient")
    if derived_assessment_insufficient:
        raise Stage0EvidenceInsufficient("stage0_mandatory_data_insufficient")

    if (
        output.buyer_score is None
        or output.seller_score is None
        or output.market_type is None
    ):
        raise Stage0ReasoningError("stage0_sufficient_response_incomplete")

    required_factors = tuple(FactorName)
    actual_factors = tuple(item.factor for item in output.factor_assessments)
    if actual_factors != required_factors:
        raise Stage0ReasoningError("stage0_factor_set_invalid")
    for factor in output.factor_assessments:
        if (
            not factor.buyer_explanation.strip()
            or not factor.seller_explanation.strip()
            or not factor.buyer_evidence
            or not factor.seller_evidence
            or any(not item.strip() for item in (*factor.buyer_evidence, *factor.seller_evidence))
        ):
            raise Stage0ReasoningError("stage0_factor_assessment_incomplete")
    for assessment in (
        output.opening_gap_assessment,
        output.opening_range_assessment,
    ):
        if not assessment.explanation.strip() or not assessment.evidence or any(
            not item.strip() for item in assessment.evidence
        ):
            raise Stage0ReasoningError("stage0_market_assessment_incomplete")
    if not output.price_acceptance.explanation.strip():
        raise Stage0ReasoningError("stage0_price_acceptance_incomplete")
    if output.price_acceptance.direction != PriceAcceptanceDirection.NONE and (
        not output.price_acceptance.evidence
        or any(not item.strip() for item in output.price_acceptance.evidence)
    ):
        raise Stage0ReasoningError("stage0_price_acceptance_evidence_missing")
    evidence_groups = [
        evidence
        for factor in output.factor_assessments
        for evidence in (factor.buyer_evidence, factor.seller_evidence)
    ] + [
        output.opening_gap_assessment.evidence,
        output.opening_range_assessment.evidence,
        output.price_acceptance.evidence,
    ]
    _validate_response_evidence(raw_inputs, evidence_groups)
    buyer_score = output.buyer_score
    seller_score = output.seller_score
    if buyer_score != sum(
        item.buyer == FactorResult.PASS for item in output.factor_assessments
    ):
        raise Stage0ReasoningError("stage0_buyer_score_inconsistent")
    if seller_score != sum(
        item.seller == FactorResult.PASS for item in output.factor_assessments
    ):
        raise Stage0ReasoningError("stage0_seller_score_inconsistent")

    if buyer_score >= 3 and seller_score < 3:
        expected_market_type = MarketType.BUYER_DAY
        expected_market_score = buyer_score
        acceptance_passes = output.price_acceptance.direction == PriceAcceptanceDirection.UPSIDE
    elif seller_score >= 3 and buyer_score < 3:
        expected_market_type = MarketType.SELLER_DAY
        expected_market_score = seller_score
        acceptance_passes = output.price_acceptance.direction == PriceAcceptanceDirection.DOWNSIDE
    elif buyer_score < 3 and seller_score < 3:
        expected_market_type = MarketType.NEUTRAL
        expected_market_score = None
        acceptance_passes = False
    else:
        expected_market_type = MarketType.CONFLICTED
        expected_market_score = None
        acceptance_passes = False

    if acceptance_passes:
        direction = output.price_acceptance.direction
        if not _factor_evidence_supports(
            FactorName.PRICE_OPENING_STRUCTURE,
            direction,
            output.price_acceptance.evidence,
            raw_inputs,
        ):
            raise Stage0EvidenceInsufficient(
                "stage0_price_acceptance_unsupported"
            )
        for factor in output.factor_assessments:
            buyer_supported = _factor_evidence_supports(
                factor.factor,
                PriceAcceptanceDirection.UPSIDE,
                factor.buyer_evidence,
                raw_inputs,
            )
            seller_supported = _factor_evidence_supports(
                factor.factor,
                PriceAcceptanceDirection.DOWNSIDE,
                factor.seller_evidence,
                raw_inputs,
            )
            if (
                buyer_supported != (factor.buyer == FactorResult.PASS)
                or seller_supported != (factor.seller == FactorResult.PASS)
            ):
                raise Stage0EvidenceInsufficient(
                    "stage0_factor_evidence_unsupported"
                )

    expected_status = Stage0Status.PASS if acceptance_passes else Stage0Status.FAIL
    expected_handoff = (
        Stage1Handoff.PROCEED
        if expected_status == Stage0Status.PASS
        else Stage1Handoff.STOP
    )
    if (
        output.market_type != expected_market_type
        or output.market_score != expected_market_score
        or output.stage0_status != expected_status
        or output.stage1_handoff != expected_handoff
    ):
        raise Stage0ReasoningError("stage0_decision_inconsistent")
    if len(output.market_summary) != 5 or any(
        not summary.strip() for summary in output.market_summary
    ):
        raise Stage0ReasoningError("stage0_market_summary_invalid")
    return output


class Stage0OpenAIClient:
    def __init__(self, *, api_key: str, model: str, timeout_seconds: int) -> None:
        self._api_key = api_key
        self.model = model.strip()
        self.timeout_seconds = timeout_seconds

    def create_response(self, request_body: dict[str, Any]) -> dict[str, Any]:
        if not self._api_key:
            raise Stage0ReasoningError("openai_api_key_missing")
        if not self.model:
            raise Stage0ReasoningError("openai_model_missing")
        if self.timeout_seconds <= 0:
            raise Stage0ReasoningError("openai_timeout_invalid")

        try:
            response = requests.post(
                OPENAI_RESPONSES_URL,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json=request_body,
                timeout=self.timeout_seconds,
                allow_redirects=False,
            )
        except requests.Timeout:
            raise Stage0ReasoningError("openai_timeout") from None
        except requests.RequestException:
            raise Stage0ReasoningError("openai_request_failed") from None

        response_record = {
            "http_status": response.status_code,
            "request_id": response.headers.get("x-request-id"),
        }
        if not 200 <= response.status_code < 300:
            raise Stage0ReasoningError(
                "openai_api_error",
                http_status=response.status_code,
                response_record=response_record,
            )
        try:
            response_body = response.json()
        except requests.JSONDecodeError:
            raise Stage0ReasoningError(
                "openai_response_invalid_json",
                http_status=response.status_code,
                response_record=response_record,
            ) from None
        if not isinstance(response_body, dict):
            raise Stage0ReasoningError(
                "openai_response_invalid_envelope",
                http_status=response.status_code,
                response_record=response_record,
            )

        response_record.update(
            {
                "response_id": response_body.get("id"),
                "model": response_body.get("model"),
                "status": response_body.get("status"),
                "body": response_body,
            }
        )
        if response_body.get("status") != "completed":
            raise Stage0ReasoningError(
                "openai_response_not_completed",
                http_status=response.status_code,
                response_record=response_record,
            )
        output_text = _extract_output_text(response_body)
        if output_text is None:
            raise Stage0ReasoningError(
                "openai_response_output_missing",
                http_status=response.status_code,
                response_record=response_record,
            )
        response_record["output_text"] = output_text
        return response_record


def _extract_output_text(response_body: dict[str, Any]) -> Optional[str]:
    fragments = []
    for item in response_body.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = content.get("text")
                if isinstance(text, str):
                    fragments.append(text)
            elif isinstance(content, dict) and content.get("type") == "refusal":
                return None
    return "".join(fragments) if fragments else None


def build_stage0_request(
    *,
    run_id: str,
    context: StageSopContext,
    raw_inputs: dict[str, Any],
    model: str,
    session: Optional[dict[str, Any]] = None,
) -> tuple[str, datetime, dict[str, Any]]:
    requested_at = datetime.now(timezone.utc)
    request_id = str(uuid4())
    rendered_context = context.render()
    analysis_date = session.get("trading_date") if session else None
    request_body = {
        "model": model,
        "store": False,
        "instructions": rendered_context,
        "input": json.dumps(
            {
                "stage": Stage.STAGE_0.value,
                "analysis_date": analysis_date,
                "session": session,
                "response_guidance": (
                    "Apply only the supplied Stage 0 SOP context. Assess the supplied "
                    "raw data where possible. Do not invent missing values, time "
                    "windows, thresholds, or indicators. Use raw_inputs paths in the "
                    "evidence arrays. If mandatory evidence cannot be established, "
                    "report INSUFFICIENT and STOP."
                ),
                "raw_inputs": raw_inputs,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ),
        "text": {
            "format": {
                "type": "json_schema",
                "name": "nexus_stage0_reasoning",
                "strict": True,
                "schema": stage0_json_schema(),
            }
        },
        "max_output_tokens": 4096,
    }
    request_record = {
        "schema_version": "stage0_reasoning_request_v1",
        "run_id": run_id,
        "stage": Stage.STAGE_0.value,
        "request_id": request_id,
        "requested_at_utc": requested_at.isoformat(),
        "analysis_date": analysis_date,
        "model": model,
        "context_id": context.context_id,
        "context_version": context.context_version,
        "sop_version": context.sop_version,
        "sop_sha256": context.sop_sha256,
        "context_sha256": hashlib.sha256(
            rendered_context.encode("utf-8")
        ).hexdigest(),
        "request_body": request_body,
    }
    return request_id, requested_at, request_record


def build_reasoning_result(
    *,
    output: Stage0ReasoningOutput,
    request_id: str,
    requested_at: datetime,
    model: str,
    context: StageSopContext,
    response_record: dict[str, Any],
) -> Stage0ReasoningResult:
    return Stage0ReasoningResult(
        output=output,
        request_id=request_id,
        requested_at_utc=requested_at,
        received_at_utc=datetime.now(timezone.utc),
        model=model,
        context_id=context.context_id,
        context_version=context.context_version,
        context_sha256=hashlib.sha256(
            context.render().encode("utf-8")
        ).hexdigest(),
        response_id=response_record.get("response_id"),
    )
