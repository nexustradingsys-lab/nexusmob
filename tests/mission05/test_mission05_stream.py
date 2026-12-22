from datetime import datetime, timedelta, timezone
from dataclasses import replace
import struct
from zoneinfo import ZoneInfo

import pytest

from app.mission04.dwma_strategy import HeikinAshiCandle
from app.mission04.instrument_registry import SpotInstrument
from app.mission04.market_data import SpotQuote
from app.mission04.models import Direction
from app.mission05.entry_engine import IntrabarSetup
from app.mission05.stream import IntrabarTickLatch, StreamDataError, parse_index_ticks


IST = ZoneInfo("Asia/Kolkata")
OPEN = datetime(2026, 12, 22, 9, 30, tzinfo=IST)
SPOT = SpotInstrument("NSE", "INDICES", "EQ", "NIFTY 50", 256265, "NIFTY 50")
SETUP = IntrabarSetup(
    HeikinAshiCandle(
        instrument_token=256265, tradingsymbol="NIFTY 50", exchange="NSE",
        segment="INDICES", instrument_type="EQ", underlying_identity="NIFTY 50",
        interval="15minute", candle_open_at=OPEN, candle_close_at=OPEN + timedelta(minutes=15),
        open=100, high=104, low=99, close=102, source_timestamp=None,
        received_at=OPEN + timedelta(minutes=15), data_source="test",
        payload_fingerprint="fixture",
    ),
    101,
    Direction.LONG,
)
BASELINE = OPEN + timedelta(minutes=10)


def quote(price: float, second: int, *, source: datetime | None = None) -> SpotQuote:
    at = OPEN + timedelta(minutes=15, seconds=second)
    return SpotQuote(SPOT, price, source or at, at, "test")


def latch():
    notifications = []
    return IntrabarTickLatch(
        max_age=timedelta(seconds=30),
        clock_skew=timedelta(0),
        wake=lambda: notifications.append(True),
    ), notifications


def test_full_index_packet_timestamp_is_utc_independent_of_host_timezone():
    at = OPEN + timedelta(minutes=16)
    packet = struct.pack(">IIIIIIII", 256265, 2539235, 0, 0, 0, 0, 0, int(at.timestamp()))
    frame = struct.pack(">HH", 1, len(packet)) + packet
    result = parse_index_ticks(frame, SPOT, at)
    assert len(result) == 1
    assert result[0].last_price == 25392.35
    assert result[0].source_timestamp == at.astimezone(timezone.utc)
    with pytest.raises(StreamDataError, match="Truncated"):
        parse_index_ticks(frame[:-1], SPOT, at)
    quote_mode = struct.pack(">II", 256265, 2539235)
    assert parse_index_ticks(struct.pack(">HH", 1, len(quote_mode)) + quote_mode, SPOT, at) == ()


def test_first_breach_is_latched_and_equality_is_not_a_breach():
    stream, wake = latch()
    stream.connected()
    stream.arm(SETUP, BASELINE, now=OPEN + timedelta(minutes=15))
    stream.offer(quote(104, 1))
    assert stream.take() is None
    stream.offer(quote(104.1, 2))
    stream.offer(quote(105, 3))
    assert stream.take() == quote(104.1, 2)
    assert stream.take() is None
    assert wake == [True]


def test_tick_during_history_fetch_is_latched_when_setup_is_ready():
    stream, _ = latch()
    stream.connected()
    stream.offer(quote(104.1, 2))
    confirmed = IntrabarSetup(
        replace(SETUP.candle, received_at=OPEN + timedelta(minutes=15, seconds=3)),
        SETUP.dwma, SETUP.direction,
    )
    stream.arm(confirmed, BASELINE, now=OPEN + timedelta(minutes=15, seconds=3))
    assert stream.take() == quote(104.1, 2)


def test_disconnect_discards_unprocessed_ticks_and_records_gap():
    stream, _ = latch()
    stream.connected()
    stream.offer(quote(104.1, 2))
    stream.disconnected()
    stream.connected()
    stream.arm(SETUP, BASELINE, now=OPEN + timedelta(minutes=15, seconds=3))
    assert stream.take() is None
    assert stream.state() == (True, 1)
    stream.offer(quote(104.2, 4))
    assert stream.take() == quote(104.2, 4)


def test_out_of_order_stale_and_pre_auth_ticks_do_not_trigger():
    stream, _ = latch()
    stream.connected()
    stream.arm(SETUP, OPEN + timedelta(minutes=15, seconds=2), now=OPEN + timedelta(minutes=15))
    stream.offer(quote(105, 1))
    stream.offer(quote(103, 5))
    stream.offer(quote(105, 6, source=OPEN + timedelta(minutes=15, seconds=4)))
    assert stream.take() is None
    assert stream.state() == (True, 1)
