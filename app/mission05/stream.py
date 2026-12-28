from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import json
import struct
from threading import Event, Lock, Thread
from typing import Callable
from urllib.parse import urlencode

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from app.mission04.instrument_registry import SpotInstrument
from app.mission04.market_data import (
    MarketDataError,
    SpotQuote,
    require_fresh_quote,
    validate_spot_instrument,
)
from app.mission04.models import Direction, require_aware
from app.mission05.entry_engine import EntryDataError, IntrabarSetup, evaluate_spot_tick


_TOKEN = 256265
_MAX_BUFFERED_TICKS = 4096


class StreamDataError(ValueError):
    pass


@dataclass(frozen=True)
class TargetTrigger:
    quote: SpotQuote
    peak: tuple[Decimal, datetime] | None = None


def parse_index_ticks(frame: bytes, instrument: SpotInstrument, received_at: datetime) -> tuple[SpotQuote, ...]:
    validate_spot_instrument(instrument)
    require_aware(received_at, "received_at")
    if len(frame) < 2:
        return ()
    count = struct.unpack_from(">H", frame)[0]
    offset = 2
    result: list[SpotQuote] = []
    for _ in range(count):
        if offset + 2 > len(frame):
            raise StreamDataError("Truncated market-data packet header.")
        length = struct.unpack_from(">H", frame, offset)[0]
        offset += 2
        if offset + length > len(frame):
            raise StreamDataError("Truncated market-data packet.")
        packet = frame[offset:offset + length]
        offset += length
        if length < 4:
            raise StreamDataError("Market-data packet has no instrument token.")
        if struct.unpack_from(">I", packet)[0] != _TOKEN:
            continue
        if length in (8, 28):
            continue
        if length != 32:
            raise StreamDataError("NIFTY index tick is not in full timestamped mode.")
        price = struct.unpack_from(">I", packet, 4)[0] / 100
        epoch = struct.unpack_from(">I", packet, 28)[0]
        try:
            source_at = datetime.fromtimestamp(epoch, timezone.utc)
            result.append(SpotQuote(instrument, price, source_at, received_at, "kite-websocket"))
        except (ValueError, OverflowError, OSError, MarketDataError) as exc:
            raise StreamDataError("Invalid NIFTY index tick.") from exc
    if offset != len(frame):
        raise StreamDataError("Unexpected trailing market-data bytes.")
    return tuple(result)


class IntrabarTickLatch:
    def __init__(
        self,
        *,
        max_age: timedelta,
        clock_skew: timedelta,
        wake: Callable[[], None],
        cutoff: time = time(14, 30),
    ) -> None:
        if max_age <= timedelta(0) or clock_skew < timedelta(0):
            raise ValueError("Invalid tick freshness policy.")
        self._max_age = max_age
        self._clock_skew = clock_skew
        self._wake = wake
        self._cutoff = cutoff
        self._lock = Lock()
        self._buffer: deque[SpotQuote] = deque(maxlen=_MAX_BUFFERED_TICKS)
        self._setup: IntrabarSetup | None = None
        self._baseline: datetime | None = None
        self._latched: SpotQuote | None = None
        self._last_source: datetime | None = None
        self._last_received: datetime | None = None
        self._connected = False
        self._gap_count = 0
        self._target_buffer: deque[SpotQuote] = deque(maxlen=_MAX_BUFFERED_TICKS)
        self._target_watch: tuple[Direction, Decimal, datetime, bool] | None = None
        self._target_latched: TargetTrigger | None = None
        self._target_deferred: TargetTrigger | None = None
        self._target_peak: tuple[Decimal, datetime] | None = None
        self._first_target_seen = False
        self._target_finished = False

    def connected(self) -> None:
        with self._lock:
            self._connected = True
            self._last_source = None
            self._last_received = None

    def disconnected(self) -> None:
        with self._lock:
            if self._connected:
                self._gap_count += 1
            self._connected = False
            self._buffer.clear()
            self._target_buffer.clear()
            self._target_latched = None
            self._target_deferred = None
            self._last_source = None
            self._last_received = None
        self._wake()

    def arm(self, setup: IntrabarSetup | None, baseline: datetime, *, now: datetime) -> None:
        require_aware(baseline, "baseline")
        require_aware(now, "now")
        with self._lock:
            self._setup = (
                setup if setup is not None
                and setup.confirmation_open_at <= now < setup.confirmation_close_at
                else None
            )
            self._baseline = baseline
            self._latched = None
            if self._setup is not None and self._connected:
                for quote in self._buffer:
                    if (
                        quote.received_at <= now
                        and now - quote.received_at <= self._max_age
                        and self._matches(quote)
                    ):
                        self._latched = quote
                        break
            self._buffer.clear()
            notify = self._latched is not None
        if notify:
            self._wake()

    def offer(self, quote: SpotQuote) -> None:
        with self._lock:
            if not self._connected or quote.source_timestamp is None:
                return
            try:
                require_fresh_quote(
                    quote, reference_at=quote.received_at,
                    max_age=self._max_age, clock_skew=self._clock_skew,
                )
            except MarketDataError:
                self._gap_count += 1
                return
            if quote.source_timestamp > quote.received_at:
                self._gap_count += 1
                return
            if self._last_source is not None and quote.source_timestamp < self._last_source:
                self._gap_count += 1
                self._buffer.clear()
                return
            self._last_source = quote.source_timestamp
            self._last_received = quote.received_at
            while self._buffer and quote.received_at - self._buffer[0].received_at > self._max_age:
                self._buffer.popleft()
            if len(self._buffer) == _MAX_BUFFERED_TICKS:
                self._gap_count += 1
            self._buffer.append(quote)
            while self._target_buffer and quote.received_at - self._target_buffer[0].received_at > self._max_age:
                self._target_buffer.popleft()
            if len(self._target_buffer) == _MAX_BUFFERED_TICKS and self._target_watch is not None:
                self._gap_count += 1
            self._target_buffer.append(quote)
            notify = False
            if self._latched is None and self._matches(quote):
                self._latched = quote
                notify = True
            if self._offer_target(quote):
                notify = True
        if notify:
            self._wake()

    def watch_targets(
        self, direction: Direction | None, spot_entry: float | None = None,
        *, after: datetime | None = None, first_lot_exited: bool = False,
        initial_peak: tuple[float, datetime] | None = None,
    ) -> None:
        if direction is not None:
            if spot_entry is None or after is None:
                raise ValueError("A target watch requires a spot entry and start time.")
            require_aware(after, "after")
            watch = (direction, Decimal(str(spot_entry)), after, first_lot_exited)
        else:
            watch = None
        with self._lock:
            if watch == self._target_watch:
                return
            same_trade = (
                watch is not None and self._target_watch is not None
                and watch[:3] == self._target_watch[:3]
            )
            self._target_watch = watch
            if same_trade:
                if first_lot_exited and self._target_deferred is not None:
                    self._target_latched = self._target_deferred
                    self._target_deferred = None
            else:
                self._target_latched = None
                self._target_deferred = None
                self._target_peak = None
                self._first_target_seen = False
                self._target_finished = False
                if first_lot_exited:
                    if initial_peak is None:
                        raise ValueError("An active trailing stop requires a verified peak.")
                    require_aware(initial_peak[1], "initial_peak time")
                    self._target_peak = (Decimal(str(initial_peak[0])), initial_peak[1])
                    self._first_target_seen = True
                if self._connected:
                    for quote in self._target_buffer:
                        if initial_peak is None or quote.received_at > initial_peak[1]:
                            self._offer_target(quote)
            notify = self._target_latched is not None
        if notify:
            self._wake()

    def take_target(self) -> TargetTrigger | None:
        with self._lock:
            result = self._target_latched
            self._target_latched = None
            return result

    def target_peak(self) -> tuple[Decimal, datetime] | None:
        with self._lock:
            return self._target_peak

    def _offer_target(self, quote: SpotQuote) -> bool:
        if self._target_watch is None:
            return False
        direction, entry, after, first_lot_exited = self._target_watch
        if quote.received_at <= after:
            return False
        progress = Decimal(str(quote.last_price)) - entry
        if direction is Direction.SHORT:
            progress = -progress
        if not self._first_target_seen:
            if progress < 50:
                return False
            self._first_target_seen = True
            self._target_peak = (Decimal(str(quote.last_price)), quote.received_at)
            self._target_latched = TargetTrigger(quote)
            if progress >= 100:
                self._target_deferred = TargetTrigger(quote, self._target_peak)
                self._target_finished = True
            return True
        if self._target_finished:
            return False
        if self._target_peak is None:
            raise StreamDataError("Trailing peak is unavailable.")
        price = Decimal(str(quote.last_price))
        peak_price = self._target_peak[0]
        if (direction is Direction.LONG and price > peak_price) or (
            direction is Direction.SHORT and price < peak_price
        ):
            self._target_peak = (price, quote.received_at)
            peak_price = price
        peak_progress = peak_price - entry
        if direction is Direction.SHORT:
            peak_progress = -peak_progress
        if progress >= 100 or progress <= peak_progress - 30:
            trigger = TargetTrigger(quote, self._target_peak)
            self._target_finished = True
            if first_lot_exited:
                self._target_latched = trigger
                return True
            self._target_deferred = trigger
        return False

    def take(self) -> SpotQuote | None:
        with self._lock:
            result = self._latched
            self._latched = None
            if result is not None:
                self._setup = None
                self._buffer.clear()
            return result

    def state(self) -> tuple[bool, int]:
        with self._lock:
            return self._connected, self._gap_count

    def last_received_at(self) -> datetime | None:
        with self._lock:
            return self._last_received

    def latest_quote(self) -> SpotQuote | None:
        with self._lock:
            return self._target_buffer[-1] if self._connected and self._target_buffer else None

    def _matches(self, quote: SpotQuote) -> bool:
        if self._setup is None or self._baseline is None:
            return False
        try:
            return evaluate_spot_tick(
                self._setup,
                quote,
                auth_baseline_at=self._baseline,
                evaluated_at=quote.received_at,
                max_age=self._max_age,
                clock_skew=self._clock_skew,
                cutoff=self._cutoff,
            )
        except (EntryDataError, MarketDataError):
            return False


class KiteSpotStream:
    def __init__(
        self,
        instrument: SpotInstrument,
        latch: IntrabarTickLatch,
        *,
        clock: Callable[[], datetime],
        report: Callable[[str], None],
    ) -> None:
        self._instrument = validate_spot_instrument(instrument)
        self._latch = latch
        self._clock = clock
        self._report = report
        self._stop = Event()
        self._thread: Thread | None = None

    def start(self, api_key: str, access_token: str) -> None:
        if not api_key or not access_token:
            raise ValueError("A verified Kite session is required for streaming.")
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("The spot stream is already running.")
        self._stop.clear()
        self._thread = Thread(
            target=self._run, args=(api_key, access_token), name="mission05-spot-stream",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=20)
            if self._thread.is_alive():
                raise RuntimeError("Spot stream did not stop within its deadline.")
            self._thread = None

    def _run(self, api_key: str, access_token: str) -> None:
        url = "wss://ws.kite.trade/?" + urlencode(
            {"api_key": api_key, "access_token": access_token}
        )
        while not self._stop.is_set():
            try:
                with connect(url, open_timeout=10, close_timeout=3, max_size=1024 * 1024) as ws:
                    ws.send(json.dumps({"a": "subscribe", "v": [_TOKEN]}))
                    ws.send(json.dumps({"a": "mode", "v": ["full", [_TOKEN]]}))
                    self._latch.connected()
                    self._report("CONNECTED")
                    while not self._stop.is_set():
                        try:
                            frame = ws.recv(timeout=1)
                        except TimeoutError:
                            continue
                        if isinstance(frame, bytes):
                            for quote in parse_index_ticks(frame, self._instrument, self._clock()):
                                self._latch.offer(quote)
            except (OSError, TimeoutError, WebSocketException, StreamDataError) as exc:
                self._report(f"STREAM_ERROR:{type(exc).__name__}")
            finally:
                self._latch.disconnected()
                self._report("DISCONNECTED")
            self._stop.wait(3)
