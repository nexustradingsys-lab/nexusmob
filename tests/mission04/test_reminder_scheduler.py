import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.mission04.database import Mission04Database
from app.mission04.reminder import (
    OperatorAlertContent,
    ReminderContent,
    ReminderDeliveryError,
)
from app.mission04.reminder_scheduler import Mission04ReminderScheduler
from app.mission04.models import EventSeverity
from tests.mission04.conftest import make_system_event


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


def test_armed_status_requires_both_live_leases_and_armed_sessions():
    from app.main import _workers_armed
    from app.mission04.models import Mission04LifecycleState

    class Repository:
        active = True
        state = Mission04LifecycleState.SESSION_ARMED

        def worker_lease_is_active(self):
            return self.active

        def dashboard(self, trading_date):
            assert trading_date == date(2026, 12, 28)
            return SimpleNamespace(session=SimpleNamespace(lifecycle_state=self.state))

    first, second = Repository(), Repository()
    app = SimpleNamespace(state=SimpleNamespace(
        mission04_repository=first, mission05_repository=second,
    ))
    now = datetime(2026, 12, 28, 9, 10, tzinfo=IST)
    assert _workers_armed(app, now)
    second.active = False
    assert not _workers_armed(app, now)
    second.active = True
    second.state = Mission04LifecycleState.RECOVERY_REQUIRED
    assert not _workers_armed(app, now)
    app.state.mission05_repository = None
    assert not _workers_armed(app, now)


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


def test_reminder_uses_older_operator_calendar_without_age_expiry(tmp_path):
    now = datetime(2026, 12, 28, 9, 10, tzinfo=IST).astimezone(timezone.utc)
    calendar_dir = tmp_path / "calendars"
    calendar_dir.mkdir()
    calendar_dir.joinpath("nse_equity_derivatives_calendar_2026.json").write_text(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    delivery = _Delivery()
    service, _, _ = _scheduler(
        tmp_path, now=now, delivery=delivery, calendar_dir=calendar_dir
    )

    assert asyncio.run(service.evaluate_once()) is True
    assert delivery.messages[0].calendar_status.value == "OPEN"


def test_2026_operator_confirmed_open_day_reminder_reports_provenance(tmp_path):
    now = datetime(2026, 12, 21, 9, 10, tzinfo=IST).astimezone(timezone.utc)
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
    reminder = delivery.messages[0]
    assert "open by operator confirmation (OPERATOR_CONFIRMED)" in reminder.message
    assert "Operator explicitly confirmed December 21, 2026 as a market-open day." in (
        reminder.message
    )
    task = service.repository.scheduler_task(date(2026, 12, 21), "POWER_UP_REMINDER")
    assert task.payload["calendar_verification_classification"] == "OPERATOR_CONFIRMED"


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


def test_operator_confirmed_calendar_drives_reminder_and_provenance(tmp_path):
    now = datetime(2027, 1, 26, 9, 10, tzinfo=IST).astimezone(timezone.utc)
    calendar_dir = tmp_path / "calendars"
    calendar_dir.mkdir()
    artifact = json.loads(
        Path("deploy/calendars/mission04-2027-operator-confirmed.json").read_text(
            encoding="utf-8"
        )
    )
    # Distinguish the supplied calendar from the default provisional file.
    artifact["closed_dates"].remove("2027-01-26")
    artifact["open_dates"].append("2027-01-26")
    (calendar_dir / "nse_trading_calendar_2027.json").write_text(
        json.dumps(artifact), encoding="utf-8",
    )
    delivery = _Delivery()
    service, _, _ = _scheduler(tmp_path, now=now, delivery=delivery, calendar_dir=calendar_dir)

    assert asyncio.run(service.evaluate_once()) is True
    assert "operator-confirmed calendar" in delivery.messages[0].message
    assert "not independently NSE-verified" in delivery.messages[0].message


def test_recovery_alert_is_delivered_once_by_application_scheduler(tmp_path):
    now = datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, database, _ = _scheduler(
        tmp_path,
        now=now,
        delivery=delivery,
    )
    event = make_system_event(
        event_id="recovery-alert-event",
        idempotency_key="recovery-alert-key",
        event_type="RECOVERY_REQUIRED",
        severity=EventSeverity.ERROR,
        payload={
            "trade_id": "paper-trade-1",
            "reason": "FUTURES_MASTER_UNVERIFIED",
            "paper_only": True,
            "unapproved_field": "must not be included",
        },
    )
    service.repository.persist_system_event(event)

    assert asyncio.run(service.evaluate_once()) is True
    assert len(delivery.messages) == 1
    alert = delivery.messages[0]
    assert isinstance(alert, OperatorAlertContent)
    assert "RECOVERY_REQUIRED (PAPER ONLY)" in alert.message
    assert "paper-trade-1" in alert.message
    assert "FUTURES_MASTER_UNVERIFIED" in alert.message
    assert "unapproved_field" not in alert.message
    assert service.repository.pending_recovery_alerts() == ()

    with database.connection(read_only=True) as connection:
        row = connection.execute(
            "SELECT notification_state FROM system_events WHERE event_id = ?",
            (event.event_id,),
        ).fetchone()
    assert row["notification_state"] == "SENT"
    assert asyncio.run(service.evaluate_once()) is False
    assert len(delivery.messages) == 1


@pytest.mark.parametrize("event_type", ["PAPER_LOT_ENTRY", "PAPER_LOT_EXIT"])
def test_paper_lot_alerts_show_trade_details_and_are_delivered_once(tmp_path, event_type):
    now = datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, _ = _scheduler(tmp_path, now=now, delivery=delivery)
    payload = {
        "trade_id": "paper-trade", "lot_number": 1, "contract": "NIFTYFUT",
        "direction": "LONG", "quantity": 65, "entry_at": "2026-12-19T02:30:00Z",
        "entry_spot": 25000, "entry_price": 25100, "target": 25050,
        "target_basis": "SPOT", "stop_loss": "Opposite HA/DWMA breakout",
        "exit_at": "2026-12-19T03:30:00Z", "exit_spot": 25052,
        "exit_price": 25140, "exit_reason": "TARGET_50", "gross_pnl": "2600",
    }
    service.repository.persist_system_event(make_system_event(
        event_id="lot-event", idempotency_key="lot-key",
        event_type=event_type, severity=EventSeverity.INFO, payload=payload,
    ))
    assert asyncio.run(service.evaluate_once()) is True
    text = delivery.messages[0].message
    for field in ("Quantity: 65", "Entry time:", "Entry spot reference: 25000",
                  "Entry futures price: 25100", "Target (SPOT): 25050",
                  "Stop-loss: Opposite HA/DWMA breakout"):
        assert field in text
    if event_type == "PAPER_LOT_EXIT":
        for field in ("Exit time:", "Exit spot reference: 25052",
                      "Exit futures price: 25140", "Exit reason: TARGET_50",
                      "Realized gross P&L: 2600"):
            assert field in text
    assert asyncio.run(service.evaluate_once()) is False
    assert len(delivery.messages) == 1


def test_paper_lot_alert_failure_retries_without_losing_event(tmp_path):
    now = datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(timezone.utc)
    clock = _Clock(now)
    delivery = _Delivery(error=ReminderDeliveryError("unavailable"))
    service, database, _ = _scheduler(tmp_path, now=now, delivery=delivery)
    service.clock = service.repository._clock = clock
    event = make_system_event(
        event_id="failed-lot", idempotency_key="failed-lot",
        event_type="PAPER_LOT_ENTRY", severity=EventSeverity.INFO,
        payload={
            "lot_number": 1, "contract": "NIFTYFUT", "direction": "LONG",
            "quantity": 65, "entry_at": "2026-12-19T02:30:00Z",
            "entry_spot": 25000, "entry_price": 25100, "target": 25050,
            "target_basis": "SPOT", "stop_loss": "Opposite HA/DWMA breakout",
        },
    )
    service.repository.persist_system_event(event)
    assert asyncio.run(service.evaluate_once()) is False
    with database.connection(read_only=True) as connection:
        row = connection.execute(
            "SELECT notification_state, notification_next_attempt_at "
            "FROM system_events WHERE event_id = ?", (event.event_id,),
        ).fetchone()
    assert row["notification_state"] == "FAILED"
    clock.value = datetime.fromisoformat(row["notification_next_attempt_at"].replace("Z", "+00:00"))
    delivery.error = None
    assert asyncio.run(service.evaluate_once()) is True
    assert service.repository.pending_lot_alerts() == ()


def test_recovery_alerts_are_queried_after_acquiring_the_delivery_lease(
    tmp_path,
    monkeypatch,
):
    now = datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(timezone.utc)
    service, _, _ = _scheduler(tmp_path, now=now)
    calls = []
    acquire = service.repository.acquire_worker_lease
    pending = service.repository.pending_recovery_alerts

    def acquire_recorded(*args, **kwargs):
        calls.append("lease")
        return acquire(*args, **kwargs)

    def pending_recorded(*args, **kwargs):
        calls.append("query")
        return pending(*args, **kwargs)

    monkeypatch.setattr(service.repository, "acquire_worker_lease", acquire_recorded)
    monkeypatch.setattr(service.repository, "pending_recovery_alerts", pending_recorded)

    asyncio.run(service.evaluate_once())

    assert calls[:2] == ["lease", "query"]


def test_failed_recovery_alert_is_recorded_without_secret_logging(tmp_path, caplog):
    now = datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery(error=ReminderDeliveryError("Telegram unavailable."))
    service, database, _ = _scheduler(
        tmp_path,
        now=now,
        delivery=delivery,
    )
    event = make_system_event(
        event_id="recovery-alert-failure-event",
        idempotency_key="recovery-alert-failure-key",
        event_type="RECOVERY_REQUIRED",
        severity=EventSeverity.ERROR,
        payload={"trade_id": "paper-trade-2", "reason": "AUTHENTICATION_UNAVAILABLE"},
    )
    service.repository.persist_system_event(event)

    assert asyncio.run(service.evaluate_once()) is False
    assert len(delivery.messages) == 1
    with database.connection(read_only=True) as connection:
        row = connection.execute(
            """
            SELECT notification_state, notification_attempt_count,
                notification_next_attempt_at
            FROM system_events WHERE event_id = ?
            """,
            (event.event_id,),
        ).fetchone()
    assert row["notification_state"] == "FAILED"
    assert row["notification_attempt_count"] == 1
    assert row["notification_next_attempt_at"] is not None
    assert service.repository.pending_recovery_alerts() == ()
    assert "recovery alert delivery failed" in caplog.text


def test_failed_recovery_alert_retries_with_capped_backoff_until_sent(tmp_path):
    now = datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(timezone.utc)
    clock = _Clock(now)
    delivery = _Delivery(error=ReminderDeliveryError("Telegram unavailable."))
    service, database, _ = _scheduler(
        tmp_path,
        now=now,
        delivery=delivery,
    )
    service.clock = clock
    service.repository._clock = clock
    event = make_system_event(
        event_id="recovery-alert-retry-event",
        idempotency_key="recovery-alert-retry-key",
        event_type="RECOVERY_REQUIRED",
        severity=EventSeverity.CRITICAL,
        payload={"trade_id": "paper-trade-3", "reason": "RECOVERY_UNVERIFIED"},
    )
    service.repository.persist_system_event(event)

    assert asyncio.run(service.evaluate_once()) is False
    assert service.repository.pending_recovery_alerts() == ()

    clock.value = now + timedelta(seconds=29)
    assert asyncio.run(service.evaluate_once()) is False
    assert len(delivery.messages) == 1

    clock.value = now + timedelta(seconds=30)
    assert asyncio.run(service.evaluate_once()) is False
    with database.connection(read_only=True) as connection:
        row = connection.execute(
            """
            SELECT notification_state, notification_attempt_count,
                notification_next_attempt_at
            FROM system_events WHERE event_id = ?
            """,
            (event.event_id,),
        ).fetchone()
    assert row["notification_state"] == "FAILED"
    assert row["notification_attempt_count"] == 2
    assert row["notification_next_attempt_at"] is not None
    assert service.repository.pending_recovery_alerts() == ()

    next_retry_at = None
    for expected_attempt_count in range(3, 8):
        with database.connection(read_only=True) as connection:
            row = connection.execute(
                """
                SELECT notification_attempt_count, notification_next_attempt_at
                FROM system_events WHERE event_id = ?
                """,
                (event.event_id,),
            ).fetchone()
        retry_at = datetime.fromisoformat(
            row["notification_next_attempt_at"].replace("Z", "+00:00")
        )
        clock.value = retry_at
        assert asyncio.run(service.evaluate_once()) is False
        with database.connection(read_only=True) as connection:
            row = connection.execute(
                """
                SELECT notification_attempt_count, notification_next_attempt_at
                FROM system_events WHERE event_id = ?
                """,
                (event.event_id,),
            ).fetchone()
        assert row["notification_attempt_count"] == expected_attempt_count
        if expected_attempt_count == 7:
            next_retry_at = datetime.fromisoformat(
                row["notification_next_attempt_at"].replace("Z", "+00:00")
            )
            assert next_retry_at == retry_at + timedelta(minutes=30)

    delivery.error = None
    assert next_retry_at is not None
    clock.value = next_retry_at
    assert asyncio.run(service.evaluate_once()) is True
    assert len(delivery.messages) == 8
    assert service.repository.pending_recovery_alerts() == ()
    with database.connection(read_only=True) as connection:
        row = connection.execute(
            """
            SELECT notification_state, notification_attempt_count,
                notification_next_attempt_at
            FROM system_events WHERE event_id = ?
            """,
            (event.event_id,),
        ).fetchone()
    assert row["notification_state"] == "SENT"
    assert row["notification_attempt_count"] == 8
    assert row["notification_next_attempt_at"] is None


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


@pytest.mark.parametrize("armed", [True, False])
def test_valid_session_reports_verified_worker_readiness(tmp_path, armed):
    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    delivery = _Delivery()
    service, _, auth_calls = _scheduler(
        tmp_path,
        now=now,
        authenticated=True,
        delivery=delivery,
    )
    service.workers_armed = lambda _now: armed

    assert asyncio.run(service.evaluate_once(catch_up=True)) is True
    assert len(delivery.messages) == 1
    assert ("workers are armed" in delivery.messages[0].message) is armed
    assert ("not confirmed armed" in delivery.messages[0].message) is not armed
    assert len(auth_calls) == 1
    assert asyncio.run(service.evaluate_once()) is False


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


def test_missing_telegram_configuration_is_not_recorded_as_success(tmp_path):
    from app.mission04.reminder import ConsoleReminderDelivery

    now = datetime(2027, 1, 25, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    service, _, _ = _scheduler(tmp_path, now=now)
    service.delivery = ConsoleReminderDelivery()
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
