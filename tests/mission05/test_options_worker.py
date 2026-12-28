from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.mission04.instrument_registry import MasterFreshnessPolicy, SpotInstrument
from app.mission04.models import Direction
from app.mission04.worker import AuthenticationStatus, FakeAuthenticationReadiness
from app.mission05.database import Mission05Database
from app.mission05.entry_engine import IntrabarSetup
from app.mission05.option_market_data import OptionMarketDataError, OptionQuote
from app.mission05.option_selection import OptionContract
from app.mission05.options_worker import Mission05OptionsWorker
from app.mission05.repository import Mission05Repository
from tests.mission04.test_phase8_orchestration import _calendar_open, _Clock, _policy, _ReadyMaster
from tests.mission05.test_mission05_stream import SETUP
from tests.mission05.test_mission05_worker import FakeStream, Quotes


IST = ZoneInfo("Asia/Kolkata")
SPOT = SpotInstrument("NSE", "INDICES", "EQ", "NIFTY 50", 256265, "NIFTY 50")


class SpotQuotes(Quotes):
    def spot_instrument(self, reference_at):
        return SPOT


class Options:
    def __init__(self, clock):
        self.clock = clock
        self.price = Decimal("100")
        self.fail = False

    def verify(self):
        pass

    def select(self, spot, direction):
        if self.fail:
            raise OptionMarketDataError("unavailable")
        return OptionContract(
            "TEST-CE" if direction is Direction.LONG else "TEST-PE",
            1 if direction is Direction.LONG else 2, datetime(2026, 12, 29).date(),
            200, "CE" if direction is Direction.LONG else "PE", 65, Decimal("0.05"),
        )

    def quote(self, contract):
        return OptionQuote(contract, self.price, self.clock(), self.clock())


def _worker(tmp_path, monkeypatch, direction=Direction.LONG):
    now = datetime(2026, 12, 16, 9, 45, tzinfo=IST)
    clock = _Clock(now)
    repo = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite"), clock=clock)
    spot = SpotQuotes(clock)
    options = Options(clock)
    candle = replace(
        SETUP.candle, candle_open_at=now - timedelta(minutes=15), candle_close_at=now,
        received_at=now, **({"open": 102, "low": 98, "close": 100}
                            if direction is Direction.SHORT else {}),
    )
    setup = IntrabarSetup(candle, 101, direction)
    monkeypatch.setattr(
        "app.mission05.options_worker.load_strategy_history",
        lambda *args, **kwargs: SimpleNamespace(
            prepared=SimpleNamespace(heikin_ashi_candles=(candle,), dwma_values=(101,)),
            evaluated_at=clock(),
        ),
    )
    monkeypatch.setattr("app.mission05.options_worker.current_setup", lambda *args, **kwargs: setup)
    worker = Mission05OptionsWorker(
        repo, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, now - timedelta(seconds=1), "verified-auth")
        ),
        spot_provider=spot, futures_provider=spot, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test", "test"), stream_factory=FakeStream, option_provider=options,
    )
    worker.run_cycle()
    stream = worker._stream
    clock.value += timedelta(seconds=1)
    stream.send(105 if direction is Direction.LONG else 97, clock())
    worker.run_cycle()
    trade = worker.ledger.for_date(now.date())[0]
    return worker, clock, stream, options, trade


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_option_entry_two_lots_and_trailing_exit(tmp_path, monkeypatch, direction):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch, direction)
    assert trade.contract.option_type == ("CE" if direction is Direction.LONG else "PE")
    assert len(trade.lots) == 2
    options.price = Decimal("120")
    clock.value += timedelta(seconds=1)
    stream.send(155 if direction is Direction.LONG else 55, clock())
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert trade.lots[0].reason == "TARGET_50"
    assert trade.lots[1].exit_at is None
    clock.value += timedelta(seconds=1)
    stream.send(190 if direction is Direction.LONG else 20, clock())
    worker.run_cycle()
    clock.value += timedelta(seconds=1)
    stream.send(160 if direction is Direction.LONG else 50, clock())
    options.price = Decimal("110")
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert trade.status == "CLOSED"
    assert trade.lots[1].reason == "TRAILING_30"
    worker.stop()


def test_restart_requires_recovery_but_squares_off_with_option_quote(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    worker._stop_stream()
    worker.stop()
    clock.value += timedelta(seconds=1)
    worker.run_cycle()
    assert worker.ledger.get(trade.trade_id).status == "RECOVERY_REQUIRED"
    worker.authentication.status = AuthenticationStatus(True, clock(), "new-auth")
    clock.value = clock.value.replace(hour=15, minute=0)
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert trade.status == "CLOSED"
    assert [lot.reason for lot in trade.lots] == ["SQUARE_OFF", "SQUARE_OFF"]
    worker.stop()


def test_gap_through_both_targets_closes_both_lots(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    clock.value += timedelta(seconds=1)
    stream.send(205, clock())
    worker.run_cycle()
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert [lot.reason for lot in trade.lots] == ["TARGET_50", "TARGET_100"]
    worker.stop()


def test_missing_option_quote_at_target_requires_recovery_without_fill(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    options.fail = True
    clock.value += timedelta(seconds=1)
    stream.send(155, clock())
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert trade.status == "RECOVERY_REQUIRED"
    assert all(lot.exit_at is None for lot in trade.lots)
    worker.stop()


def test_stream_credential_change_requires_recovery(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    worker._credentials = lambda: ("test", "new-session")
    clock.value += timedelta(seconds=1)
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert trade.status == "RECOVERY_REQUIRED"
    assert all(lot.exit_at is None for lot in trade.lots)
    worker.stop()


def test_ticks_during_first_lot_quote_preserve_trailing_exit(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    original_quote = options.quote
    triggered = False

    def quote_with_ticks(contract):
        nonlocal triggered
        if not triggered:
            triggered = True
            clock.value += timedelta(seconds=1)
            stream.send(190, clock())
            clock.value += timedelta(seconds=1)
            stream.send(160, clock())
        return original_quote(contract)

    options.quote = quote_with_ticks
    clock.value += timedelta(seconds=1)
    stream.send(155, clock())
    worker.run_cycle()
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert [lot.reason for lot in trade.lots] == ["TARGET_50", "TRAILING_30"]
    assert trade.peak_spot == Decimal("190")
    worker.stop()


def test_opposite_signal_takes_priority_over_pending_target(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    now = clock()
    candle = replace(
        SETUP.candle, candle_open_at=now.replace(second=0) - timedelta(minutes=15),
        candle_close_at=now.replace(second=0), received_at=now,
        open=102, low=98, close=100,
    )
    setup = IntrabarSetup(candle, 101, Direction.SHORT)
    worker._setup = setup
    session = worker.repository.get_session(trade.session_id)
    worker._latch.arm(setup, session.auth_baseline_at, now=clock())
    clock.value += timedelta(seconds=1)
    stream.send(155, clock())
    clock.value += timedelta(seconds=1)
    stream.send(97, clock())
    worker.run_cycle()
    trades = worker.ledger.for_date(trade.trading_date)
    assert all(lot.reason == "STOP_LOSS" for lot in trades[0].lots)
    assert trades[1].contract.option_type == "PE"
    worker._stop_stream()
    worker.stop()


def test_square_off_takes_priority_over_pending_target(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    clock.value = clock.value.replace(hour=14, minute=59, second=59)
    stream.send(155, clock())
    clock.value += timedelta(seconds=1)
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert [lot.reason for lot in trade.lots] == ["SQUARE_OFF", "SQUARE_OFF"]
    worker.stop()


def test_opposite_signal_reverses_into_separately_quoted_put(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    now = clock()
    candle = replace(
        SETUP.candle, candle_open_at=now.replace(second=0) - timedelta(minutes=15),
        candle_close_at=now.replace(second=0), received_at=now,
        open=102, low=98, close=100,
    )
    setup = IntrabarSetup(candle, 101, Direction.SHORT)
    worker._setup = setup
    session = worker.repository.get_session(trade.session_id)
    worker._latch.arm(setup, session.auth_baseline_at, now=clock())
    clock.value += timedelta(seconds=1)
    stream.send(97, clock())
    worker.run_cycle()
    trades = worker.ledger.for_date(trade.trading_date)
    assert len(trades) == 2
    assert trades[0].status == "CLOSED"
    assert all(lot.reason == "STOP_LOSS" for lot in trades[0].lots)
    assert trades[1].contract.option_type == "PE"
    assert trades[1].entry_at == trades[0].lots[0].exit_at
    long_candle = replace(
        SETUP.candle, candle_open_at=now.replace(second=0) - timedelta(minutes=15),
        candle_close_at=now.replace(second=0), received_at=now,
    )
    long_setup = IntrabarSetup(long_candle, 101, Direction.LONG)
    worker._setup = long_setup
    session = worker.repository.get_session(trade.session_id)
    worker._latch.arm(long_setup, session.auth_baseline_at, now=clock())
    clock.value += timedelta(seconds=1)
    stream.send(105, clock())
    worker.run_cycle()
    trades = worker.ledger.for_date(trade.trading_date)
    assert len(trades) == 2
    assert trades[1].status == "CLOSED"
    assert all(lot.reason == "STOP_LOSS" for lot in trades[1].lots)
    worker.stop()


def test_unavailable_reverse_option_closes_existing_position_without_new_entry(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    original_select = options.select

    def select(spot, direction):
        if direction is Direction.SHORT:
            raise OptionMarketDataError("No PE quote")
        return original_select(spot, direction)

    options.select = select
    now = clock()
    candle = replace(
        SETUP.candle, candle_open_at=now.replace(second=0) - timedelta(minutes=15),
        candle_close_at=now.replace(second=0), received_at=now,
        open=102, low=98, close=100,
    )
    setup = IntrabarSetup(candle, 101, Direction.SHORT)
    worker._setup = setup
    session = worker.repository.get_session(trade.session_id)
    worker._latch.arm(setup, session.auth_baseline_at, now=clock())
    clock.value += timedelta(seconds=1)
    stream.send(97, clock())
    worker.run_cycle()
    trades = worker.ledger.for_date(trade.trading_date)
    assert len(trades) == 1
    assert trades[0].status == "CLOSED"
    assert all(lot.reason == "STOP_LOSS" for lot in trades[0].lots)
    worker.stop()


def test_stop_after_reversal_cutoff_closes_without_reentry(tmp_path, monkeypatch):
    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch)
    clock.value = clock.value.replace(hour=12, minute=45, second=1)
    candle = replace(
        SETUP.candle, candle_open_at=clock().replace(minute=30, second=0),
        candle_close_at=clock().replace(second=0), received_at=clock(),
        open=102, low=98, close=100,
    )
    setup = IntrabarSetup(candle, 101, Direction.SHORT)
    worker._setup = setup
    session = worker.repository.get_session(trade.session_id)
    worker._latch.arm(setup, session.auth_baseline_at, now=clock())
    stream.send(97, clock())
    worker.run_cycle()
    trades = worker.ledger.for_date(trade.trading_date)
    assert len(trades) == 1
    assert all(lot.reason == "STOP_LOSS" for lot in trades[0].lots)
    worker.stop()


def test_activity_displays_per_lot_option_premiums_and_pnl(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.mission05_ui import MISSION05_UI_HTML, MISSION05_UI_SCRIPT, router

    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch, Direction.SHORT)
    options.price = Decimal("120")
    clock.value += timedelta(seconds=1)
    stream.send(55, clock())
    worker.run_cycle()
    app = FastAPI()
    app.include_router(router)
    app.state.mission05_repository = worker.repository
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission05/activity/2026-12-16")
    assert response.status_code == 200
    displayed = response.json()["trades"][0]
    assert displayed["option_type"] == "PE"
    assert displayed["lots"][0]["entry_option_price"] == 100
    assert displayed["lots"][0]["exit_option_price"] == 120
    assert displayed["lots"][0]["gross_pnl"] == 1300
    assert displayed["lots"][1]["exit_option_price"] is None
    assert "mission05-contract" in MISSION05_UI_HTML
    assert "Entry option premium" in MISSION05_UI_SCRIPT
    worker._stop_stream()
    worker.stop()


def test_option_entry_and_exit_alerts_report_bought_premium_pnl(tmp_path, monkeypatch):
    import asyncio
    from app.mission05.recovery_scheduler import Mission05RecoveryScheduler
    from tests.mission04.test_reminder_scheduler import _Delivery

    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch, Direction.SHORT)
    options.price = Decimal("120")
    clock.value += timedelta(seconds=1)
    stream.send(55, clock())
    worker.run_cycle()
    delivery = _Delivery()
    scheduler = Mission05RecoveryScheduler(
        worker.repository.database, auth_status=lambda _: True,
        delivery=delivery, clock=clock,
    )
    scheduler.repository._clock = clock
    assert asyncio.run(scheduler.evaluate_once())
    messages = [content.message for content in delivery.messages]
    assert len(messages) == 3
    assert all("Entry option premium: 100" in message for message in messages)
    assert any("Exit option premium: 120" in message and "Realized gross P&L: 1300" in message
               for message in messages)
    worker._stop_stream()
    worker.stop()


def test_trading_status_displays_option_contract_and_open_quantity(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import app.routes.mission05_ui as route

    worker, clock, stream, options, trade = _worker(tmp_path, monkeypatch, Direction.SHORT)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock().astimezone(tz) if tz else clock().replace(tzinfo=None)

    monkeypatch.setattr(route, "datetime", FixedDateTime)
    app = FastAPI()
    app.include_router(route.router)
    app.state.kite_auth = None
    app.state.mission04_repository = None
    app.state.mission05_repository = worker.repository
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission05/status")
    assert response.status_code == 200
    position = response.json()["position"]
    assert (position["contract"], position["option_type"], position["quantity"]) == ("TEST-PE", "PE", 130)
    assert position["entry_spot"] == 105
    assert position["latest_price"] == 100
    assert position["lot_status"]["remaining_lots"] == 2
    worker._stop_stream()
    worker.stop()


@pytest.mark.parametrize(("now", "expiry"), [
    (datetime(2026, 12, 28, 9, 45, tzinfo=IST), datetime(2027, 1, 5).date()),
    (datetime(2027, 3, 16, 9, 45, tzinfo=IST), datetime(2027, 3, 23).date()),
])
def test_worker_uses_actual_next_week_master_contract_without_futures(tmp_path, monkeypatch, now, expiry):
    from app.mission04.calendar import CalendarResult, CalendarStatus
    from app.mission04.market_data import SpotQuote
    from app.mission05.option_market_data import KiteOptionMarketData
    from tests.mission05.test_provisional_calendar import CALENDAR
    from app.mission04.calendar import TradingCalendar

    clock = _Clock(now)
    repo = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite"), clock=clock)

    class Calendar:
        def evaluate(self, trading_date, *, checked_at):
            return CalendarResult(CalendarStatus.OPEN, trading_date, "synthetic", "synthetic")

    class Spot(SpotQuotes):
        def fetch_latest_spot_quote(self, instrument):
            return SpotQuote(instrument, 24525, clock(), clock(), "synthetic")

        def fetch_futures_quote(self, instrument):
            raise AssertionError("Futures quotes are forbidden.")

    class Kite:
        def instruments(self, exchange):
            assert exchange == "NFO"
            return [{
                "exchange": "NFO", "segment": "NFO-OPT", "name": "NIFTY",
                "instrument_type": "CE", "expiry": expiry,
                "strike": 24650, "tradingsymbol": "NIFTY-24650-CE",
                "instrument_token": 1234, "lot_size": 75, "tick_size": 0.05,
            }]

        def quote(self, key):
            assert key == "NFO:NIFTY-24650-CE"
            return {key: {"instrument_token": 1234, "last_price": 123.5, "timestamp": clock()}}

    class Auth:
        def create_kite_client(self, *, verify_profile=False):
            assert verify_profile
            return Kite()

    spot = Spot(clock)
    options = KiteOptionMarketData(
        Auth(), clock=clock, quote_max_age=timedelta(seconds=30),
        clock_skew=timedelta(seconds=1),
    )
    candle = replace(
        SETUP.candle, candle_open_at=now - timedelta(minutes=15), candle_close_at=now,
        received_at=now, open=24510, high=24540, low=24500, close=24530,
    )
    setup = IntrabarSetup(candle, 24520, Direction.LONG)
    monkeypatch.setattr(
        "app.mission05.options_worker.load_strategy_history",
        lambda *args, **kwargs: SimpleNamespace(
            prepared=SimpleNamespace(heikin_ashi_candles=(candle,), dwma_values=(24520,)),
            evaluated_at=clock(),
        ),
    )
    monkeypatch.setattr("app.mission05.options_worker.current_setup", lambda *args, **kwargs: setup)
    worker = Mission05OptionsWorker(
        repo, clock=clock, calendar=(
            TradingCalendar.from_file(CALENDAR) if now.year == 2027 else Calendar()
        ),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, now - timedelta(seconds=1), "verified-auth")
        ),
        spot_provider=spot, futures_provider=spot, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test", "test"), stream_factory=FakeStream, option_provider=options,
    )
    worker.run_cycle()
    stream = worker._stream
    clock.value += timedelta(seconds=1)
    stream.send(24541, clock())
    worker.run_cycle()
    trade = worker.ledger.for_date(now.date())[0]
    assert (trade.contract.expiry.isoformat(), trade.contract.strike, trade.contract.lot_size) == (
        expiry.isoformat(), 24650, 75,
    )
    assert trade.entry_price == Decimal("123.5")
    clock.value += timedelta(seconds=1)
    stream.send(24575, clock())
    worker.run_cycle()
    trade = worker.ledger.get(trade.trade_id)
    assert trade.lots[0].reason == "TARGET_50"
    worker._stop_stream()
    worker.stop()
