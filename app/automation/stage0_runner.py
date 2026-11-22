import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.acquisition.stage0 import Stage0Acquisition
from app.auth.zerodha import KiteAuthenticationError, KiteAuthSession
from app.automation.run_manager import RunManager
from app.automation.schemas import RunStatus, StageStatus
from app.automation.sop_context import SopContextProvider, Stage, StageSopContext
from app.automation.stage0_preflight import (
    PreflightOutcome,
    SessionContext,
    Stage0PreflightReport,
    evaluate_stage0_preflight,
    failed_stage0_preflight,
    infer_stage0_session_context,
)
from app.automation.stage0_reasoning import (
    MarketType,
    Stage0AnalysisResult,
    Stage0Decision,
    Stage0EvidenceInsufficient,
    Stage0OpenAIClient,
    Stage0ReasoningError,
    Stage0ReasoningResult,
    Stage0Status,
    Stage1Handoff,
    build_reasoning_result,
    build_stage0_request,
    validate_stage0_output,
)
from app.config import settings


logger = logging.getLogger(__name__)


def _persist_report(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
) -> None:
    manager.write_json_artifact(
        run_id,
        "Stage_0/preflight.json",
        report.model_dump(mode="json"),
    )


def _persist_failure(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
    *,
    code: str,
    exception_type: Optional[str] = None,
) -> None:
    manager.write_json_artifact(
        run_id,
        "Stage_0/failure.json",
        {
            "schema_version": "stage0_failure_v1",
            "run_id": run_id,
            "stage": "STAGE_0",
            "code": code,
            "exception_type": exception_type,
            "technical_errors": [
                item.model_dump(mode="json") for item in report.technical_errors
            ],
        },
    )


def _blocking_inputs(report: Stage0PreflightReport) -> list[dict[str, Any]]:
    return [
        {
            "label": item.label,
            "status": item.status.value,
            "reason": item.reason,
            "source_timestamp": item.source_timestamp,
        }
        for item in report.inputs
        if item.mandatory
        and item.blocks_reasoning
        and (item.status.value != "PRESENT" or item.additional_findings)
    ]


def _finish_data_insufficient(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
) -> Stage0Decision:
    _persist_not_attempted_reasoning(
        manager,
        run_id,
        "stage0_data_insufficient",
    )
    decision = Stage0Decision(
        run_id=run_id,
        outcome="DATA_INSUFFICIENT",
        stage1_direction="NOT_EVALUATED",
        stage1_handoff=Stage1Handoff.STOP,
        blocking_inputs=_blocking_inputs(report),
        blocking_reasons=report.blocking_reasons,
        reasoning_performed=False,
    )
    manager.write_json_artifact(
        run_id,
        "Stage_0/decision.json",
        decision.model_dump(mode="json"),
    )
    manager.update_stage_status(run_id, "STAGE_0", StageStatus.COMPLETED)
    manager.mark_stage_skipped(run_id, "STAGE_1")
    manager.mark_stage_skipped(run_id, "STAGE_2")
    manager.complete_run(run_id, RunStatus.NO_TRADE)
    return decision


def _analysis_result(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
    *,
    decision: Optional[Stage0Decision] = None,
    reasoning: Optional[Stage0ReasoningResult] = None,
    failure_code: Optional[str] = None,
) -> Stage0AnalysisResult:
    return Stage0AnalysisResult(
        run_id=run_id,
        preflight=report,
        reasoning=reasoning,
        decision=decision,
        run_status=manager.get_run(run_id).status,
        failure_code=failure_code,
    )


def _persist_reasoning_response(
    manager: RunManager,
    run_id: str,
    request_id: Optional[str],
    response_record: Optional[dict[str, Any]],
    *,
    status: str,
    code: Optional[str] = None,
) -> None:
    manager.write_json_artifact(
        run_id,
        "Stage_0/reasoning-response.json",
        {
            "schema_version": "stage0_reasoning_response_v1",
            "run_id": run_id,
            "stage": "STAGE_0",
            "request_id": request_id,
            "received_at_utc": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "code": code,
            "response": response_record,
        },
    )


def _persist_validation(
    manager: RunManager,
    run_id: str,
    *,
    status: str,
    code: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> None:
    manager.write_json_artifact(
        run_id,
        "Stage_0/reasoning-validation.json",
        {
            "schema_version": "stage0_reasoning_validation_v1",
            "run_id": run_id,
            "stage": "STAGE_0",
            "validated_at_utc": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "code": code,
            "details": details or {},
        },
    )


def _persist_not_attempted_reasoning(
    manager: RunManager,
    run_id: str,
    code: str,
) -> None:
    artifacts = {item.name for item in manager.list_artifacts(run_id)}
    if "Stage_0/reasoning-response.json" not in artifacts:
        _persist_reasoning_response(
            manager,
            run_id,
            None,
            None,
            status="NOT_ATTEMPTED",
            code=code,
        )
    if "Stage_0/reasoning-validation.json" not in artifacts:
        _persist_validation(
            manager,
            run_id,
            status="NOT_RUN",
            code=code,
        )


def _fail_reasoning(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
    *,
    code: str,
    request_id: Optional[str],
    response_record: Optional[dict[str, Any]],
    response_saved: bool,
    validation_saved: bool,
    validation_attempted: bool,
    validation_details: Optional[dict[str, Any]] = None,
) -> Stage0AnalysisResult:
    if not response_saved:
        _persist_reasoning_response(
            manager,
            run_id,
            request_id,
            response_record,
            status="FAILED",
            code=code,
        )
    if not validation_saved:
        _persist_validation(
            manager,
            run_id,
            status="FAILED" if validation_attempted else "NOT_RUN",
            code=code,
            details=validation_details,
        )
    _persist_failure(manager, run_id, report, code=code)
    manager.mark_run_failed(run_id, code, stage="STAGE_0")
    logger.warning("Stage 0 reasoning failed run_id=%s code=%s", run_id, code)
    return _analysis_result(manager, run_id, report, failure_code=code)


def _finish_evidence_insufficient(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
    *,
    code: str,
) -> Stage0AnalysisResult:
    _persist_validation(
        manager,
        run_id,
        status="INSUFFICIENT_EVIDENCE",
        code=code,
        details={"evidence_status": "INSUFFICIENT"},
    )
    decision = Stage0Decision(
        run_id=run_id,
        outcome="DATA_INSUFFICIENT",
        stage1_direction="NOT_EVALUATED",
        stage1_handoff=Stage1Handoff.STOP,
        blocking_reasons=["stage0_evidence_insufficient"],
        reasoning_performed=True,
    )
    manager.write_json_artifact(
        run_id,
        "Stage_0/decision.json",
        decision.model_dump(mode="json"),
    )
    manager.update_stage_status(run_id, "STAGE_0", StageStatus.COMPLETED)
    manager.mark_stage_skipped(run_id, "STAGE_1")
    manager.mark_stage_skipped(run_id, "STAGE_2")
    manager.complete_run(run_id, RunStatus.NO_TRADE)
    return _analysis_result(
        manager,
        run_id,
        report,
        decision=decision,
        failure_code=code,
    )


def _default_context_provider() -> SopContextProvider:
    return SopContextProvider()


def _default_reasoning_client() -> Stage0OpenAIClient:
    return Stage0OpenAIClient(
        api_key=settings.openai_api_key,
        model=settings.openai_model,
        timeout_seconds=settings.openai_timeout_seconds,
    )


def _run_reasoning(
    manager: RunManager,
    run_id: str,
    acquisition: dict[str, Any],
    report: Stage0PreflightReport,
    *,
    session: Optional[SessionContext],
    context_provider: Optional[SopContextProvider],
    reasoning_client: Optional[Stage0OpenAIClient],
) -> Stage0AnalysisResult:
    if (
        report.outcome != PreflightOutcome.READY_FOR_REASONING
        or not report.reasoning_allowed
    ):
        code = "stage0_preflight_not_ready"
        _persist_not_attempted_reasoning(manager, run_id, code)
        _persist_failure(manager, run_id, report, code=code)
        manager.mark_run_failed(run_id, code, stage="STAGE_0")
        return _analysis_result(manager, run_id, report, failure_code=code)

    active_context_provider = context_provider or _default_context_provider()
    context: StageSopContext = active_context_provider.get_context(Stage.STAGE_0)
    if context.stage != Stage.STAGE_0 or context.sop_version != "6.0":
        raise Stage0ReasoningError("stage0_context_invalid")
    raw_inputs = acquisition.get("raw_inputs")
    if not isinstance(raw_inputs, dict):
        raise Stage0ReasoningError("stage0_raw_inputs_invalid")

    client = reasoning_client or _default_reasoning_client()
    request_id, requested_at, request_record = build_stage0_request(
        run_id=run_id,
        context=context,
        raw_inputs=raw_inputs,
        model=client.model,
        session=session.model_dump(mode="json") if session else None,
    )
    manager.write_json_artifact(
        run_id,
        "Stage_0/reasoning-request.json",
        request_record,
    )

    response_record: Optional[dict[str, Any]] = None
    response_saved = False
    validation_saved = False
    validation_attempted = False
    try:
        response_record = client.create_response(request_record["request_body"])
        _persist_reasoning_response(
            manager,
            run_id,
            request_id,
            response_record,
            status="RECEIVED",
        )
        response_saved = True
        validation_attempted = True
        output = validate_stage0_output(
            response_record["output_text"],
            raw_inputs=raw_inputs,
            preflight=report,
            analysis_date=session.trading_date if session else None,
        )
        _persist_validation(
            manager,
            run_id,
            status="VALID",
            details={"stage0_status": output.stage0_status.value},
        )
        validation_saved = True
        reasoning = build_reasoning_result(
            output=output,
            request_id=request_id,
            requested_at=requested_at,
            model=client.model,
            context=context,
            response_record=response_record,
        )
        manager.write_json_artifact(
            run_id,
            "Stage_0/reasoning.json",
            reasoning.model_dump(mode="json"),
        )

        if output.stage0_status != Stage0Status.PASS:
            direction = "NOT_EVALUATED"
        elif output.market_type == MarketType.BUYER_DAY:
            direction = "LONG"
        elif output.market_type == MarketType.SELLER_DAY:
            direction = "SHORT"
        else:
            direction = "NOT_EVALUATED"
        decision = Stage0Decision(
            run_id=run_id,
            outcome=output.stage0_status.value,
            market_type=output.market_type,
            buyer_score=output.buyer_score,
            seller_score=output.seller_score,
            market_score=output.market_score,
            stage1_direction=direction,
            stage1_handoff=output.stage1_handoff,
            blocking_reasons=(
                []
                if output.stage0_status == Stage0Status.PASS
                else ["Stage 0 decision is STOP."]
            ),
            reasoning_performed=True,
        )
        manager.write_json_artifact(
            run_id,
            "Stage_0/decision.json",
            decision.model_dump(mode="json"),
        )

        manager.update_stage_status(run_id, "STAGE_0", StageStatus.COMPLETED)
        if output.stage0_status == Stage0Status.PASS:
            manager.update_run_status(
                run_id,
                RunStatus.AWAITING_STAGE_1,
                current_stage="STAGE_1",
            )
        else:
            manager.mark_stage_skipped(run_id, "STAGE_1")
            manager.mark_stage_skipped(run_id, "STAGE_2")
            manager.complete_run(run_id, RunStatus.NO_TRADE)
        return _analysis_result(
            manager,
            run_id,
            report,
            decision=decision,
            reasoning=reasoning,
        )
    except Stage0EvidenceInsufficient as exc:
        return _finish_evidence_insufficient(
            manager,
            run_id,
            report,
            code=exc.code,
        )
    except Stage0ReasoningError as exc:
        details = (
            exc.response_record
            if isinstance(exc.response_record, dict)
            else None
        )
        return _fail_reasoning(
            manager,
            run_id,
            report,
            code=exc.code,
            request_id=request_id,
            response_record=response_record or exc.response_record,
            response_saved=response_saved,
            validation_saved=validation_saved,
            validation_attempted=validation_attempted,
            validation_details=details if validation_attempted else None,
        )
    except Exception as exc:
        code = "stage0_reasoning_failed"
        logger.error(
            "Stage 0 reasoning failed run_id=%s code=%s exception_type=%s",
            run_id,
            code,
            type(exc).__name__,
        )
        return _fail_reasoning(
            manager,
            run_id,
            report,
            code=code,
            request_id=request_id,
            response_record=response_record,
            response_saved=response_saved,
            validation_saved=validation_saved,
            validation_attempted=validation_attempted,
        )


def run_stage0_analysis(
    manager: RunManager,
    run_id: str,
    auth_session: KiteAuthSession,
    *,
    session: Optional[SessionContext] = None,
    context_provider: Optional[SopContextProvider] = None,
    reasoning_client: Optional[Stage0OpenAIClient] = None,
) -> Stage0AnalysisResult:
    with manager.lock_run(run_id, blocking=False):
        metadata = manager.get_run(run_id)
        if (
            metadata.status != RunStatus.CREATED
            or metadata.stage_status.STAGE_0 != StageStatus.NOT_STARTED
        ):
            raise ValueError("Stage 0 analysis can only run once on a newly created run.")

        manager.update_stage_status(run_id, "STAGE_0", StageStatus.RUNNING)
        acquisition: Optional[dict[str, Any]] = None
        acquisition_saved = False
        preflight: Optional[Stage0PreflightReport] = None
        preflight_saved = False
        try:
            client = auth_session.create_kite_client(verify_profile=True)
            provider = ZerodhaMarketDataProvider(client)
            provider.refresh_instruments()
            acquisition = Stage0Acquisition(provider).acquire()
            manager.write_json_artifact(
                run_id,
                "Stage_0/acquisition.json",
                acquisition,
            )
            acquisition_saved = True
            active_session = session or infer_stage0_session_context(acquisition)
            preflight = evaluate_stage0_preflight(
                run_id,
                acquisition,
                session=active_session,
            )
            _persist_report(manager, run_id, preflight)
            preflight_saved = True
        except KiteAuthenticationError as exc:
            code = "kite_authentication_failed"
            preflight = failed_stage0_preflight(run_id, code)
            if not preflight_saved:
                _persist_report(manager, run_id, preflight)
            _persist_failure(
                manager,
                run_id,
                preflight,
                code=code,
                exception_type=type(exc).__name__,
            )
            manager.mark_run_failed(run_id, code, stage="STAGE_0")
            logger.warning(
                "Stage 0 analysis failed run_id=%s code=%s exception_type=%s",
                run_id,
                code,
                type(exc).__name__,
            )
            return _analysis_result(
                manager,
                run_id,
                preflight,
                failure_code=code,
            )
        except Exception as exc:
            code = "stage0_execution_failed"
            preflight = failed_stage0_preflight(
                run_id,
                code,
                acquisition_status=(
                    acquisition.get("status", "UNUSABLE")
                    if isinstance(acquisition, dict)
                    else "UNAVAILABLE"
                ),
            )
            if acquisition is not None and not acquisition_saved:
                try:
                    manager.write_json_artifact(
                        run_id,
                        "Stage_0/acquisition.json",
                        acquisition,
                    )
                except Exception:
                    logger.error(
                        "Stage 0 acquisition artifact could not be preserved run_id=%s",
                        run_id,
                    )
            if not preflight_saved:
                _persist_report(manager, run_id, preflight)
            _persist_failure(
                manager,
                run_id,
                preflight,
                code=code,
                exception_type=type(exc).__name__,
            )
            manager.mark_run_failed(run_id, code, stage="STAGE_0")
            logger.error(
                "Stage 0 analysis failed run_id=%s code=%s exception_type=%s",
                run_id,
                code,
                type(exc).__name__,
            )
            return _analysis_result(
                manager,
                run_id,
                preflight,
                failure_code=code,
            )

        if preflight.outcome == PreflightOutcome.DATA_INSUFFICIENT:
            decision = _finish_data_insufficient(manager, run_id, preflight)
            return _analysis_result(
                manager,
                run_id,
                preflight,
                decision=decision,
            )
        if preflight.outcome == PreflightOutcome.TECHNICAL_FAILED:
            code = (
                preflight.technical_errors[0].code
                if preflight.technical_errors
                else "stage0_acquisition_failed"
            )
            _persist_not_attempted_reasoning(manager, run_id, code)
            _persist_failure(manager, run_id, preflight, code=code)
            manager.mark_run_failed(run_id, code, stage="STAGE_0")
            return _analysis_result(
                manager,
                run_id,
                preflight,
                failure_code=code,
            )
        try:
            return _run_reasoning(
                manager,
                run_id,
                acquisition,
                preflight,
                session=active_session,
                context_provider=context_provider,
                reasoning_client=reasoning_client,
            )
        except Exception as exc:
            code = (
                exc.code
                if isinstance(exc, Stage0ReasoningError)
                else "stage0_reasoning_setup_failed"
            )
            _persist_not_attempted_reasoning(manager, run_id, code)
            _persist_failure(manager, run_id, preflight, code=code)
            manager.mark_run_failed(run_id, code, stage="STAGE_0")
            logger.error(
                "Stage 0 reasoning setup failed run_id=%s code=%s exception_type=%s",
                run_id,
                code,
                type(exc).__name__,
            )
            return _analysis_result(
                manager,
                run_id,
                preflight,
                failure_code=code,
            )


def run_stage0_preflight(
    manager: RunManager,
    run_id: str,
    auth_session: KiteAuthSession,
    *,
    session: Optional[SessionContext] = None,
) -> Stage0PreflightReport:
    return run_stage0_analysis(
        manager,
        run_id,
        auth_session,
        session=session,
    ).preflight
