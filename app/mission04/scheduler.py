from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

from app.mission04.models import require_aware
from app.mission04.models import SchedulerTaskStatus, WorkerLease
from app.mission04.repository import Mission04Repository


_IST = ZoneInfo("Asia/Kolkata")


class ScheduledTask(str, Enum):
    POWER_UP = "POWER_UP"
    CALENDAR_CHECK = "CALENDAR_CHECK"
    AUTH_CHECK = "AUTH_CHECK"
    SIGNAL_EVALUATION = "SIGNAL_EVALUATION"
    FUTURES_MONITOR = "FUTURES_MONITOR"
    STOP_LOSS_CHECK = "STOP_LOSS_CHECK"
    SQUARE_OFF = "SQUARE_OFF"
    NO_TRADE = "NO_TRADE"


@dataclass(frozen=True)
class SchedulerPlan:
    due: tuple[ScheduledTask, ...]


class Mission04Scheduler:
    """Pure, clock-driven task selection. It does not sleep or start threads."""

    def due_tasks(
        self,
        now: datetime,
        *,
        open_position: bool,
        reminder_sent: bool,
        calendar_checked: bool,
        auth_ready: bool,
        last_evaluation_at: datetime | None,
        no_trade_recorded: bool,
    ) -> SchedulerPlan:
        require_aware(now, "now")
        local = now.astimezone(_IST)
        clock_time = local.timetz().replace(tzinfo=None)
        due: list[ScheduledTask] = []

        if clock_time >= time(9, 10) and not reminder_sent:
            due.append(ScheduledTask.POWER_UP)
        if clock_time >= time(9, 10) and not calendar_checked:
            due.append(ScheduledTask.CALENDAR_CHECK)
        if clock_time >= time(9, 10) and not auth_ready:
            due.append(ScheduledTask.AUTH_CHECK)
        if (
            clock_time >= time(9, 45)
            and clock_time < time(14, 30)
            and auth_ready
        ):
            if (
                last_evaluation_at is None
                or local - last_evaluation_at.astimezone(_IST) >= timedelta(minutes=15)
            ):
                due.append(ScheduledTask.SIGNAL_EVALUATION)
        if open_position:
            due.append(ScheduledTask.STOP_LOSS_CHECK)
            due.append(ScheduledTask.FUTURES_MONITOR)
        if open_position and clock_time >= time(15, 0):
            due.append(ScheduledTask.SQUARE_OFF)
        if (
            clock_time >= time(14, 30)
            and not open_position
            and not no_trade_recorded
        ):
            due.append(ScheduledTask.NO_TRADE)
        return SchedulerPlan(tuple(due))

    def execute_claimed(
        self,
        repository: Mission04Repository,
        *,
        trading_date: date,
        task_name: str,
        now: datetime,
        lease: WorkerLease,
        handler: Callable[[], Mapping[str, object] | None],
    ) -> bool:
        task, claimed = repository.claim_scheduler_task(
            trading_date=trading_date,
            task_name=task_name,
            scheduled_at=now,
            lease=lease,
        )
        if not claimed:
            return False
        try:
            payload = handler() or {}
        except Exception as exc:
            repository.complete_scheduler_task(
                trading_date=trading_date,
                task_name=task_name,
                completed_at=now,
                status=SchedulerTaskStatus.FAILED,
                expected_attempt_count=task.attempt_count,
                payload={"error_classification": type(exc).__name__},
                lease=lease,
            )
            raise
        delivery_failed = payload.get("delivery") == "FAILED"
        repository.complete_scheduler_task(
            trading_date=trading_date,
            task_name=task_name,
            completed_at=now,
            status=(
                SchedulerTaskStatus.SKIPPED
                if delivery_failed
                else SchedulerTaskStatus.SUCCEEDED
            ),
            expected_attempt_count=task.attempt_count,
            payload=payload,
            lease=lease,
        )
        return True
