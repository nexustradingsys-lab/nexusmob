from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth.private_client import private_auth_client
from app.auth.zerodha import KiteAuthenticationError
from app.daily_scanner.adapter import DailyScannerAuthenticationError
from app.daily_scanner.schemas import (
    DailyScannerHistory,
    DailyScannerRunStart,
    DailyScannerStatus,
)
from app.daily_scanner.service import (
    DailyScannerMarketClosedError,
    DailyScannerRunLockedError,
    DailyScannerRunNotFoundError,
    DailyScannerService,
    DailyScannerServiceError,
)


router = APIRouter(prefix="/api/daily-scanner", tags=["daily scanner"])


def _service(request: Request) -> DailyScannerService:
    service = getattr(request.app.state, "daily_scanner_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Daily scanner is unavailable.")
    return service


@router.post("/run", response_model=DailyScannerRunStart, dependencies=[Depends(private_auth_client)])
def start_daily_scan(request: Request) -> dict[str, Any]:
    auth_session = getattr(request.app.state, "kite_auth", None)
    provider = getattr(request.app.state, "kite_provider", None)
    if auth_session is None:
        raise HTTPException(status_code=503, detail="Kite authentication is unavailable.")
    if provider is None:
        raise HTTPException(status_code=503, detail="Kite market data is unavailable.")
    try:
        return _service(request).start(auth_session, provider)
    except (KiteAuthenticationError, DailyScannerAuthenticationError):
        raise HTTPException(
            status_code=401,
            detail="The Nexus Kite session is missing or expired; authenticate through Nexus Mobile.",
        ) from None
    except DailyScannerMarketClosedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "market_status": exc.market_status},
        ) from None
    except DailyScannerRunLockedError:
        raise HTTPException(status_code=409, detail="A daily scanner run is already active.") from None
    except DailyScannerServiceError:
        raise HTTPException(status_code=503, detail="The daily scanner could not be started.") from None


@router.get("/status", response_model=DailyScannerStatus, dependencies=[Depends(private_auth_client)])
def daily_scanner_status(request: Request) -> dict[str, Any]:
    try:
        return _service(request).status()
    except DailyScannerServiceError:
        raise HTTPException(status_code=503, detail="Daily scanner status is unavailable.") from None


@router.get("/latest", dependencies=[Depends(private_auth_client)])
def latest_daily_scan(request: Request) -> dict[str, Any]:
    try:
        return _service(request).latest()
    except DailyScannerRunNotFoundError:
        raise HTTPException(status_code=404, detail="No completed daily scanner run is available.") from None
    except DailyScannerServiceError:
        raise HTTPException(status_code=503, detail="Daily scanner results are unavailable.") from None


@router.get("/history", response_model=DailyScannerHistory, dependencies=[Depends(private_auth_client)])
def daily_scanner_history(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    try:
        return _service(request).history(limit=limit, offset=offset)
    except DailyScannerServiceError:
        raise HTTPException(status_code=503, detail="Daily scanner history is unavailable.") from None


@router.get("/history/{run_id}", dependencies=[Depends(private_auth_client)])
def daily_scanner_run_history(run_id: str, request: Request) -> dict[str, Any]:
    try:
        return _service(request).get_run(run_id)
    except DailyScannerRunNotFoundError:
        raise HTTPException(status_code=404, detail="Daily scanner run was not found.") from None
    except DailyScannerServiceError:
        raise HTTPException(status_code=503, detail="Daily scanner history is unavailable.") from None


@router.get("/analytics", dependencies=[Depends(private_auth_client)])
def daily_scanner_analytics(request: Request) -> dict[str, Any]:
    try:
        return _service(request).analytics()
    except DailyScannerServiceError:
        raise HTTPException(status_code=503, detail="Daily scanner analytics are unavailable.") from None
