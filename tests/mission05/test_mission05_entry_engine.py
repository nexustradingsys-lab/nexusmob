from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.mission04.candle_engine import NormalizedSpotCandle, TradingSessionWindow
from app.mission04.dwma_strategy import HeikinAshiCandle, PreparedStrategyInput
from app.mission04.instrument_registry import SpotInstrument
from app.mission04.market_data import MarketDataStaleError, SpotQuote
from app.mission04.models import Direction
from app.mission05.entry_engine import EntryDataError, current_setup, evaluate_spot_tick


IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 22)
WINDOW = TradingSessionWindow(
    trading_date=DAY,
    open_at=datetime.combine(DAY, time(9, 15), IST),
    close_at=datetime.combine(DAY, time(15, 0), IST),
    calendar_version="test-calendar",
    source_reference="test",
)
SPOT = SpotInstrument("NSE", "INDICES", "EQ", "NIFTY 50", 256265, "NIFTY 50")
BASELINE = datetime.combine(DAY, time(9, 40), IST)


def _prepared(*, opened=None, open_=100.0, high=104.0, low=99.0, close=102.0, dwma=101.0):
    opened = opened or datetime.combine(DAY, time(9, 30), IST)
    closed = opened + timedelta(minutes=15)
    common = dict(
        instrument_token=256265,
        tradingsymbol="NIFTY 50",
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        underlying_identity="NIFTY 50",
        interval="15minute",
        candle_open_at=opened,
        candle_close_at=closed,
        open=open_,
        high=high,
        low=low,
        close=close,
        source_timestamp=None,
        received_at=closed,
        data_source="test",
        payload_fingerprint="test-candle",
    )
    return PreparedStrategyInput(
        regular_candles=(NormalizedSpotCandle(volume=1, **common),),
        heikin_ashi_candles=(HeikinAshiCandle(**common),),
        dwma_values=(dwma,),
        reference_at=closed,
    )


def _quote(price, at, *, source_at=None):
    return SpotQuote(
        instrument=SPOT,
        last_price=price,
        source_timestamp=source_at or at,
        received_at=at,
        source="test",
    )


def _evaluate(setup, quote, at, *, baseline=BASELINE):
    return evaluate_spot_tick(
        setup,
        quote,
        auth_baseline_at=baseline,
        evaluated_at=at,
        max_age=timedelta(seconds=30),
        clock_skew=timedelta(0),
    )


@pytest.mark.parametrize(
    ("prepared", "direction", "level", "beyond"),
    [
        (_prepared(), Direction.LONG, 104.0, 104.05),
        (_prepared(open_=102.0, high=104.0, low=98.0, close=100.0),
         Direction.SHORT, 98.0, 97.95),
    ],
)
def test_fresh_first_tick_strictly_beyond_setup_level_triggers(prepared, direction, level, beyond):
    now = datetime.combine(DAY, time(9, 46), IST)
    setup = current_setup(prepared, session_window=WINDOW, evaluated_at=now)
    assert setup.direction is direction
    assert not _evaluate(setup, _quote(level, now), now)
    assert _evaluate(setup, _quote(beyond, now), now)


@pytest.mark.parametrize(
    "prepared",
    [
        _prepared(open_=101.0),
        _prepared(close=101.0),
        _prepared(open_=102.0, close=101.0),
    ],
)
def test_setup_crossover_must_be_strict(prepared):
    now = datetime.combine(DAY, time(9, 46), IST)
    assert current_setup(prepared, session_window=WINDOW, evaluated_at=now) is None


def test_pre_auth_tick_and_stale_tick_do_not_create_a_signal():
    now = datetime.combine(DAY, time(9, 46), IST)
    setup = current_setup(_prepared(), session_window=WINDOW, evaluated_at=now)
    baseline = now - timedelta(seconds=10)
    with pytest.raises(EntryDataError, match="post-authentication"):
        _evaluate(setup, _quote(105.0, now, source_at=baseline), now, baseline=baseline)
    with pytest.raises(MarketDataStaleError):
        _evaluate(setup, _quote(105.0, now, source_at=now - timedelta(minutes=1)), now)


def test_confirmation_boundary_and_entry_cutoff_are_exclusive():
    setup = current_setup(
        _prepared(), session_window=WINDOW,
        evaluated_at=datetime.combine(DAY, time(9, 59), IST),
    )
    at_close = datetime.combine(DAY, time(10, 0), IST)
    with pytest.raises(EntryDataError, match="no longer eligible"):
        _evaluate(setup, _quote(105.0, at_close), at_close)
    with pytest.raises(EntryDataError, match="entry window"):
        current_setup(
            _prepared(opened=datetime.combine(DAY, time(14, 15), IST)),
            session_window=WINDOW,
            evaluated_at=datetime.combine(DAY, time(14, 30), IST),
        )


def test_future_source_tick_cannot_trigger_even_with_clock_skew_allowance():
    now = datetime.combine(DAY, time(9, 46), IST)
    setup = current_setup(_prepared(), session_window=WINDOW, evaluated_at=now)
    with pytest.raises(EntryDataError, match="post-authentication"):
        evaluate_spot_tick(
            setup,
            _quote(105.0, now, source_at=now + timedelta(seconds=1)),
            auth_baseline_at=BASELINE,
            evaluated_at=now,
            max_age=timedelta(seconds=30),
            clock_skew=timedelta(seconds=2),
        )


def test_recorded_december_22_setup_and_minute_high_cross():
    opened = datetime.combine(DAY, time(13, 45), IST)
    prepared = _prepared(
        opened=opened,
        open_=25310.638334341562,
        high=25391.30,
        low=25310.638334341562,
        close=25357.1125,
        # DWMA from the later recorded evaluation; not a verified 14:00 value.
        dwma=25340.144603305784,
    )
    now = datetime.combine(DAY, time(14, 11), IST)
    setup = current_setup(prepared, session_window=WINDOW, evaluated_at=now)
    assert setup.direction is Direction.LONG
    assert _evaluate(setup, _quote(25392.35, now), now)
