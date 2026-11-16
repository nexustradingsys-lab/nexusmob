from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request, status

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


@router.post("/runs", response_model=RunMetadata, status_code=status.HTTP_201_CREATED)
def create_run(request: Request):
    try:
        return _manager(request).create_run()
    except RunManagerError as exc:
        _raise_http_error(exc)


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
