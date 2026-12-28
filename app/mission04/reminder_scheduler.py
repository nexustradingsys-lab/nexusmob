from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
import logging
import sqlite3
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from app.mission04.calendar import TradingCalendar, is_trading_day
from app.mission04.database import Mission04Database
from app.mission04.reminder import (
    ConsoleReminderDelivery,
    Mission04Reminder,
    OperatorAlertContent,
    ReminderDelivery,
    ReminderDeliveryError,
)
from app.mission04.repository import (
    LeaseUnavailableError,
    Mission04Repository,
)
from app.mission04.models import parse_utc


_IST = ZoneInfo("Asia/Kolkata")
_REMINDER_TIME = time(9, 10)
_LOGGER = logging.getLogger(__name__)


class _UnavailableTelegramDelivery:
    def emit(self, content: object) -> None:
        raise ReminderDeliveryError("Telegram delivery is not configured.")


class Mission04ReminderScheduler:
    """Deliver operator notifications without creating or starting the worker."""

    mission_label = "Mission 04"
    recovery_lease_name = "mission04-recovery-alerts"
    login_reminder_enabled = True

    def __init__(
        self,
        database: Mission04Database,
        *,
        auth_status: Callable[[datetime], bool],
        delivery: ReminderDelivery,
        workers_armed: Callable[[datetime], bool] | None = None,
        clock: Callable[[], datetime] | None = None,
        calendar_dir: str | Path | None = None,
        poll_interval_seconds: float = 30.0,
    ) -> None:
        self.database = database
        self.repository = Mission04Repository(database)
        self.auth_status = auth_status
        self.delivery = delivery
        self.workers_armed = workers_armed
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.calendar_dir = (
            Path(calendar_dir)
            if calendar_dir is not None
            else Path(__file__).resolve().parents[2] / "data" / "mission04"
        )
        self.poll_interval_seconds = poll_interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._evaluation_lock = asyncio.Lock()
        self._catch_up_dates: set[date] = set()

    def start(self) -> bool:
        if self._task is not None and not self._task.done():
            return False
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="mission04-reminder-scheduler")
        return True

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is None:
            return
        if not self._task.done():
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def evaluate_once(self, *, catch_up: bool = False) -> bool:
        async with self._evaluation_lock:
            return await asyncio.to_thread(self._evaluate_once_sync, catch_up=catch_up)

    def _evaluate_once_sync(self, *, catch_up: bool) -> bool:
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            return False
        alert_sent = self._dispatch_recovery_alerts(now)
        alert_sent = self._dispatch_lot_alerts(now) or alert_sent
        if not self.login_reminder_enabled:
            return alert_sent
        local = now.astimezone(_IST)
        trading_date = local.date()
        local_time = local.timetz().replace(tzinfo=None)
        if local_time < _REMINDER_TIME:
            return alert_sent
        if catch_up and trading_date in self._catch_up_dates:
            return alert_sent
        if trading_date in self._catch_up_dates:
            return alert_sent
        if not is_trading_day(
            trading_date,
            calendar_dir=self.calendar_dir,
            checked_at=now,
        ):
            if catch_up:
                self._catch_up_dates.add(trading_date)
            return alert_sent

        if catch_up:
            self._catch_up_dates.add(trading_date)

        try:
            authenticated = bool(self.auth_status(now))
        except Exception as exc:
            _LOGGER.warning(
                "Mission 04 reminder authentication check failed category=%s",
                type(exc).__name__,
            )
            authenticated = False
        armed = False
        if authenticated and self.workers_armed is not None:
            try:
                armed = bool(self.workers_armed(now))
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                _LOGGER.warning(
                    "Mission worker readiness check failed category=%s",
                    type(exc).__name__,
                )

        calendar = self._calendar_for(trading_date)
        delivery = (
            _UnavailableTelegramDelivery()
            if isinstance(self.delivery, ConsoleReminderDelivery) else self.delivery
        )
        reminder = Mission04Reminder(self.repository, calendar, delivery)
        lease = self.repository.acquire_worker_lease(
            "mission04-reminder-scheduler",
            lease_duration=timedelta(minutes=5),
            lease_name="mission04-reminder-scheduler",
        )
        try:
            reminder_sent = reminder.emit_once(
                trading_date,
                checked_at=now,
                lease=lease,
                authenticated=authenticated,
                workers_armed=armed,
            )
            return alert_sent or reminder_sent
        finally:
            self.repository.release_worker_lease(lease)

    def _dispatch_recovery_alerts(self, attempted_at: datetime) -> bool:
        try:
            lease = self.repository.acquire_worker_lease(
                self.recovery_lease_name,
                lease_duration=timedelta(minutes=5),
                lease_name=self.recovery_lease_name,
            )
        except LeaseUnavailableError:
            return False

        sent = False
        try:
            events = self.repository.pending_recovery_alerts(limit=100)
            for event in events:
                trade_id = event.payload.get("trade_id")
                reason = event.payload.get("reason")
                trade_text = trade_id.strip() if isinstance(trade_id, str) else ""
                reason_text = reason.strip() if isinstance(reason, str) else ""
                if not trade_text:
                    trade_text = "unavailable"
                if not reason_text:
                    reason_text = "recovery verification failed"
                content = OperatorAlertContent(
                    message=(
                        f"{self.mission_label} RECOVERY_REQUIRED (PAPER ONLY)\n"
                        f"Trade ID: {trade_text}\nReason: {reason_text[:240]}"
                    )
                )
                try:
                    self.delivery.emit(content)
                except ReminderDeliveryError as exc:
                    self.repository.update_recovery_alert_state(
                        event.event_id,
                        state="FAILED",
                        attempted_at=attempted_at,
                        lease=lease,
                    )
                    _LOGGER.warning(
                        "Mission 04 recovery alert delivery failed event_id=%s category=%s",
                        event.event_id,
                        type(exc).__name__,
                    )
                else:
                    self.repository.update_recovery_alert_state(
                        event.event_id,
                        state="SENT",
                        attempted_at=attempted_at,
                        lease=lease,
                    )
                    sent = True
        finally:
            self.repository.release_worker_lease(lease)
        return sent

    def _dispatch_lot_alerts(self, attempted_at: datetime) -> bool:
        try:
            lease = self.repository.acquire_worker_lease(
                self.recovery_lease_name,
                lease_duration=timedelta(minutes=5),
                lease_name=self.recovery_lease_name,
            )
        except LeaseUnavailableError:
            return False
        sent = False
        try:
            for event in self.repository.pending_lot_alerts(limit=100):
                payload = event.payload
                def display(value):
                    return "Unavailable" if value is None else str(value)

                def local_time(value):
                    return parse_utc(value).astimezone(_IST).strftime("%Y-%m-%d %H:%M:%S IST")

                action = "ENTRY" if event.event_type == "PAPER_LOT_ENTRY" else "EXIT"
                price_label = "option premium" if payload.get("instrument_kind") == "OPTION" else "futures price"
                lines = [
                    f"{self.mission_label} LOT {payload['lot_number']} {action} (PAPER ONLY)",
                    f"Contract: {payload['contract']} · {payload['direction']}",
                    f"Quantity: {payload['quantity']}",
                    f"Entry time: {local_time(payload['entry_at'])}",
                    f"Entry spot reference: {display(payload['entry_spot'])}",
                    f"Entry {price_label}: {payload['entry_price']}",
                    f"Target ({payload['target_basis']}): {payload['target']}",
                    f"Stop-loss: {payload['stop_loss']}",
                ]
                if action == "EXIT":
                    lines.extend([
                        f"Exit time: {local_time(payload['exit_at'])}",
                        f"Exit spot reference: {display(payload['exit_spot'])}",
                        f"Exit {price_label}: {payload['exit_price']}",
                        f"Exit reason: {payload['exit_reason']}",
                        f"Realized gross P&L: {payload['gross_pnl']}",
                    ])
                try:
                    if isinstance(self.delivery, ConsoleReminderDelivery):
                        raise ReminderDeliveryError("Telegram delivery is not configured.")
                    self.delivery.emit(OperatorAlertContent(message="\n".join(lines)))
                except ReminderDeliveryError as exc:
                    self.repository.update_lot_alert_state(
                        event.event_id, state="FAILED", attempted_at=attempted_at, lease=lease,
                    )
                    _LOGGER.warning(
                        "Paper lot alert delivery failed event_id=%s category=%s",
                        event.event_id, type(exc).__name__,
                    )
                else:
                    self.repository.update_lot_alert_state(
                        event.event_id, state="SENT", attempted_at=attempted_at, lease=lease,
                    )
                    sent = True
        finally:
            self.repository.release_worker_lease(lease)
        return sent

    def _calendar_for(self, trading_date: date) -> TradingCalendar:
        path = self.calendar_dir / f"nse_trading_calendar_{trading_date.year}.json"
        if not path.is_file():
            if trading_date.year == 2026:
                legacy_path = self.calendar_dir / "nse_equity_derivatives_calendar_2026.json"
                if legacy_path.is_file():
                    path = legacy_path
        if not path.is_file():
            return TradingCalendar(
                None,
                load_error="calendar artifact is missing",
            )
        return TradingCalendar.from_file(path)

    async def _run(self) -> None:
        try:
            await self.evaluate_once(catch_up=True)
        except Exception as exc:
            _LOGGER.error(
                "Mission 04 reminder scheduler initial evaluation failed category=%s",
                type(exc).__name__,
            )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.poll_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            try:
                await self.evaluate_once(catch_up=False)
            except Exception as exc:
                _LOGGER.error(
                    "Mission 04 reminder scheduler evaluation failed category=%s",
                    type(exc).__name__,
                )
                continue
