from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.mission04.database import Mission04Database
from app.mission04.candle_engine import CandleEngineError, TradingSessionWindow
from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.intrabar_repository import Mission04IntrabarRepository
from app.mission04.intrabar_worker import Mission04IntrabarWorker
from app.mission04.market_data import SpotQuote
from app.mission04.models import Direction, TradeState
from app.mission04.paper_execution import FuturesQuote, FuturesQuoteUnavailableError
from app.mission04.worker import AuthenticationStatus, FakeAuthenticationReadiness
from app.mission05.entry_engine import IntrabarSetup, current_setup, evaluate_spot_tick
from app.mission05.stream import IntrabarTickLatch
from app.routes import mission04_ui
from app.routes.mission04_ui import activity_day
from tests.mission04.test_phase8_orchestration import (
    _calendar_open, _Clock, _policy, _ReadyMaster,
)
from tests.mission05.test_mission05_stream import SETUP
from tests.mission05.test_mission05_worker import FakeStream, Quotes
from tests.mission05.test_mission05_entry_engine import _prepared, _quote


IST = ZoneInfo("Asia/Kolkata")


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
@pytest.mark.parametrize(
    ("ticks", "exit_progress", "peak_progress"),
    [((50, 90, 61, 60, 99), 60, 90), ((50, 100, 60), 100, 100)],
)
def test_trailing_latch_preserves_ticks_while_first_exit_is_pending(
    direction, ticks, exit_progress, peak_progress,
):
    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    sign = 1 if direction is Direction.LONG else -1
    latch = IntrabarTickLatch(
        max_age=timedelta(seconds=30), clock_skew=timedelta(seconds=1),
        wake=lambda: None,
    )
    latch.connected()
    latch.watch_targets(direction, 1000, after=start)
    for seconds, progress in enumerate(ticks, 1):
        latch.offer(_quote(1000 + sign * progress, start + timedelta(seconds=seconds)))

    first = latch.take_target()
    assert first.quote.last_price == 1000 + sign * 50
    assert first.peak is None
    latch.watch_targets(
        direction, 1000, after=start, first_lot_exited=True,
        initial_peak=(1000 + sign * 50, start + timedelta(seconds=1)),
    )
    trailing = latch.take_target()
    assert trailing.quote.last_price == 1000 + sign * exit_progress
    assert trailing.peak == (Decimal(1000 + sign * peak_progress), start + timedelta(seconds=2))
    assert latch.target_peak() == trailing.peak


@pytest.mark.parametrize(
    ("hour", "minute", "open_", "close", "high", "low", "dwma", "direction", "level", "breach"),
    [
        (10, 0, 25423.534326986657, 25394.8125, 25423.534326986657,
         25369.3, 25397.28573553719, Direction.SHORT, 25369.3, 25369.29),
        (12, 15, 25369.553362943334, 25384.8375, 25420.0,
         25347.25, 25374.369012396695, Direction.LONG, 25420.0, 25420.01),
    ],
)
def test_december_23_observed_setups_require_strict_live_breakout(
    hour, minute, open_, close, high, low, dwma, direction, level, breach,
):
    opened = datetime(2026, 12, 23, hour, minute, tzinfo=IST)
    now = opened + timedelta(minutes=15, seconds=1)
    prepared = _prepared(
        opened=opened, open_=open_, close=close, high=high, low=low, dwma=dwma
    )
    window = TradingSessionWindow(
        trading_date=opened.date(),
        open_at=opened.replace(hour=9, minute=15),
        close_at=opened.replace(hour=15, minute=0),
        calendar_version="test", source_reference="test",
    )
    setup = current_setup(prepared, session_window=window, evaluated_at=now)
    assert setup.direction is direction
    args = {
        "auth_baseline_at": opened.replace(hour=9, minute=45),
        "evaluated_at": now,
        "max_age": timedelta(seconds=30),
        "clock_skew": timedelta(seconds=1),
        "cutoff": time(15),
    }
    assert not evaluate_spot_tick(setup, _quote(level, now), **args)
    assert evaluate_spot_tick(setup, _quote(breach, now), **args)


@pytest.mark.parametrize(
    ("first_direction", "entry_tick", "opposite_tick"),
    [(Direction.SHORT, 979.9, 1040.1), (Direction.LONG, 1040.1, 979.9)],
)
@pytest.mark.parametrize(
    ("hour", "minute", "break_delay", "reverse", "failure"),
    [(10, 15, 1, True, None), (12, 30, 0, True, None),
     (12, 30, 1, False, None), (14, 15, 1, False, None),
     (10, 15, 1, True, "insert"),
     (10, 15, 1, True, "quote"), (10, 15, 1, True, "disconnect"),
     (10, 15, 1, True, "candles"), (10, 15, 1, False, "target"),
     (10, 15, 1, True, "priority")],
)
def test_intrabar_stop_atomically_reverses_at_same_quote(
    tmp_path, monkeypatch, first_direction, entry_tick, opposite_tick,
    hour, minute, break_delay, reverse, failure,
):
    start = datetime(2026, 12, 16, hour, minute, tzinfo=IST)
    clock = _Clock(start)
    repo = Mission04IntrabarRepository(
        Mission04Database(tmp_path / "mission04.sqlite3"), clock=clock
    )
    class TestQuotes(Quotes):
        futures_requests = 0

        def fetch_latest_spot_quote(self, instrument):
            return SpotQuote(instrument, 1010, self.clock(), self.clock(), "test")

        def fetch_futures_quote(self, instrument):
            self.futures_requests += 1
            return super().fetch_futures_quote(instrument)

    quotes = TestQuotes(clock)

    def setup_for(now):
        candle_open = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0,
        ) - timedelta(minutes=15)
        direction = (
            first_direction
            if now < start + timedelta(minutes=15) or now >= start + timedelta(minutes=30)
            else (Direction.LONG if first_direction is Direction.SHORT else Direction.SHORT)
        )
        candle = replace(
            SETUP.candle, candle_open_at=candle_open,
            candle_close_at=candle_open + timedelta(minutes=15),
            received_at=candle_open + timedelta(minutes=15),
            open=1000 if direction is Direction.LONG else 1020,
            close=1020 if direction is Direction.LONG else 1000,
            high=1040, low=980,
        )
        return IntrabarSetup(candle, 1010, direction)

    def history(*args, **kwargs):
        setup = setup_for(clock())
        return SimpleNamespace(
            prepared=SimpleNamespace(
                heikin_ashi_candles=(setup.candle,), dwma_values=(setup.dwma,)
            ),
            evaluated_at=clock(),
        )

    monkeypatch.setattr("app.mission04.intrabar_worker.load_strategy_history", history)
    monkeypatch.setattr(
        "app.mission04.intrabar_worker.current_setup",
        lambda *args, **kwargs: setup_for(clock()),
    )
    worker = Mission04IntrabarWorker(
        repo, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, start - timedelta(seconds=1), "verified-auth")
        ),
        spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
    )
    worker.run_cycle()
    stream = worker._stream
    clock.value += timedelta(seconds=1)
    stream.send(entry_tick, clock())
    worker.run_cycle()
    first = repo.get_trade_by_date(start.date())
    assert first.state is TradeState.OPEN
    assert first.direction is first_direction

    if failure == "target":
        def target_quote(instrument):
            price = 1200 if first_direction is Direction.LONG else 800
            return SpotQuote(instrument, price, clock(), clock(), "test")

        monkeypatch.setattr(quotes, "fetch_latest_spot_quote", target_quote)
        clock.value += timedelta(seconds=30)
        stream.send(1200 if first_direction is Direction.LONG else 800, clock())
        worker.run_cycle()
        assert repo.get_trade(first.trade_id).state is TradeState.CLOSED_TARGET
        clock.value = start + timedelta(minutes=15, seconds=1)
        worker.run_cycle()
        assert repo.trade_count_for_date(start.date()) == 1
        worker.stop()



        return

    clock.value = start + timedelta(minutes=15)
    stream.send(1010, clock())
    worker.run_cycle()
    clock.value += timedelta(seconds=break_delay)
    original_insert = repo._insert_trade
    original_quote = quotes.fetch_futures_quote
    if failure == "insert":
        def fail_insert(connection, trade):
            raise sqlite3.IntegrityError("synthetic insertion failure")

        monkeypatch.setattr(repo, "_insert_trade", fail_insert)
    elif failure == "quote":
        def fail_quote(instrument):
            raise FuturesQuoteUnavailableError("synthetic quote failure")

        monkeypatch.setattr(quotes, "fetch_futures_quote", fail_quote)
    elif failure == "priority":
        def target_quote(instrument):
            price = 1200 if first_direction is Direction.LONG else 800
            return SpotQuote(instrument, price, clock(), clock(), "test")

        monkeypatch.setattr(quotes, "fetch_latest_spot_quote", target_quote)
    elif failure == "candles":
        def fail_candles(*args):
            raise CandleEngineError("synthetic candle failure")

        monkeypatch.setattr(worker, "_completed_spot_selection", fail_candles)
    if failure == "disconnect":
        stream.latch.disconnected()
    else:
        if failure == "priority":
            stream.send(1200 if first_direction is Direction.LONG else 800, clock())
        stream.send(opposite_tick, clock())
    requests_before_stop = quotes.futures_requests
    worker.run_cycle()

    closed = repo.get_trade(first.trade_id)
    second = repo.get_trade_by_date(start.date())
    if failure in ("insert", "quote", "disconnect", "candles"):
        assert closed.state is TradeState.RECOVERY_REQUIRED
        assert repo.trade_count_for_date(start.date()) == 1
        assert repo.has_stream_recovery_lock(first.trade_id)
        worker.run_cycle()
        assert repo.get_trade(first.trade_id).state is TradeState.RECOVERY_REQUIRED
        monkeypatch.setattr(repo, "_insert_trade", original_insert)
        monkeypatch.setattr(quotes, "fetch_futures_quote", original_quote)
        worker._stop_stream()
        worker.stop()
        clock.value += timedelta(seconds=1)
        restarted = Mission04IntrabarWorker(
            Mission04IntrabarRepository(Mission04Database(repo.database.path), clock=clock),
            clock=clock, calendar=_calendar_open(),
            authentication=FakeAuthenticationReadiness(
                AuthenticationStatus(True, start - timedelta(seconds=1), "verified-auth")
            ),
            spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
            execution_policy=_policy(),
            master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
            credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
        )
        restarted.run_cycle()
        assert restarted.repository.get_trade(first.trade_id).state is TradeState.RECOVERY_REQUIRED
        clock.value = start.replace(hour=15, minute=0)
        restarted.run_cycle()
        assert restarted.repository.get_trade(first.trade_id).state is TradeState.CLOSED_SQUARE_OFF
        assert restarted.repository.trade_count_for_date(start.date()) == 1
        restarted.stop()
        return
    assert closed.state is TradeState.CLOSED_STOP_LOSS
    if reverse:
        assert quotes.futures_requests == requests_before_stop + 1
        assert second.state is TradeState.OPEN
        assert second.direction is not first.direction
        assert closed.exit_at == second.entry_at
        assert closed.exit_price == second.entry_price
        assert repo.trade_count_for_date(start.date()) == 2

        if failure == "priority":
            worker.stop()
            return
        clock.value = start + timedelta(minutes=30)
        stream.send(1010, clock())
        worker.run_cycle()
        clock.value += timedelta(seconds=1)
        stream.send(entry_tick, clock())
        worker.run_cycle()
        assert repo.get_trade(second.trade_id).state is TradeState.CLOSED_STOP_LOSS
        assert repo.trade_count_for_date(start.date()) == 2
        with pytest.raises(sqlite3.IntegrityError, match="at most two trades"):
            with repo.database.transaction() as connection:
                connection.execute(
                    "INSERT INTO paper_trades SELECT * FROM paper_trades WHERE trade_id = ?",
                    (second.trade_id,),
                )
    else:
        assert second.trade_id == first.trade_id
        assert repo.trade_count_for_date(start.date()) == 1
    worker.stop()


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
@pytest.mark.parametrize(
    "exit_kind",
    ["trail", "trail_gap", "buffered_trail", "target", "square_off", "stop", "stop_at_boundary", "direct_target",
     "early_square_off", "stale_square_off", "restart", "partial_failure", "partial_system_failure",
     "missing_peak", "peak_write_failure"],
)
def test_two_lots_partial_target_trail_and_reversal(
    tmp_path, monkeypatch, direction, exit_kind,
):
    start = datetime(2026, 12, 16, 10, 15, tzinfo=IST)
    clock = _Clock(start)
    repo = Mission04IntrabarRepository(
        Mission04Database(tmp_path / "mission04.sqlite3"), clock=clock
    )

    class TestQuotes(Quotes):
        futures_price = Decimal("25000")
        spot_price = 1010

        def fetch_latest_spot_quote(self, instrument):
            return SpotQuote(instrument, self.spot_price, clock(), clock(), "test")

        def fetch_futures_quote(self, instrument):
            return FuturesQuote(
                instrument, self.futures_price, Decimal("0.05"), clock(), clock(), "test"
            )

    quotes = TestQuotes(clock)
    opposite = Direction.SHORT if direction is Direction.LONG else Direction.LONG

    def setup_for(now):
        opened = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0,
        ) - timedelta(minutes=15)
        side = direction if now < start + timedelta(minutes=15) else opposite
        candle = replace(
            SETUP.candle, candle_open_at=opened,
            candle_close_at=opened + timedelta(minutes=15),
            received_at=opened + timedelta(minutes=15),
            open=1000 if side is Direction.LONG else 1020,
            close=1020 if side is Direction.LONG else 1000, high=1040, low=980,
        )
        return IntrabarSetup(candle, 1010, side)

    monkeypatch.setattr(
        "app.mission04.intrabar_worker.load_strategy_history",
        lambda *args, **kwargs: SimpleNamespace(
            prepared=SimpleNamespace(
                heikin_ashi_candles=(setup_for(clock()).candle,), dwma_values=(1010,)
            ),
            evaluated_at=clock(),
        ),
    )
    monkeypatch.setattr(
        "app.mission04.intrabar_worker.current_setup",
        lambda *args, **kwargs: setup_for(clock()),
    )
    worker = Mission04IntrabarWorker(
        repo, clock=clock, calendar=_calendar_open(),
        authentication=FakeAuthenticationReadiness(
            AuthenticationStatus(True, start - timedelta(seconds=1), "verified-auth")
        ),
        spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
        execution_policy=_policy(), master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
    )
    worker.run_cycle()
    stream = worker._stream
    clock.value += timedelta(seconds=1)
    stream.send(1040.1 if direction is Direction.LONG else 979.9, clock())
    worker.run_cycle()
    trade = repo.get_trade_by_date(start.date())
    assert trade.quantity == 2 * trade.contract.lot_size
    assert trade.spot_entry_price == 1010
    entry_alerts = repo.pending_lot_alerts()
    assert [event.event_type for event in entry_alerts] == ["PAPER_LOT_ENTRY"] * 2
    assert {event.payload["lot_number"] for event in entry_alerts} == {1, 2}
    for event in entry_alerts:
        assert event.payload["quantity"] == trade.contract.lot_size
        assert event.payload["entry_spot"] == trade.spot_entry_price
        assert event.payload["entry_price"] == trade.entry_price

    sign = 1 if direction is Direction.LONG else -1
    if exit_kind in ("direct_target", "early_square_off", "stale_square_off"):
        if exit_kind == "direct_target":
            clock.value += timedelta(seconds=1)
            quotes.spot_price = 1010 + sign * 100
            stream.send(quotes.spot_price, clock())
        else:
            clock.value = start.replace(hour=15, minute=0)
            if exit_kind == "early_square_off":
                quotes.spot_price = 1035
                stream.send(quotes.spot_price, clock())
        quotes.futures_price = Decimal("25060")
        worker.run_cycle()
        closed = repo.get_trade(trade.trade_id)
        assert closed.exit_reason.value == (
            "TARGET" if exit_kind == "direct_target" else "SQUARE_OFF"
        )
        lots = repo.lot_exits(trade.trade_id)
        expected_reasons = (
            ["TARGET_50", "TARGET_100"] if exit_kind == "direct_target"
            else ["SQUARE_OFF", "SQUARE_OFF"]
        )
        assert [lot.reason for lot in lots] == expected_reasons
        assert all(lot.exit_price == 25060 for lot in lots)
        expected_spot = None if exit_kind == "stale_square_off" else quotes.spot_price
        assert all(lot.spot_price == expected_spot for lot in lots)
        activity = activity_day(repo, start.date(), offset=0, limit=50)["trades"][0]
        assert [lot["exit_spot_price"] for lot in activity["lots"]] == [
            expected_spot, expected_spot
        ]
        assert activity["lots"][1]["trailing_floor"] is None
        if exit_kind == "stale_square_off":
            assert repo.trade_events(trade.trade_id)[-1].payload["spot_quote_status"] == (
                "STALE_OR_INVALID"
            )
        assert Decimal(repo.trade_events(trade.trade_id)[-1].payload["gross_pnl"]) == (
            sign * Decimal("7800")
        )
        worker.stop()
        return
    clock.value += timedelta(seconds=1)
    quotes.futures_price = Decimal("25050")
    quotes.spot_price = 1010 + sign * 50
    if exit_kind in ("partial_failure", "partial_system_failure"):
        with repo.database.transaction() as connection:
            table = "system_events" if exit_kind == "partial_system_failure" else "trade_events"
            connection.execute(
                f"CREATE TRIGGER reject_partial_event BEFORE INSERT ON {table} "
                "WHEN NEW.idempotency_key LIKE 'mission04:first-lot-target:%' "
                "BEGIN SELECT RAISE(ABORT, 'synthetic partial failure'); END"
            )
    stream.send(quotes.spot_price, clock())
    if exit_kind == "buffered_trail":
        for progress in (90, 61, 60):
            clock.value += timedelta(seconds=1)
            quotes.spot_price = 1010 + sign * progress
            stream.send(quotes.spot_price, clock())
    assert worker._wake.is_set()
    worker._wake.clear()
    worker.run_cycle()
    lots = repo.lot_exits(trade.trade_id)
    if exit_kind in ("partial_failure", "partial_system_failure"):
        assert lots == ()
        assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
        worker.stop()
        return
    assert [(lot.lot_number, lot.reason, lot.exit_price) for lot in lots] == [
        (1, "TARGET_50", 25050)
    ]
    assert repo.get_trade(trade.trade_id).state is TradeState.OPEN
    assert [(event.payload["lot_number"], event.payload["exit_reason"])
            for event in repo.pending_lot_alerts() if event.event_type == "PAPER_LOT_EXIT"] == [
        (1, "TARGET_50")
    ]
    activity = activity_day(repo, start.date(), offset=0, limit=50)["trades"][0]
    assert activity["gross_pnl"] == sign * 3250
    assert activity["lot_exits"][0]["reason"] == "TARGET_50"
    first, second = activity["lots"]
    assert first["entry_spot_price"] == second["entry_spot_price"] == 1010
    assert first["entry_futures_price"] == second["entry_futures_price"] == 25000
    assert first["exit_spot_price"] == 1010 + sign * 50
    assert first["exit_futures_price"] == 25050
    assert second["state"] == "OPEN" and second["exit_spot_price"] is None
    assert first["stop_loss"] == second["stop_loss"] == "Opposite HA/DWMA breakout"
    assert first["trailing_floor"] is None
    expected_floor = 1010 + sign * (60 if exit_kind == "buffered_trail" else 20)
    assert second["trailing_floor"] == expected_floor

    class ReplayDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock().astimezone(tz)

    monkeypatch.setattr(mission04_ui, "datetime", ReplayDatetime)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    position = mission04_ui.mission_status(request, repo)["position"]
    assert position["lot_status"]["remaining_lots"] == 1
    assert position["lot_status"]["trailing_floor"] == expected_floor
    assert position["gross_pnl"] == sign * 6500

    if exit_kind == "buffered_trail":
        assert repo.trailing_peak(trade.trade_id).spot_price == 1010 + sign * 90
        quotes.futures_price = Decimal("25060")
        worker.run_cycle()
        assert [lot.reason for lot in repo.lot_exits(trade.trade_id)] == [
            "TARGET_50", "TRAILING_30"
        ]
        assert repo.lot_exits(trade.trade_id)[1].spot_price == 1010 + sign * 60
        worker.stop()
        return

    if exit_kind in ("missing_peak", "peak_write_failure"):
        if exit_kind == "missing_peak":
            with repo.database.transaction() as connection:
                connection.execute(
                    "DELETE FROM mission04_trailing_peaks WHERE trade_id = ?", (trade.trade_id,)
                )
        else:
            def fail_peak_write(*args, **kwargs):
                raise sqlite3.OperationalError("simulated peak persistence failure")

            monkeypatch.setattr(repo, "record_trailing_peak", fail_peak_write)
            clock.value += timedelta(seconds=1)
            stream.send(1010 + sign * 70, clock())
        worker.run_cycle()
        assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
        assert repo.has_stream_recovery_lock(trade.trade_id)
        assert len(repo.lot_exits(trade.trade_id)) == 1
        if exit_kind == "missing_peak":
            activity = activity_day(repo, start.date(), offset=0, limit=50)["trades"][0]
            assert activity["lots"][1]["trailing_floor"] is None
        worker.stop()
        return

    if exit_kind == "restart":
        worker.stop()
        clock.value += timedelta(seconds=1)
        worker = Mission04IntrabarWorker(
            Mission04IntrabarRepository(Mission04Database(repo.database.path), clock=clock),
            clock=clock, calendar=_calendar_open(),
            authentication=FakeAuthenticationReadiness(
                AuthenticationStatus(True, start - timedelta(seconds=1), "verified-auth")
            ),
            spot_provider=quotes, futures_provider=quotes, instrument_metadata=_ReadyMaster(),
            execution_policy=_policy(),
            master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
            credentials=lambda: ("test-key", "test-token"), stream_factory=FakeStream,
        )
        worker.run_cycle()
        assert repo.get_trade(trade.trade_id).state is TradeState.RECOVERY_REQUIRED
        clock.value = start.replace(hour=15, minute=0)
        quotes.futures_price = Decimal("25060")
        worker.run_cycle()
        assert [lot.reason for lot in repo.lot_exits(trade.trade_id)] == [
            "TARGET_50", "SQUARE_OFF"
        ]
        assert repo.lot_exits(trade.trade_id)[1].spot_price is None
        assert repo.trade_events(trade.trade_id)[-1].payload["spot_quote_status"] == "UNAVAILABLE"
        worker.stop()
        return

    if exit_kind == "square_off":
        clock.value = start.replace(hour=15, minute=0)
        quotes.spot_price = 1035
        stream.send(quotes.spot_price, clock())
    elif exit_kind in ("stop", "stop_at_boundary"):
        clock.value = start + timedelta(minutes=15)
        if exit_kind == "stop_at_boundary":
            clock.value -= timedelta(seconds=1)
        quotes.spot_price = 1010 + sign * 70
        stream.send(quotes.spot_price, clock())
        worker.run_cycle()
        clock.value += timedelta(seconds=1)
        quotes.spot_price = 979.9 if direction is Direction.LONG else 1040.1
        stream.send(quotes.spot_price, clock())
    else:
        clock.value += timedelta(seconds=1)
        quotes.spot_price = 1010 + sign * 90
        stream.send(quotes.spot_price, clock())
        if exit_kind == "trail_gap":
            quotes.spot_price = 1010
        worker.run_cycle()
        assert repo.get_trade(trade.trade_id).state is TradeState.OPEN
        assert repo.trailing_peak(trade.trade_id).spot_price == 1010 + sign * 90
        clock.value += timedelta(seconds=1)
        target_progress = 59 if exit_kind == "trail_gap" else (
            60 if exit_kind == "trail" else 100
        )
        quotes.spot_price = 1010 + sign * target_progress
        stream.send(quotes.spot_price, clock())
        assert worker._wake.is_set()
    quotes.futures_price = Decimal("25060")
    worker.run_cycle()
    closed = repo.get_trade(trade.trade_id)
    expected = {
        "trail": ("TARGET", "TRAILING_30"),
        "trail_gap": ("TARGET", "TRAILING_30"),
        "target": ("TARGET", "TARGET_100"),
        "square_off": ("SQUARE_OFF", "SQUARE_OFF"),
        "stop": ("STOP_LOSS", "STOP_LOSS"),
        "stop_at_boundary": ("STOP_LOSS", "STOP_LOSS"),
    }
    assert closed.exit_reason.value == expected[exit_kind][0]
    lots = repo.lot_exits(trade.trade_id)
    assert [(lot.lot_number, lot.reason, lot.exit_price) for lot in lots] == [
        (1, "TARGET_50", 25050), (2, expected[exit_kind][1], 25060),
    ]
    assert {event.payload["lot_number"] for event in repo.pending_lot_alerts()
            if event.event_type == "PAPER_LOT_EXIT"} == {1, 2}
    second_alert = next(
        event for event in repo.pending_lot_alerts()
        if event.event_type == "PAPER_LOT_EXIT" and event.payload["lot_number"] == 2
    )
    assert second_alert.payload["exit_spot"] == quotes.spot_price
    assert second_alert.payload["exit_price"] == 25060
    assert Decimal(second_alert.payload["gross_pnl"]) == sign * Decimal("3900")
    exit_event = repo.trade_events(trade.trade_id)[-1]
    assert Decimal(exit_event.payload["gross_pnl"]) == sign * Decimal("7150")
    activity = next(
        item for item in activity_day(repo, start.date(), offset=0, limit=50)["trades"]
        if item["state"] == closed.state.value
    )
    assert activity["gross_pnl"] == sign * 7150
    assert [lot["reason"] for lot in activity["lot_exits"]] == [
        "TARGET_50", expected[exit_kind][1]
    ]
    assert activity["lots"][1]["exit_spot_price"] == quotes.spot_price
    assert activity["lots"][1]["exit_futures_price"] == 25060
    if exit_kind == "trail":
        assert activity["lots"][1]["trailing_floor"] == 1010 + sign * 60
        with repo.database.transaction() as connection:
            connection.execute(
                "DELETE FROM mission04_trailing_peaks WHERE trade_id = ?", (trade.trade_id,)
            )
            connection.execute(
                "UPDATE mission04_lot_exits SET reason = 'TRAILING_50' "
                "WHERE trade_id = ? AND lot_number = 2", (trade.trade_id,),
            )
        history = activity_day(repo, start.date(), offset=0, limit=50)["trades"][0]
        assert history["lots"][1]["trailing_floor"] == 1010 + sign * 50
    if exit_kind in ("stop", "stop_at_boundary"):
        reversal = repo.get_trade_by_date(start.date())
        assert reversal.direction is opposite
        assert reversal.quantity == 2 * reversal.contract.lot_size
        assert reversal.entry_price == closed.exit_price
        assert reversal.entry_at == closed.exit_at
    worker.stop()
