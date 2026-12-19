from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Protocol

from app.mission04.calendar import CalendarStatus, TradingCalendar, is_trading_day
from app.mission04.repository import Mission04Repository
from app.mission04.models import WorkerLease
from app.mission04.models import require_aware
from app.mission04.scheduler import Mission04Scheduler


class ReminderDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReminderContent:
    trading_date: date
    calendar_status: CalendarStatus
    message: str


@dataclass(frozen=True)
class OperatorAlertContent:
    message: str


class ReminderDelivery(Protocol):
    def emit(self, content: ReminderContent | OperatorAlertContent) -> None: ...


class ConsoleReminderDelivery:
    def emit(self, content: ReminderContent | OperatorAlertContent) -> None:
        print(content.message)


class Mission04Reminder:
    def __init__(
        self,
        repository: Mission04Repository,
        calendar: TradingCalendar,
        delivery: ReminderDelivery,
    ) -> None:
        self.repository = repository
        self.calendar = calendar
        self.delivery = delivery
        self.scheduler = Mission04Scheduler()

    def emit_once(
        self,
        trading_date: date,
        *,
        checked_at: datetime,
        lease: WorkerLease,
        authenticated: bool | None = None,
    ) -> bool:
        require_aware(checked_at, "checked_at")
        if authenticated is True:
            return False
        if trading_date.year >= 2027 and not is_trading_day(trading_date):
            return False
        result = self.calendar.evaluate(trading_date, checked_at=checked_at)
        if result.provisional:
            message = (
                f"Mission 04 power-up reminder: {trading_date.isoformat()} is classified "
                f"{result.status.value.lower()} by a provisional calendar; trading "
                "eligibility is unconfirmed."
            )
        elif result.status is CalendarStatus.OPEN and result.verification_classification:
            message = (
                f"Mission 04 power-up reminder: {trading_date.isoformat()} is open by "
                f"operator confirmation ({result.verification_classification}): "
                f"{result.verification_reason}"
            )
        elif result.status is CalendarStatus.OPEN:
            message = f"Mission 04 power-up reminder: market session is open for {trading_date.isoformat()}."
        elif result.status is CalendarStatus.CLOSED:
            message = f"Mission 04 power-up reminder: market is closed for {trading_date.isoformat()}."
        else:
            message = (
                f"Mission 04 power-up reminder: calendar validation required for "
                f"{trading_date.isoformat()}."
            )
        reminder = ReminderContent(trading_date, result.status, message)
        def deliver() -> dict[str, str]:
            try:
                self.delivery.emit(reminder)
            except ReminderDeliveryError:
                return {
                    "calendar_status": result.status.value,
                    "calendar_reason": result.reason,
                    "calendar_provisional": str(result.provisional).lower(),
                    "calendar_verification_classification": (
                        result.verification_classification or ""
                    ),
                    "delivery": "FAILED",
                    "delivery_error": "telegram_delivery_failed",
                }
            return {
                "calendar_status": result.status.value,
                "calendar_reason": result.reason,
                "calendar_provisional": str(result.provisional).lower(),
                "calendar_verification_classification": (
                    result.verification_classification or ""
                ),
                "delivery": "EMITTED",
            }

        return self.scheduler.execute_claimed(
            self.repository,
            trading_date=trading_date,
            task_name="POWER_UP_REMINDER",
            now=checked_at,
            lease=lease,
            handler=deliver,
        )
