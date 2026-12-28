from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.mission04.calendar import CalendarStatus, TradingCalendar
from app.mission04.candle_engine import CandleEngineError, TradingSessionWindow
from app.mission04.market_data import HistoricalCandleBatch
from app.mission04.strategy_history import load_strategy_history
from app.mission05.options_worker import _approved_provisional_calendar
from tests.mission05.test_options_worker import SPOT


IST = ZoneInfo("Asia/Kolkata")
CALENDAR = Path(__file__).resolve().parents[2] / "data" / "mission04" / "nse_trading_calendar_2027.json"


class HistoricalSpot:
    def __init__(self, calendar):
        self.calendar = calendar

    def fetch_historical_spot_candles(self, instrument, *, start_at, end_at, interval):
        candles = []
        day = start_at.date()
        while day <= end_at.date():
            result = self.calendar.evaluate(day, checked_at=end_at)
            if result.status is CalendarStatus.OPEN:
                candle = datetime.combine(day, time(9, 15), IST)
                close = min(datetime.combine(day, time(15, 30), IST), end_at)
                while candle + timedelta(minutes=15) <= close:
                    candles.append({
                        "date": candle, "open": 100, "high": 101, "low": 99, "close": 100,
                    })
                    candle += timedelta(minutes=15)
            day += timedelta(days=1)
        return HistoricalCandleBatch(
            instrument=instrument, interval=interval, requested_start_at=start_at,
            requested_end_at=end_at, fetched_at=end_at, source="synthetic", candles=tuple(candles),
        )


def test_approval_is_specific_to_supplied_calendar_and_date_range():
    calendar = TradingCalendar.from_file(CALENDAR)
    now = datetime(2027, 3, 16, 9, 45, tzinfo=IST)
    assert _approved_provisional_calendar(calendar.evaluate(now.date(), checked_at=now))
    after = now.replace(month=4, day=1)
    assert not _approved_provisional_calendar(calendar.evaluate(after.date(), checked_at=after))


def test_option_history_accepts_approved_provisional_but_default_still_rejects():
    calendar = TradingCalendar.from_file(CALENDAR)
    now = datetime(2027, 3, 16, 9, 45, tzinfo=IST)
    window = TradingSessionWindow(
        trading_date=now.date(), open_at=now.replace(hour=9, minute=15),
        close_at=now.replace(hour=15, minute=0), calendar_version="test",
        source_reference="operator-approved provisional calendar",
    )
    args = (HistoricalSpot(calendar), SPOT, calendar)
    kwargs = dict(session_window=window, requested_at=now, clock=lambda: now)
    with pytest.raises(CandleEngineError, match="calendar is unverified"):
        load_strategy_history(*args, **kwargs)
    history = load_strategy_history(
        *args, **kwargs, allow_provisional=_approved_provisional_calendar,
    )
    assert len(history.completed.accepted) > 10
    assert history.prepared.dwma_values[-1] is not None
