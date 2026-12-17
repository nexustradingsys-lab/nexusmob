from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from app.mission04.calendar import TradingCalendar, is_trading_day
from app.mission04.database import Mission04Database
from app.mission04.reminder import Mission04Reminder, ReminderDelivery
from app.mission04.repository import Mission04Repository


_IST = ZoneInfo("Asia/Kolkata")
_REMINDER_TIME = time(9, 10)


class Mission04ReminderScheduler:
    """Reminder-only scheduler; it never creates or starts the trading worker."""

    def __init__(
        self,
        database: Mission04Database,
        *,
        auth_status: Callable[[datetime], bool],
        delivery: ReminderDelivery,
        clock: Callable[[], datetime] | None = None,
        calendar_dir: str | Path | None = None,
        poll_interval_seconds: float = 30.0,
    ) -> None:
        self.database = database
        self.repository = Mission04Repository(database)
        self.auth_status = auth_status
        self.delivery = delivery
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
        local = now.astimezone(_IST)
        trading_date = local.date()
        local_time = local.timetz().replace(tzinfo=None)
        if local_time < _REMINDER_TIME:
            return False
        if catch_up and trading_date in self._catch_up_dates:
            return False
        if trading_date in self._catch_up_dates:
            return False
        if not is_trading_day(
            trading_date,
            calendar_dir=self.calendar_dir,
            checked_at=now,
        ):
            if catch_up:
                self._catch_up_dates.add(trading_date)
            return False

        if catch_up:
            self._catch_up_dates.add(trading_date)

        try:
            authenticated = bool(self.auth_status(now))
        except Exception:
            authenticated = False
        if authenticated:
            return False

        calendar = self._calendar_for(trading_date)
        reminder = Mission04Reminder(self.repository, calendar, self.delivery)
        lease = self.repository.acquire_worker_lease(
            "mission04-reminder-scheduler",
            lease_duration=timedelta(minutes=5),
            lease_name="mission04-reminder-scheduler",
        )
        try:
            return reminder.emit_once(
                trading_date,
                checked_at=now,
                lease=lease,
                authenticated=False,
            )
        finally:
            self.repository.release_worker_lease(lease)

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
                max_age=timedelta(days=7),
                load_error="calendar artifact is missing",
            )
        return TradingCalendar.from_file(path, max_age=timedelta(days=7))

    async def _run(self) -> None:
        try:
            await self.evaluate_once(catch_up=True)
        except Exception:
            pass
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
            except Exception:
                continue
