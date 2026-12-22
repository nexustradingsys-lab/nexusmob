from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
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
from app.mission04.models import require_aware
from app.mission05.entry_engine import EntryDataError, IntrabarSetup, evaluate_spot_tick


_TOKEN = 256265
_MAX_BUFFERED_TICKS = 4096


class StreamDataError(ValueError):
    pass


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
    ) -> None:
        if max_age <= timedelta(0) or clock_skew < timedelta(0):
            raise ValueError("Invalid tick freshness policy.")
        self._max_age = max_age
        self._clock_skew = clock_skew
        self._wake = wake
        self._lock = Lock()
        self._buffer: deque[SpotQuote] = deque(maxlen=_MAX_BUFFERED_TICKS)
        self._setup: IntrabarSetup | None = None
        self._baseline: datetime | None = None
        self._latched: SpotQuote | None = None
        self._last_source: datetime | None = None
        self._last_received: datetime | None = None
        self._connected = False
        self._gap_count = 0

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
            if self._latched is not None or not self._matches(quote):
                return
            self._latched = quote
        self._wake()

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
