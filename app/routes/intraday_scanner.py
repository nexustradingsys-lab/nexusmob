from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth.private_client import private_auth_client
from app.auth.zerodha import KiteAuthenticationError
from app.intraday_scanner.adapter import ScannerAuthenticationError
from app.intraday_scanner.schemas import ScannerHistory, ScannerRunStart, ScannerStatus
from app.intraday_scanner.service import (
    ScannerMarketClosedError,
    ScannerRunNotFoundError,
    ScannerService,
    ScannerServiceError,
)


router = APIRouter(
    prefix="/api/intraday-scanner",
    tags=["intraday scanner"],
)


def _service(request: Request) -> ScannerService:
    service = getattr(request.app.state, "intraday_scanner_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Intraday scanner is unavailable.")
    return service


@router.post(
    "/run",
    response_model=ScannerRunStart,
    dependencies=[Depends(private_auth_client)],
)
def start_scan(request: Request) -> dict[str, Any]:
    auth_session = getattr(request.app.state, "kite_auth", None)
    provider = getattr(request.app.state, "kite_provider", None)
    if auth_session is None:
        raise HTTPException(status_code=503, detail="Kite authentication is unavailable.")
    if provider is None:
        raise HTTPException(status_code=503, detail="Kite market data is unavailable.")
    try:
        return _service(request).start(auth_session, provider)
    except (KiteAuthenticationError, ScannerAuthenticationError):
        raise HTTPException(
            status_code=401,
            detail="The Nexus Kite session is missing or expired; authenticate through Nexus Mobile.",
        ) from None
    except ScannerMarketClosedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "market_status": exc.market_status},
        ) from None
    except ScannerServiceError:
        raise HTTPException(status_code=503, detail="The intraday scanner could not be started.") from None


@router.get(
    "/status",
    response_model=ScannerStatus,
    dependencies=[Depends(private_auth_client)],
)
def scanner_status(request: Request) -> dict[str, Any]:
    try:
        return _service(request).status()
    except ScannerServiceError:
        raise HTTPException(status_code=503, detail="Scanner status is unavailable.") from None


@router.get("/latest", dependencies=[Depends(private_auth_client)])
def latest_scan(request: Request) -> dict[str, Any]:
    try:
        return _service(request).latest()
    except ScannerRunNotFoundError:
        raise HTTPException(status_code=404, detail="No completed scanner run is available.") from None
    except ScannerServiceError:
        raise HTTPException(status_code=503, detail="Scanner results are unavailable.") from None


@router.get(
    "/history",
    response_model=ScannerHistory,
    dependencies=[Depends(private_auth_client)],
)
def scanner_history(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    try:
        return _service(request).history(limit=limit, offset=offset)
    except ScannerServiceError:
        raise HTTPException(status_code=503, detail="Scanner history is unavailable.") from None


@router.get("/history/{run_id}", dependencies=[Depends(private_auth_client)])
def scanner_run_history(run_id: str, request: Request) -> dict[str, Any]:
    try:
        return _service(request).get_run(run_id)
    except ScannerRunNotFoundError:
        raise HTTPException(status_code=404, detail="Scanner run was not found.") from None
    except ScannerServiceError:
        raise HTTPException(status_code=503, detail="Scanner history is unavailable.") from None
