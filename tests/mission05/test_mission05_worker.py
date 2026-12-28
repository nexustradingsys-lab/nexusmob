from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.market_data import SpotQuote
from app.mission04.paper_execution import FuturesQuote
from app.mission04.worker import AuthenticationStatus, FakeAuthenticationReadiness, WorkerRunError
from app.mission05.database import Mission05Database
from app.mission05.repository import Mission05Repository
from app.mission05.worker import Mission05Worker
from tests.mission04.test_phase8_orchestration import (
    _calendar_open, _Clock, _FlatCompletedSpot, _policy, _ReadyMaster,
)


class FakeStream:
    def __init__(self, instrument, latch, *, clock, report):
        self.instrument = instrument
        self.latch = latch
        self.report = report
        self.started = False

    def start(self, api_key, token):
        self.started = True
        self.latch.connected()
        self.report("CONNECTED")

    def stop(self):
        self.started = False
        self.latch.disconnected()

    def send(self, price, now):
        self.latch.offer(SpotQuote(self.instrument, price, now, now, "test"))


class Quotes:
    def __init__(self, clock):
        self.clock = clock

    def fetch_latest_spot_quote(self, instrument):
        return SpotQuote(instrument, 105, self.clock(), self.clock(), "test")

    def fetch_historical_spot_candles(self, instrument, **kwargs):
        return _FlatCompletedSpot().fetch_historical_spot_candles(instrument, **kwargs)

    def fetch_futures_quote(self, instrument):
        return FuturesQuote(
            instrument, Decimal("25000"), Decimal("0.05"),
            self.clock(), self.clock(), "test",
        )


def test_legacy_mission05_futures_worker_cannot_run(tmp_path):
    now = datetime(2026, 12, 16, 9, 45, tzinfo=ZoneInfo("Asia/Kolkata"))
    clock = _Clock(now)
    repository = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite"), clock=clock)
    quotes = Quotes(clock)
    worker = Mission05Worker(
        repository, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(AuthenticationStatus(True, now, "auth")),
        spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test", "test"), stream_factory=FakeStream,
    )
    with pytest.raises(WorkerRunError, match="futures worker is disabled"):
        worker.run_cycle()
    assert repository.get_trade_by_date(now.date()) is None
