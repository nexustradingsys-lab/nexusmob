from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.market_data import SpotQuote
from app.mission04.models import Direction, TradeState
from app.mission04.paper_execution import FuturesQuote
from app.mission04.worker import AuthenticationStatus, FakeAuthenticationReadiness
from app.mission05.database import Mission05Database
from app.mission05.entry_engine import IntrabarSetup, STRATEGY_VERSION
from app.mission05.repository import Mission05Repository
from app.mission05.worker import Mission05Worker
from tests.mission04.test_phase8_orchestration import (
    _calendar_open, _Clock, _FlatCompletedSpot, _policy, _ReadyMaster,
)
from tests.mission05.test_mission05_stream import SETUP


IST = ZoneInfo("Asia/Kolkata")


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


@pytest.mark.parametrize(
    ("direction", "level", "breach", "target"),
    [(Direction.LONG, 104, 104.1, 205), (Direction.SHORT, 98, 97.9, 5)],
)
def test_stream_breach_opens_one_independent_paper_trade(
    tmp_path, monkeypatch, direction, level, breach, target
):
    now = datetime(2026, 12, 16, 9, 45, tzinfo=IST)
    clock = _Clock(now)
    repository = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite3"), clock=clock)
    quotes = Quotes(clock)
    candle = replace(
        SETUP.candle,
        candle_open_at=now - timedelta(minutes=15),
        candle_close_at=now,
        received_at=now,
        **({"open": 102, "low": 98, "close": 100} if direction is Direction.SHORT else {}),
    )
    setup = IntrabarSetup(candle, 101, direction)
    monkeypatch.setattr(
        "app.mission05.worker.load_strategy_history",
        lambda *args, **kwargs: SimpleNamespace(
            prepared=SimpleNamespace(heikin_ashi_candles=(candle,), dwma_values=(101,)),
            evaluated_at=clock(),
        ),
    )
    monkeypatch.setattr("app.mission05.worker.current_setup", lambda *args, **kwargs: setup)
    worker = Mission05Worker(
        repository, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, now - timedelta(seconds=1), "verified-auth")
        ),
        spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
    )
    worker.run_cycle()
    assert repository.get_session_by_date(now.date()).strategy_version == STRATEGY_VERSION
    assert repository.worker_lease_is_active()
    with repository.database.connection(read_only=True) as connection:
        assert connection.execute("SELECT lease_name FROM worker_leases").fetchone()[0] == "mission05"
    stream = worker._stream
    assert stream is not None
    clock.value += timedelta(seconds=1)
    stream.send(level, clock())
    assert repository.get_trade_by_date(now.date()) is None
    clock.value += timedelta(seconds=1)
    stream.send(breach, clock())
    worker.run_cycle()

    trade = repository.get_trade_by_date(now.date())
    assert trade is not None
    assert trade.state is TradeState.OPEN
    assert trade.direction is direction
    assert trade.quantity == trade.contract.lot_size == 65
    assert trade.target_basis == "SPOT"
    assert trade.spot_entry_price == 105
    assert trade.target_price == target
    signal = repository.get_signal(trade.signal_id)
    assert signal.opportunity_at == clock()
    assert signal.values["spot_price"] == breach
    assert worker._stream is None
    worker.stop()
    clock.value += timedelta(seconds=20)
    resumed = Mission05Worker(
        Mission05Repository(Mission05Database(repository.database.path), clock=clock),
        clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, clock(), "reauthenticated")
        ),
        spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
    )
    resumed.run_cycle()
    assert resumed.repository.get_trade_by_date(now.date()).trade_id == trade.trade_id
    assert resumed.repository.get_trade_by_date(now.date()).state is TradeState.OPEN
    assert len(resumed.repository.trade_history(limit=10).trades) == 1
    resumed.stop()


def test_quote_fetch_crossing_confirmation_close_cannot_open_position(tmp_path, monkeypatch):
    now = datetime(2026, 12, 16, 9, 59, 58, tzinfo=IST)
    clock = _Clock(now)
    repository = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite3"), clock=clock)

    class SlowQuotes(Quotes):
        def fetch_futures_quote(self, instrument):
            clock.value += timedelta(seconds=2)
            return super().fetch_futures_quote(instrument)

    quotes = SlowQuotes(clock)
    candle = replace(
        SETUP.candle,
        candle_open_at=datetime(2026, 12, 16, 9, 30, tzinfo=IST),
        candle_close_at=datetime(2026, 12, 16, 9, 45, tzinfo=IST),
        received_at=datetime(2026, 12, 16, 9, 45, tzinfo=IST),
    )
    setup = IntrabarSetup(candle, 101, Direction.LONG)
    monkeypatch.setattr(
        "app.mission05.worker.load_strategy_history",
        lambda *args, **kwargs: SimpleNamespace(
            prepared=SimpleNamespace(heikin_ashi_candles=(candle,), dwma_values=(101,)),
            evaluated_at=clock(),
        ),
    )
    monkeypatch.setattr("app.mission05.worker.current_setup", lambda *args, **kwargs: setup)
    worker = Mission05Worker(
        repository, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, now - timedelta(seconds=1), "verified-auth")
        ),
        spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
    )
    worker.run_cycle()
    stream = worker._stream
    clock.value += timedelta(seconds=1)
    stream.send(105, clock())
    worker.run_cycle()
    assert repository.get_trade_by_date(now.date()) is None
    assert repository.recent_signals()[0].opportunity_at == now + timedelta(seconds=1)
    worker._stop_stream()
    worker.stop()
