from __future__ import annotations

from datetime import date, datetime, timezone
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth.private_client import private_auth_client
from app.mission04.repository import RepositoryError
from app.mission05.database import Mission05DatabaseError
from app.routes.mission04_ui import (
    MISSION04_STYLES,
    MISSION04_UI_HTML,
    MISSION04_UI_SCRIPT,
    IST,
    activity_day,
    activity_days,
    mission_status,
)


router = APIRouter(prefix="/api/mission05", tags=["mission05 dashboard"])
logger = logging.getLogger(__name__)


def _repository(request: Request):
    repository = getattr(request.app.state, "mission05_repository", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Mission 05 activity is unavailable.")
    return repository


@router.get("/status", dependencies=[Depends(private_auth_client)])
def status(request: Request):
    repository = _repository(request)
    result = mission_status(
        request, repository,
        reminder_repository=getattr(request.app.state, "mission04_repository", None),
    )
    try:
        latest = repository.latest_setup_for_date(datetime.now(timezone.utc).astimezone(IST).date())
    except (Mission05DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("mission05_setup_status_unavailable category=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Mission 05 status is unavailable.") from exc
    if latest is not None:
        timestamp = latest.isoformat()
        previous = result["last_trading_evaluation"]
        if previous is None or latest > datetime.fromisoformat(previous):
            result["last_trading_evaluation"] = timestamp
            result["last_evaluation"] = timestamp
        if result["today_signal_count"] is None:
            result["today_signal_count"] = 0
        result["scan_evaluation_status"] = "AVAILABLE"
    return result


@router.get("/activity/days", dependencies=[Depends(private_auth_client)])
def days(request: Request, offset: int = Query(default=0, ge=0), limit: int = Query(default=10, ge=1, le=99)):
    return activity_days(_repository(request), offset=offset, limit=limit, mission="05")


@router.get("/activity/{activity_date}", dependencies=[Depends(private_auth_client)])
def day(
    activity_date: date, request: Request,
    offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=99),
):
    return activity_day(_repository(request), activity_date, offset=offset, limit=limit, mission="05")


MISSION05_STYLES = MISSION04_STYLES.replace("mission04", "mission05")
MISSION05_UI_HTML = (
    MISSION04_UI_HTML.replace("mission04", "mission05")
    .replace("MISSION 04", "MISSION 05")
    .replace("NIFTY 50 DWMA ROVER", "NIFTY 50 INTRABAR PANTHER")
    .replace(
        "NIFTY 50 spot-based DWMA Heikin-Ashi paper-trading engine.",
        "NIFTY 50 spot DWMA crossover with live intrabar breakout paper entries.",
    )
    .replace("Last reminder status:", "Shared login reminder status:")
)
MISSION05_UI_SCRIPT = (
    MISSION04_UI_SCRIPT.replace("mission04", "mission05")
    .replace("Mission 04", "Mission 05")
    .replace(
        "event.severity ? '· '+event.severity : ''",
        "event.severity ? '· '+event.severity : '',"
        "event.payload ? '· '+JSON.stringify(event.payload) : ''",
    )
)
