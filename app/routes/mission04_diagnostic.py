from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
import logging
import math
import os
from pathlib import Path
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.auth.mission04_operator import require_mission04_operator
from app.auth.private_client import private_auth_client
from app.auth.zerodha import KiteAuthSession
from app.config import settings
from app.mission04.calendar import TradingCalendar
from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.kite_market_data import (
    CandleTimestampSemantics,
    KiteMarketDataPolicy,
    KiteReadOnlyMarketDataAdapter,
)
from app.mission04.market_data_diagnostic import run_market_data_diagnostic
from app.mission04.paper_execution import PaperExecutionPolicy


router = APIRouter(prefix="/api/mission04", tags=["mission04 diagnostic"])
_MAX_HISTORY_SECONDS = 6 * 60 * 60 + 15 * 60
_MAX_KITE_REQUEST_TIMEOUT_SECONDS = 15
_DIAGNOSTIC_DEADLINE_SECONDS = 45.0
_MIN_DIAGNOSTIC_INTERVAL_SECONDS = 60.0
_DIAGNOSTIC_LOCK = asyncio.Lock()
_last_diagnostic_started_at: float | None = None
_LOGGER = logging.getLogger(__name__)


class DiagnosticConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class _DiagnosticRuntime:
    calendar: TradingCalendar
    policy: KiteMarketDataPolicy
    freshness_policy: MasterFreshnessPolicy
    regular_session_source_reference: str


@router.post(
    "/market-data/diagnostic",
    dependencies=[
        Depends(private_auth_client),
        Depends(require_mission04_operator),
    ],
)
async def mission04_market_data_diagnostic(request: Request) -> JSONResponse:
    global _last_diagnostic_started_at

    content_length = request.headers.get("content-length")
    if (
        request.query_params
        or content_length not in (None, "0")
        or "transfer-encoding" in request.headers
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This diagnostic accepts no query parameters or request body.",
        )
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="This diagnostic accepts no query parameters or request body.",
            )

    try:
        runtime = _runtime_configuration()
    except DiagnosticConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    auth_session = getattr(request.app.state, "kite_auth", None)
    if not isinstance(auth_session, KiteAuthSession):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The existing Kite authentication session is unavailable.",
        )

    if _DIAGNOSTIC_LOCK.locked():
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="A Mission 04 diagnostic is already running.",
            headers={"Retry-After": "60"},
        )
    await _DIAGNOSTIC_LOCK.acquire()
    release_lock_when_done = False
    diagnostic_task: asyncio.Task[Any] | None = None
    try:
        started_at = time.monotonic()
        if _last_diagnostic_started_at is not None:
            elapsed = started_at - _last_diagnostic_started_at
            if elapsed < _MIN_DIAGNOSTIC_INTERVAL_SECONDS:
                retry_after = math.ceil(
                    _MIN_DIAGNOSTIC_INTERVAL_SECONDS - elapsed
                )
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Mission 04 diagnostics are rate limited.",
                    headers={"Retry-After": str(retry_after)},
                )
        _last_diagnostic_started_at = started_at

        checked_at = datetime.now(timezone.utc)
        deadline_at = started_at + _DIAGNOSTIC_DEADLINE_SECONDS
        adapter = KiteReadOnlyMarketDataAdapter(
            auth_session,
            clock=lambda: datetime.now(timezone.utc),
            policy=runtime.policy,
            deadline_at=deadline_at,
        )
        diagnostic_task = asyncio.create_task(
            run_in_threadpool(
                run_market_data_diagnostic,
                adapter,
                runtime.calendar,
                clock=lambda: datetime.now(timezone.utc),
                checked_at=checked_at,
                authentication_baseline_at=checked_at,
                regular_session_source_reference=runtime.regular_session_source_reference,
                freshness_policy=runtime.freshness_policy,
            )
        )
        try:
            result = await asyncio.wait_for(
                asyncio.shield(diagnostic_task),
                timeout=_DIAGNOSTIC_DEADLINE_SECONDS,
            )
        except asyncio.TimeoutError:
            diagnostic_task.add_done_callback(
                _release_lock_after_background_diagnostic
            )
            release_lock_when_done = True
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=(
                    "Mission 04 market-data diagnostic exceeded its "
                    f"{_DIAGNOSTIC_DEADLINE_SECONDS:g}-second deadline."
                ),
            ) from None
        except asyncio.CancelledError:
            diagnostic_task.add_done_callback(
                _release_lock_after_background_diagnostic
            )
            release_lock_when_done = True
            raise
    finally:
        if not release_lock_when_done:
            _DIAGNOSTIC_LOCK.release()

    redaction_values = (
        settings.kite_api_key,
        settings.kite_api_secret,
        settings.kite_access_token,
        settings.mission04_diagnostic_operator_token,
        auth_session.get_access_token() or "",
    )
    report = _redact(asdict(result), redaction_values)
    return JSONResponse(
        content=jsonable_encoder(report),
        headers={"Cache-Control": "no-store"},
    )


def _runtime_configuration() -> _DiagnosticRuntime:
    request_timeout = getattr(settings, "request_timeout_seconds", None)
    if (
        isinstance(request_timeout, bool)
        or not isinstance(request_timeout, int)
        or request_timeout <= 0
        or request_timeout > _MAX_KITE_REQUEST_TIMEOUT_SECONDS
    ):
        raise DiagnosticConfigurationError(
            "REQUEST_TIMEOUT_SECONDS must be between 1 and 15 for bounded diagnostics."
        )

    calendar_path = Path(_required("MISSION04_CALENDAR_PATH"))
    if not calendar_path.is_file():
        raise DiagnosticConfigurationError(
            "The configured Mission 04 calendar artifact is unavailable."
        )

    calendar_max_age = timedelta(
        seconds=_positive_seconds("MISSION04_CALENDAR_MAX_AGE_SECONDS")
    )
    master_max_age = timedelta(
        seconds=_positive_seconds("MISSION04_MASTER_MAX_AGE_SECONDS")
    )
    quote_max_age = timedelta(
        seconds=_positive_seconds("MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS")
    )
    quote_clock_skew = timedelta(
        seconds=_nonnegative_seconds("MISSION04_QUOTE_CLOCK_SKEW_SECONDS")
    )
    max_history_seconds = _positive_seconds("MISSION04_MAX_HISTORY_RANGE_SECONDS")
    if max_history_seconds > _MAX_HISTORY_SECONDS:
        raise DiagnosticConfigurationError(
            "MISSION04_MAX_HISTORY_RANGE_SECONDS exceeds one regular NSE session."
        )

    try:
        price_tick = Decimal(_required("MISSION04_PRICE_TICK"))
    except (InvalidOperation, ValueError) as exc:
        raise DiagnosticConfigurationError(
            "MISSION04_PRICE_TICK must be a positive finite decimal."
        ) from exc
    if not price_tick.is_finite() or price_tick <= 0:
        raise DiagnosticConfigurationError(
            "MISSION04_PRICE_TICK must be a positive finite decimal."
        )

    semantics_value = os.getenv(
        "MISSION04_CANDLE_TIMESTAMP_SEMANTICS",
        CandleTimestampSemantics.UNVERIFIED.value,
    ).strip().upper()
    try:
        semantics = CandleTimestampSemantics(semantics_value)
    except ValueError as exc:
        raise DiagnosticConfigurationError(
            "MISSION04_CANDLE_TIMESTAMP_SEMANTICS is invalid."
        ) from exc

    naive_timezone: tzinfo | None = None
    timezone_name = os.getenv("MISSION04_NAIVE_TIMESTAMP_TIMEZONE", "").strip()
    if timezone_name:
        try:
            naive_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise DiagnosticConfigurationError(
                "MISSION04_NAIVE_TIMESTAMP_TIMEZONE is unknown."
            ) from exc

    regular_session_source_reference = _required(
        "MISSION04_REGULAR_SESSION_SOURCE_REFERENCE"
    )
    freshness_policy = MasterFreshnessPolicy(max_age=master_max_age)
    execution_policy = PaperExecutionPolicy(
        futures_quote_max_age=quote_max_age,
        instrument_master_max_age=master_max_age,
        price_tick=price_tick,
        quote_clock_skew=quote_clock_skew,
    )
    policy = KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        candle_timestamp_semantics=semantics,
        naive_timestamp_timezone=naive_timezone,
        master_freshness=freshness_policy,
        execution=execution_policy,
        spot_quote_max_age=quote_max_age,
        maximum_history_range=timedelta(seconds=max_history_seconds),
    )
    calendar = TradingCalendar.from_file(
        calendar_path,
        max_age=calendar_max_age,
    )
    return _DiagnosticRuntime(
        calendar=calendar,
        policy=policy,
        freshness_policy=freshness_policy,
        regular_session_source_reference=regular_session_source_reference,
    )


def _release_lock_after_background_diagnostic(
    task: asyncio.Task[Any],
) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        _LOGGER.warning(
            "Timed-out Mission 04 diagnostic worker failed category=%s",
            type(exc).__name__,
        )
    finally:
        if _DIAGNOSTIC_LOCK.locked():
            _DIAGNOSTIC_LOCK.release()


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise DiagnosticConfigurationError(f"{name} must be configured.")
    return value


def _positive_seconds(name: str) -> int:
    value = _integer_setting(name)
    if value <= 0:
        raise DiagnosticConfigurationError(f"{name} must be positive.")
    return value


def _nonnegative_seconds(name: str) -> int:
    value = _integer_setting(name)
    if value < 0:
        raise DiagnosticConfigurationError(f"{name} cannot be negative.")
    return value


def _integer_setting(name: str) -> int:
    raw = _required(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise DiagnosticConfigurationError(f"{name} must be an integer.") from exc


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {key: _redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact(item, secrets) for item in value)
    return value
