import os
from ipaddress import ip_address
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError

from app.automation.run_manager import (
    InvalidRunIdError,
    RunLockError,
    RunManager,
    RunManagerError,
    RunNotFoundError,
    SopValidationError,
)
from app.automation.schemas import (
    ArtifactListing,
    RunListing,
    RunMetadata,
    RunStatus,
)
from app.automation.stage0_preflight import SessionContext
from app.automation.stage0_reasoning import Stage0AnalysisResult
from app.automation.stage0_runner import run_stage0_analysis


router = APIRouter(prefix="/automation", tags=["automation"])


def _manager(request: Request) -> RunManager:
    manager = getattr(request.app.state, "run_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="Automation subsystem is unavailable.")
    return manager


def _raise_http_error(error: RunManagerError) -> None:
    if isinstance(error, InvalidRunIdError):
        raise HTTPException(status_code=422, detail=str(error)) from error
    if isinstance(error, RunNotFoundError):
        raise HTTPException(status_code=404, detail=str(error)) from error
    if isinstance(error, RunLockError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    if isinstance(error, SopValidationError):
        raise HTTPException(status_code=503, detail="Active SOP validation failed.") from error
    raise HTTPException(status_code=500, detail="Automation operation failed.") from error


def _private_automation_client(request: Request) -> None:
    configured_proxy_values = [
        value.strip()
        for value in os.getenv("TAILSCALE_SERVE_PROXY_IPS", "").split(",")
        if value.strip()
    ]
    try:
        trusted_proxy_addresses = {
            ip_address(value) for value in configured_proxy_values
        }
    except ValueError:
        raise HTTPException(
            status_code=503,
            detail="Automation proxy configuration is invalid.",
        ) from None

    host = request.client.host if request.client else None
    try:
        address = ip_address(host) if host else None
    except (TypeError, ValueError):
        address = None
    if address is None:
        raise HTTPException(
            status_code=403,
            detail="Automation execution is available only to local/private clients.",
        ) from None
    if not (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address in trusted_proxy_addresses
    ):
        raise HTTPException(
            status_code=403,
            detail="Automation execution is available only to local/private clients.",
        )


@router.post("/runs", response_model=RunMetadata, status_code=status.HTTP_201_CREATED)
def create_run(request: Request):
    try:
        return _manager(request).create_run()
    except RunManagerError as exc:
        _raise_http_error(exc)


@router.post(
    "/runs/{run_id}/stage0/analyze",
    response_model=Stage0AnalysisResult,
)
@router.post(
    "/runs/{run_id}/stage0/preflight",
    response_model=Stage0AnalysisResult,
    deprecated=True,
)
def stage0_analysis(
    run_id: str,
    request: Request,
    _: None = Depends(_private_automation_client),
):
    manager = _manager(request)
    auth_session = getattr(request.app.state, "kite_auth", None)
    if auth_session is None:
        raise HTTPException(status_code=503, detail="Kite authentication is unavailable.")
    context_provider = getattr(request.app.state, "sop_context_provider", None)
    if context_provider is None:
        raise HTTPException(status_code=503, detail="SOP context is unavailable.")
    context_value = getattr(request.app.state, "stage0_session_context", None)
    try:
        session = (
            SessionContext.model_validate(context_value)
            if context_value is not None
            else None
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=503,
            detail="Trusted trading-session calendar context is invalid.",
        ) from exc
    try:
        return run_stage0_analysis(
            manager,
            run_id,
            auth_session,
            session=session,
            context_provider=context_provider,
        )
    except (RunManagerError, ValueError) as exc:
        if isinstance(exc, RunManagerError):
            _raise_http_error(exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/runs", response_model=list[RunListing])
def list_runs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status_filter: Optional[RunStatus] = Query(default=None, alias="status"),
):
    try:
        return _manager(request).list_runs(limit=limit, offset=offset, status=status_filter)
    except RunManagerError as exc:
        _raise_http_error(exc)


@router.get("/runs/{run_id}", response_model=RunMetadata)
def get_run(run_id: str, request: Request):
    try:
        return _manager(request).get_run(run_id)
    except RunManagerError as exc:
        _raise_http_error(exc)


@router.get("/runs/{run_id}/artifacts", response_model=ArtifactListing)
def list_run_artifacts(run_id: str, request: Request):
    manager = _manager(request)
    try:
        return ArtifactListing(run_id=run_id, artifacts=manager.list_artifacts(run_id))
    except RunManagerError as exc:
        _raise_http_error(exc)


@router.get("/health")
def automation_health(request: Request):
    return _manager(request).health()
