from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping
from uuid import NAMESPACE_URL, uuid5

from app.mission04.models import EventSeverity, SystemEvent
from app.mission04.repository import Mission04Repository


def persist_execution_event(
    repository: Mission04Repository,
    *,
    session_id: str | None,
    event_type: str,
    idempotency_key: str,
    occurred_at: datetime,
    payload: Mapping[str, Any],
    severity: EventSeverity = EventSeverity.INFO,
) -> bool:
    event = SystemEvent(
        event_id=str(uuid5(NAMESPACE_URL, f"mission04:execution-event:{idempotency_key}")),
        session_id=session_id,
        idempotency_key=idempotency_key,
        event_type=event_type,
        severity=severity,
        occurred_at=occurred_at,
        payload=payload,
    )
    return repository.persist_system_event(event)
