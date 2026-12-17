from __future__ import annotations

import hmac

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings


_BEARER = HTTPBearer(auto_error=False)
_MIN_OPERATOR_TOKEN_BYTES = 32


def require_mission04_operator(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_BEARER),
) -> None:
    expected = settings.mission04_diagnostic_operator_token
    if len(expected.encode("utf-8")) < _MIN_OPERATOR_TOKEN_BYTES:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Mission 04 diagnostic operator authorization is not configured.",
        )
    authorization_headers = request.headers.getlist("authorization")
    if (
        len(authorization_headers) != 1
        or credentials is None
        or not hmac.compare_digest(
            credentials.credentials.encode("utf-8"),
            expected.encode("utf-8"),
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Mission 04 diagnostic operator authorization is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
