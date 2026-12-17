import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.mission04.database import Mission04Database
from app.mission04.reminder import (
    ReminderContent,
    ReminderDeliveryError,
)
from app.mission04.reminder_scheduler import Mission04ReminderScheduler


IST = ZoneInfo("Asia/Kolkata")


class _Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class _Delivery:
    def __init__(self, *, error=None):
        self.error = error
        self.messages = []

    def emit(self, reminder):
        self.messages.append(reminder)
        if self.error:
            raise self.error


def _scheduler(
    tmp_path,
    *,
    now,
    authenticated=False,
    delivery=None,
    poll=30,
    calendar_dir=None,
):
    database = Mission04Database(tmp_path / "reminder.sqlite3")
    auth_calls = []

    def auth_status(reference_at):
        auth_calls.append(reference_at)
        return authenticated

    service = Mission04ReminderScheduler(
        database,
        auth_status=auth_status,
        delivery=delivery or _Delivery(),
        clock=_Clock(now),
        calendar_dir=calendar_dir,
        poll_interval_seconds=poll,
    )
    service.repository._clock = lambda: now
    return service, database, auth_calls


def test_scheduler_starts_once_and_stops_cleanly(tmp_path):
    now = datetime(2027, 1, 25, 8, 0, tzinfo=IST).astimezone(timezone.utc)

    async def exercise():
        service, _, _ = _scheduler(tmp_path, now=now)
        assert service.start() is True
        assert service.start() is False
        await asyncio.sleep(0)
        await service.stop()
        assert service._task is None

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("clock_time", "should_run"),
    [
        (datetime(2027, 1, 25, 9, 9, tzinfo=IST).astimezone(timezone.utc), False),
        (datetime(2027, 1, 25, 9, 10, tzinfo=IST).astimezone(timezone.utc), True),
        (datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc), True),
    ],
)
def test_reminder_runs_at_0910_and_catches_up_once(
    tmp_path,
    clock_time,
    should_run,
):
    delivery = _Delivery()
    service, database, _ = _scheduler(
        tmp_path,
        now=clock_time,
        authenticated=False,
        delivery=delivery,
    )

    result = asyncio.run(service.evaluate_once(catch_up=True))

    assert result is should_run
    assert len(delivery.messages) == (1 if should_run else 0)


def test_2026_open_day_legacy_calendar_delivers_reminder(tmp_path):
    now = datetime(2026, 12, 17, 13, 0, tzinfo=IST).astimezone(timezone.utc)
    calendar_dir = tmp_path / "calendars"
    calendar_dir.mkdir()
    artifact = json.loads(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        )
    )
    artifact["verified_at"] = now.isoformat()
    (calendar_dir / "nse_equity_derivatives_calendar_2026.json").write_text(
        json.dumps(artifact),
        encoding="utf-8",
    )
    delivery = _Delivery()
    service, _, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
        calendar_dir=calendar_dir,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    assert len(delivery.messages) == 1
    assert delivery.messages[0].calendar_status.value == "OPEN"


def test_provisional_calendar_reminder_does_not_claim_market_open(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    reminder = delivery.messages[0]
    assert reminder.calendar_status.value == "OPEN"
    assert "provisional calendar" in reminder.message
    assert "trading eligibility is unconfirmed" in reminder.message
    assert "market session is open" not in reminder.message
    task = service.repository.scheduler_task(date(2027, 1, 25), "POWER_UP_REMINDER")
    assert task.payload["calendar_provisional"] == "true"


@pytest.mark.parametrize(
    "closed_date",
    [
        date(2027, 1, 26),
        date(2027, 1, 30),
        date(2027, 1, 31),
        date(2027, 3, 10),
        date(2027, 3, 22),
        date(2027, 3, 26),
        date(2027, 4, 14),
        date(2027, 4, 15),
        date(2027, 4, 19),
        date(2027, 5, 17),
        date(2027, 6, 16),
        date(2027, 10, 29),
    ],
)
def test_no_reminder_on_weekends_or_2027_holidays(tmp_path, closed_date):
    now = datetime(
        closed_date.year,
        closed_date.month,
        closed_date.day,
        10,
        0,
        tzinfo=IST,
    ).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is False
    assert delivery.messages == []


def test_valid_session_suppresses_reminder(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, auth_calls = _scheduler(
        tmp_path,
        now=now,
        authenticated=True,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is False
    assert delivery.messages == []
    assert len(auth_calls) == 1


def test_invalid_session_invokes_reminder_flow(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, auth_calls = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    assert len(delivery.messages) == 1
    assert len(auth_calls) == 1


def test_telegram_failure_does_not_crash_and_is_not_succeeded(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery(error=ReminderDeliveryError("telegram failed"))
    service, database, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    task = service.repository.scheduler_task(date(2027, 1, 25), "POWER_UP_REMINDER")
    assert task.status.value == "SKIPPED"
    assert task.payload["delivery"] == "FAILED"


def test_catch_up_failure_is_not_retried_every_30_seconds(tmp_path):
    now = datetime(2027, 1, 25, 11, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery(error=ReminderDeliveryError("telegram failed"))
    service, _, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    assert asyncio.run(service.evaluate_once(catch_up=False)) is False
    assert len(delivery.messages) == 1


def test_second_application_instance_does_not_retry_failed_catch_up(tmp_path):
    now = datetime(2027, 1, 25, 11, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery(error=ReminderDeliveryError("telegram failed"))
    first, database, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )
    assert asyncio.run(first.evaluate_once(catch_up=True)) is True

    restarted = Mission04ReminderScheduler(
        database,
        auth_status=lambda reference_at: False,
        delivery=delivery,
        clock=_Clock(now),
    )
    restarted.repository._clock = lambda: now
    assert asyncio.run(restarted.evaluate_once(catch_up=True)) is False
    assert len(delivery.messages) == 1


def test_restart_does_not_duplicate_delivered_reminder(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, database, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    restarted = Mission04ReminderScheduler(
        database,
        auth_status=lambda reference_at: False,
        delivery=delivery,
        clock=_Clock(now),
    )
    restarted.repository._clock = lambda: now
    assert asyncio.run(restarted.evaluate_once(catch_up=True)) is False
    assert len(delivery.messages) == 1


def test_multiple_evaluations_cannot_overlap(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
        delivery=delivery,
    )

    async def run_concurrently():
        first, second = await asyncio.gather(
            service.evaluate_once(catch_up=True),
            service.evaluate_once(catch_up=True),
        )
        return first, second

    first, second = asyncio.run(run_concurrently())
    assert sorted((first, second)) == [False, True]
    assert len(delivery.messages) == 1


def test_database_startup_directory_is_created_and_writable(tmp_path):
    database = Mission04Database(tmp_path / "nested" / "mission04.sqlite3")
    assert database.path.is_file()
    with database.transaction() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS startup_write_test (id INTEGER PRIMARY KEY)"
        )
        connection.execute("INSERT INTO startup_write_test DEFAULT VALUES")
    with database.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM startup_write_test").fetchone()[0] == 1


def test_reminder_scheduler_never_creates_trading_worker(tmp_path):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    service, _, _ = _scheduler(
        tmp_path,
        now=now,
        authenticated=False,
    )

    assert not hasattr(service, "worker")
