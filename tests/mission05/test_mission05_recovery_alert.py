import asyncio
from datetime import datetime, timezone

from app.mission04.models import EventSeverity
from app.mission05.database import Mission05Database
from app.mission05.recovery_scheduler import Mission05RecoveryScheduler
from tests.mission04.conftest import make_system_event


class Delivery:
    def __init__(self):
        self.messages = []

    def emit(self, content):
        self.messages.append(content.message)


def test_recovery_alert_is_mission_specific_without_duplicate_login_reminder(tmp_path):
    now = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
    delivery = Delivery()
    scheduler = Mission05RecoveryScheduler(
        Mission05Database(tmp_path / "mission05.sqlite3"),
        auth_status=lambda _now: False, delivery=delivery, clock=lambda: now,
    )
    scheduler.repository.persist_system_event(make_system_event(
        event_type="RECOVERY_REQUIRED", severity=EventSeverity.ERROR,
        payload={"trade_id": "paper-5", "reason": "DATA_UNVERIFIED"},
    ))
    assert asyncio.run(scheduler.evaluate_once())
    assert delivery.messages == [
        "Mission 05 RECOVERY_REQUIRED (PAPER ONLY)\nTrade ID: paper-5\nReason: DATA_UNVERIFIED"
    ]
    assert not asyncio.run(scheduler.evaluate_once())
    assert len(delivery.messages) == 1
