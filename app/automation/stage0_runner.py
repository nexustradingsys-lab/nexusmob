import logging
from datetime import datetime, timezone
from typing import Optional

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.acquisition.stage0 import Stage0Acquisition
from app.auth.zerodha import KiteAuthenticationError, KiteAuthSession
from app.automation.run_manager import RunManager
from app.automation.schemas import RunStatus, StageStatus
from app.automation.stage0_preflight import (
    PreflightOutcome,
    SessionContext,
    Stage0PreflightReport,
    evaluate_stage0_preflight,
    failed_stage0_preflight,
)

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


def _finish_data_insufficient(
    manager: RunManager,
    run_id: str,
    report: Stage0PreflightReport,
) -> None:
    blocking_inputs = [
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
    manager.write_json_artifact(
        run_id,
        "Stage_0/decision.json",
        {
            "schema_version": "stage0_decision_v1",
            "run_id": run_id,
            "stage": "STAGE_0",
            "outcome": "DATA_INSUFFICIENT",
            "market_score": None,
            "stage1_direction": "NOT_EVALUATED",
            "blocking_inputs": blocking_inputs,
            "blocking_reasons": report.blocking_reasons,
            "reasoning_performed": False,
        },
    )
    manager.update_stage_status(run_id, "STAGE_0", StageStatus.COMPLETED)
    manager.mark_stage_skipped(run_id, "STAGE_1")
    manager.mark_stage_skipped(run_id, "STAGE_2")
    manager.complete_run(run_id, RunStatus.NO_TRADE)


def run_stage0_preflight(
    manager: RunManager,
    run_id: str,
    auth_session: KiteAuthSession,
    *,
    session: Optional[SessionContext] = None,
) -> Stage0PreflightReport:
    with manager.lock_run(run_id, blocking=False):
        metadata = manager.get_run(run_id)
        if (
            metadata.status != RunStatus.CREATED
            or metadata.stage_status.STAGE_0 != StageStatus.NOT_STARTED
        ):
            raise ValueError("Stage 0 preflight can only run once on a newly created run.")

        manager.update_stage_status(run_id, "STAGE_0", StageStatus.RUNNING)
        acquisition: Optional[dict] = None
        acquisition_saved = False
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
            report = evaluate_stage0_preflight(
                run_id,
                acquisition,
                session=session,
            )
            _persist_report(manager, run_id, report)
            preflight_saved = True

            if report.outcome == PreflightOutcome.DATA_INSUFFICIENT:
                _finish_data_insufficient(manager, run_id, report)
            elif report.outcome == PreflightOutcome.TECHNICAL_FAILED:
                code = (
                    report.technical_errors[0].code
                    if report.technical_errors
                    else "stage0_acquisition_failed"
                )
                _persist_failure(manager, run_id, report, code=code)
                manager.mark_run_failed(run_id, code, stage="STAGE_0")
            return report
        except KiteAuthenticationError as exc:
            code = "kite_authentication_failed"
            report = failed_stage0_preflight(run_id, code)
            if not preflight_saved:
                _persist_report(manager, run_id, report)
            _persist_failure(
                manager,
                run_id,
                report,
                code=code,
                exception_type=type(exc).__name__,
            )
            manager.mark_run_failed(run_id, code, stage="STAGE_0")
            logger.warning(
                "Stage 0 preflight failed run_id=%s code=%s exception_type=%s",
                run_id,
                code,
                type(exc).__name__,
            )
            return report
        except Exception as exc:
            code = "stage0_execution_failed"
            report = failed_stage0_preflight(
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
                    acquisition_saved = True
                except Exception:
                    logger.error(
                        "Stage 0 acquisition artifact could not be preserved run_id=%s",
                        run_id,
                    )
            if not preflight_saved:
                _persist_report(manager, run_id, report)
            _persist_failure(
                manager,
                run_id,
                report,
                code=code,
                exception_type=type(exc).__name__,
            )
            manager.mark_run_failed(run_id, code, stage="STAGE_0")
            logger.error(
                "Stage 0 preflight failed run_id=%s code=%s exception_type=%s",
                run_id,
                code,
                type(exc).__name__,
            )
            return report
