from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
import logging
import math
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.auth.mission04_operator import require_mission04_operator
from app.auth.private_client import private_auth_client
from app.auth.zerodha import KiteAuthSession
from app.config import settings
from app.mission04.kite_market_data import KiteReadOnlyMarketDataAdapter
from app.mission04.market_data_diagnostic import run_market_data_diagnostic
from app.mission04.runtime_configuration import (
    Mission04ConfigurationError as DiagnosticConfigurationError,
    Mission04RuntimeConfiguration,
    load_runtime_configuration,
)


router = APIRouter(prefix="/api/mission04", tags=["mission04 diagnostic"])
_DIAGNOSTIC_DEADLINE_SECONDS = 45.0
_MIN_DIAGNOSTIC_INTERVAL_SECONDS = 60.0
_DIAGNOSTIC_LOCK = asyncio.Lock()
_last_diagnostic_started_at: float | None = None
_LOGGER = logging.getLogger(__name__)


def _runtime_configuration() -> Mission04RuntimeConfiguration:
    return load_runtime_configuration(settings)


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
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This diagnostic accepts no query parameters or request body.",
        )
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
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
        provider = getattr(request.app.state, "kite_provider", None)
        snapshot_prepared = getattr(provider, "snapshot_prepared_mission04_master", None)
        if not callable(snapshot_prepared):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The shared Kite instrument-master provider is unavailable.",
            )
        snapshot_started_at = time.monotonic()
        prepared_master = snapshot_prepared()
        snapshot_elapsed_ms = round((time.monotonic() - snapshot_started_at) * 1000)
        _LOGGER.info(
            "mission04_diagnostic_stage_completed stage=snapshot_acquisition duration_ms=%d",
            snapshot_elapsed_ms,
        )
        if prepared_master is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The shared Kite instrument-master snapshot is unavailable.",
            )
        try:
            adapter = KiteReadOnlyMarketDataAdapter(
                auth_session,
                clock=lambda: datetime.now(timezone.utc),
                policy=runtime.policy,
                deadline_at=deadline_at,
                prepared_master=prepared_master,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The shared Kite instrument-master snapshot is incomplete.",
            ) from exc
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
                timeout=max(0.0, deadline_at - time.monotonic()),
            )
        except asyncio.TimeoutError:
            diagnostic_task.add_done_callback(
                _release_lock_after_background_diagnostic
            )
            release_lock_when_done = True
            _LOGGER.error(
                "mission04_market_data_diagnostic_timeout elapsed_ms=%d",
                round((time.monotonic() - started_at) * 1000),
            )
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
    report["stage_timings_ms"]["snapshot_acquisition"] = snapshot_elapsed_ms
    _LOGGER.info(
        "mission04_market_data_diagnostic_completed elapsed_ms=%d status=%s",
        round((time.monotonic() - started_at) * 1000),
        result.status,
    )
    return JSONResponse(
        content=jsonable_encoder(report),
        headers={"Cache-Control": "no-store"},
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
