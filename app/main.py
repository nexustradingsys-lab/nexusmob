import logging
import time
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.automation.run_manager import RunManager
from app.automation.sop_context import SopContextProvider
from app.auth.zerodha import KiteAuthSession
from app.config import settings
from app.daily_scanner.service import DailyScannerService
from app.intraday_scanner.service import ScannerService
from app.intraday_scanner.settings import ScannerPaths
from app.logging_config import configure_logging
from app.routes.automation import router as automation_router
from app.routes.daily_scanner import router as daily_scanner_router
from app.routes.intraday_scanner import router as intraday_scanner_router
from app.routes.mission04_diagnostic import router as mission04_diagnostic_router
from app.mission04.database import Mission04Database
from app.mission04.reminder_scheduler import Mission04ReminderScheduler
from app.mission04.telegram import build_reminder_delivery
from app.mission04.repository import Mission04Repository
from app.mission04.models import Mission04LifecycleState
from app.routes.mission04_ui import router as mission04_ui_router
from app.mission05.database import Mission05Database, Mission05DatabaseError
from app.mission05.recovery_scheduler import Mission05RecoveryScheduler
from app.mission05.repository import Mission05Repository
from app.routes.mission05_ui import router as mission05_ui_router
from app.routes.mobile import router

configure_logging()
logger = logging.getLogger("nexus_mobile.request")


def _workers_armed(app: FastAPI, reference_at) -> bool:
    trading_date = reference_at.astimezone(ZoneInfo("Asia/Kolkata")).date()
    armed_states = {
        Mission04LifecycleState.SESSION_ARMED,
        Mission04LifecycleState.SCANNING,
        Mission04LifecycleState.POSITION_OPEN,
    }
    for repository in (app.state.mission04_repository, app.state.mission05_repository):
        if repository is None or not repository.worker_lease_is_active():
            return False
        session = repository.dashboard(trading_date).session
        if session is None or session.lifecycle_state not in armed_states:
            return False
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.run_manager = RunManager(settings.analysis_runs_path)
    scanner_paths = ScannerPaths.from_env(settings.analysis_runs_path)
    app.state.intraday_scanner_service = ScannerService(scanner_paths)
    app.state.daily_scanner_service = DailyScannerService(scanner_paths)
    app.state.sop_context_provider = SopContextProvider()
    app.state.mission04_reminder_scheduler = None
    app.state.mission04_repository = None
    app.state.mission05_recovery_scheduler = None
    app.state.mission05_repository = None
    app.state.kite_provider = None
    auth_session = KiteAuthSession(settings)
    app.state.kite_auth = auth_session
    if settings.kite_credentials_configured:
        client = auth_session.initialize()
        if client is None:
            logger.warning("Kite authentication unavailable action_required=%s", auth_session.status()["action_required"])
        else:
            try:
                provider = ZerodhaMarketDataProvider(client)
                provider.refresh_instruments()
                app.state.kite_provider = provider
                logger.info("Kite instrument master loaded count=%s", len(provider.instrument_master))
            except Exception as exc:
                logger.error("Kite initialization failed category=%s", type(exc).__name__)
    else:
        logger.warning("Kite API credentials are not configured")
    mission04_database_path = Path(
        os.getenv(
            "MISSION04_DATABASE_PATH",
            str(settings.analysis_runs_path / "mission04" / "mission04.sqlite3"),
        )
    )
    try:
        mission04_database = Mission04Database(mission04_database_path)
        mission04_repository = Mission04Repository(mission04_database)
        app.state.mission04_repository = mission04_repository
        bot_token = (
            os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
            or settings.telegram_bot_token
        )
        chat_id = (
            os.getenv("TELEGRAM_CHAT_ID", "").strip()
            or settings.telegram_chat_id
        )
        delivery = build_reminder_delivery(
            bot_token=bot_token,
            chat_id=chat_id,
        )

        def auth_status(reference_at):
            try:
                return auth_session.initialize() is not None
            except Exception:
                return False

        reminder_scheduler = Mission04ReminderScheduler(
            mission04_database,
            auth_status=auth_status,
            delivery=delivery,
            workers_armed=lambda reference_at: _workers_armed(app, reference_at),
        )
        app.state.mission04_reminder_scheduler = reminder_scheduler
        reminder_scheduler.start()
    except Exception as exc:
        logger.warning(
            "Mission 04 reminder scheduler unavailable category=%s",
            type(exc).__name__,
        )
    mission05_database_path = Path(
        os.getenv(
            "MISSION05_DATABASE_PATH",
            str(settings.analysis_runs_path / "mission05" / "mission05.sqlite3"),
        )
    )
    try:
        mission05_database = Mission05Database(mission05_database_path)
        app.state.mission05_repository = Mission05Repository(mission05_database)
        mission05_scheduler = Mission05RecoveryScheduler(
            mission05_database,
            auth_status=lambda _reference_at: False,
            delivery=build_reminder_delivery(
                bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or settings.telegram_bot_token,
                chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip() or settings.telegram_chat_id,
            ),
        )
        app.state.mission05_recovery_scheduler = mission05_scheduler
        mission05_scheduler.start()
    except (Mission05DatabaseError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("Mission 05 recovery scheduler unavailable category=%s", type(exc).__name__)
    if not settings.openai_api_key_configured:
        logger.warning(
            "OpenAI API key is unavailable; Stage 0 reasoning is disabled"
        )
    yield
    reminder_scheduler = getattr(app.state, "mission04_reminder_scheduler", None)
    if reminder_scheduler is not None:
        await reminder_scheduler.stop()
    mission05_scheduler = getattr(app.state, "mission05_recovery_scheduler", None)
    if mission05_scheduler is not None:
        await mission05_scheduler.stop()
    app.state.mission05_repository = None
    app.state.mission04_repository = None
    app.state.kite_provider = None
    app.state.run_manager = None
    app.state.intraday_scanner_service = None
    app.state.daily_scanner_service = None
    app.state.sop_context_provider = None


app = FastAPI(
    title="Nexus Mobile Raw Acquisition",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.include_router(router)
app.include_router(automation_router)
app.include_router(intraday_scanner_router)
app.include_router(daily_scanner_router)
app.include_router(mission04_diagnostic_router)
app.include_router(mission04_ui_router)
app.include_router(mission05_ui_router)


@app.middleware("http")
async def request_logging(request: Request, call_next):
    is_mission04_diagnostic = (
        request.url.path == "/api/mission04/market-data/diagnostic"
    )
    request_id = (
        str(uuid4())
        if is_mission04_diagnostic
        else request.headers.get("X-Request-ID") or str(uuid4())
    )
    request.state.request_id = request_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:
        logger.error("request_failed request_id=%s endpoint=%s category=%s", request_id, request.url.path, type(exc).__name__)
        raise
    response.headers["X-Request-ID"] = request_id
    if is_mission04_diagnostic:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
    stage = request.url.path.split("/")[2] if request.url.path.startswith("/mobile/stage") else "mobile"
    acquisition_status = response.headers.get("X-Acquisition-Status", "FAILED" if response.status_code >= 400 else "HTTP_OK")
    logger.info("request_complete request_id=%s endpoint=%s stage=%s acquisition_status=%s source=%s execution_id=%s status=%s duration_ms=%.2f", request_id, request.url.path, stage, acquisition_status, "Kite+NSE" if stage == "stage2" else "NSE" if stage == "stage1" else "Kite+NSE", response.headers.get("X-Execution-ID", "not-attached"), response.status_code, (time.perf_counter() - started) * 1000)
    return response
