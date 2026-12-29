from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Event
from zoneinfo import ZoneInfo

from kiteconnect import KiteTicker

from app.mission06.core import Mission06PaperEngine, Mission06Store, scan_setups, load_universe
from kite_scanner.kite_client import build_instrument_maps


IST = ZoneInfo("Asia/Kolkata")


class Mission06Worker:
    def __init__(
        self,
        engine: Mission06PaperEngine,
        *,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        self.engine = engine
        self.clock = clock
        self._ticker = None
        self._stop = Event()
        self._token_map = {}
        self.owner_id = "mission06-worker"
        self.lease_name = "mission06"

    def scan(self, kite, now: datetime | None = None) -> tuple[int, int]:
        now = now or self.clock()
        setups, failures = scan_setups(kite, now)
        self.engine.arm_setups(setups)
        for symbol, detail in failures.items():
            self.engine.store.add_event(
                __import__("app.mission06.core", fromlist=["PaperEvent"]).PaperEvent(
                    now, "SCAN_FAILURE", symbol, None,
                    {"category": detail, "paper_only": True},
                )
            )
        self.engine.store.add_event(
            __import__("app.mission06.core", fromlist=["PaperEvent"]).PaperEvent(
                now, "SCAN_COMPLETE", "SYSTEM", None,
                {"setup_count": len(setups), "failure_count": len(failures), "paper_only": True},
            )
        )
        return len(setups), len(failures)

    def scan_opposite(self, kite, now: datetime | None = None) -> tuple[int, int]:
        now = now or self.clock()
        setups, failures = scan_setups(kite, now)
        self.engine.arm_opposite_setups(setups)
        return len(setups), len(failures)

    def start_ticker(self, kite, api_key: str, access_token: str) -> None:
        if self._ticker is not None:
            return
        master = kite.instruments("NSE")
        token_map, _ = build_instrument_maps(kite, instruments=master)
        universe = set(load_universe())
        self._token_map = {
            token: symbol for symbol, token in token_map.items()
            if symbol in universe
        }
        ticker = KiteTicker(api_key, access_token)

        def on_ticks(_ticker, ticks):
            for tick in ticks:
                token = tick.get("instrument_token")
                symbol = self._token_map.get(token)
                price = tick.get("last_price")
                if symbol is None or price is None:
                    continue
                timestamp = tick.get("timestamp") or self.clock()
                if isinstance(timestamp, datetime):
                    timestamp = timestamp.astimezone(timezone.utc)
                position = self.engine.process_tick(
                    kite, symbol, Decimal(str(price)), timestamp,
                    received_at=self.clock(),
                )
                if position is not None:
                    self.engine.store.set_lifecycle(
                        "POSITION_OPEN", self.clock(), "Paper position entered.",
                    )
                self.engine.monitor(symbol, Decimal(str(price)), self.clock())

        ticker.on_ticks = on_ticks
        ticker.connect(threaded=True)
        ticker.subscribe(list(self._token_map))
        ticker.set_mode(ticker.MODE_FULL, list(self._token_map))
        self._ticker = ticker

    def stop(self) -> None:
        self._stop.set()
        if self._ticker is not None:
            self._ticker.close()
            self._ticker = None

    def run_forever(self, kite, stop: Event) -> None:
        now = self.clock()
        if not self.engine.store.acquire_lease(self.lease_name, self.owner_id, now):
            raise RuntimeError("Mission 06 worker lease is already held.")
        scanned = False
        refreshed_bucket = None
        while not stop.is_set():
            now = self.clock()
            self.engine.store.heartbeat(self.lease_name, self.owner_id, now)
            local = now.astimezone(IST)
            if local.time() < time(9, 30):
                self.engine.store.set_lifecycle("WAITING", now, "Waiting for 09:30 setup scan.")
                stop.wait(1)
                continue
            if local.time() >= time(15):
                self.square_off(kite, now)
                self.engine.store.set_lifecycle("DAY_COMPLETE", now, "15:00 square-off complete.")
                trading_date = local.date()
                while True:
                    now = self.clock()
                    local = now.astimezone(IST)
                    self.engine.store.heartbeat(self.lease_name, self.owner_id, now)
                    if local.date() > trading_date:
                        scanned = False
                        refreshed_bucket = None
                        break
                    stop.wait(1)
                continue
            bucket = local.replace(minute=(local.minute // 15) * 15, second=0, microsecond=0)
            if not scanned:
                self.engine.store.set_lifecycle("SCANNING", now, "Running 09:30 setup scan.")
                self.scan(kite, now)
                try:
                    self.engine.restore(local.date())
                except Exception as exc:
                    self.engine.store.mark_recovery(
                        local.date(), "RESTORE_UNVERIFIED", type(exc).__name__, now,
                    )
                    self.engine._event("RECOVERY_REQUIRED", "SYSTEM", None, {
                        "reason": "RESTORE_UNVERIFIED", "category": type(exc).__name__,
                    })
                    self.engine.store.release(self.lease_name, self.owner_id, self.clock())
                    return
                self.start_ticker(kite, kite.api_key, kite.access_token)
                open_positions = [
                    p for p in self.engine.positions.values() if p.closed_at is None
                ]
                self.engine.store.set_lifecycle(
                    "POSITION_OPEN" if open_positions else "MONITORING",
                    now,
                    "Open position monitoring." if open_positions else "Monitoring live breakouts.",
                )
                scanned = True
                refreshed_bucket = bucket
            elif bucket != refreshed_bucket and local.second < 2:
                self.scan_opposite(kite, now)
                self.refresh_ha_stops(kite, now)
                refreshed_bucket = bucket
            stop.wait(1)
        self.engine.store.release(self.lease_name, self.owner_id, self.clock())

    def refresh_ha_stops(self, kite, now: datetime) -> None:
        open_positions = [
            p for p in self.engine.positions.values() if p.closed_at is None
        ]
        for position in open_positions:
            try:
                rows = kite.historical_data(
                    position.setup.instrument_token,
                    now.astimezone(IST) - timedelta(days=2),
                    now, "15minute",
                )
                if not rows:
                    continue
                row = rows[-1]
                candle_at = row["date"]
                if candle_at.tzinfo is None:
                    candle_at = candle_at.replace(tzinfo=IST)
                direction = "LONG" if row["close"] > row["open"] else "SHORT"
                self.engine.monitor_candle(
                    position.symbol, direction, Decimal(str(row["close"])),
                    candle_at.astimezone(timezone.utc),
                )
            except Exception as exc:
                self.engine._event("HA_STOP_DATA_UNVERIFIED", position.symbol, position.direction, {
                    "category": type(exc).__name__, "detail": str(exc),
                })

    def square_off(self, kite, now: datetime | None = None) -> None:
        now = now or self.clock()
        for symbol in tuple({p.symbol for p in self.engine.positions.values()}):
            try:
                quote = kite.quote(f"NSE:{symbol}")
                price = Decimal(str(quote[f"NSE:{symbol}"]["last_price"]))
                self.engine.square_off(symbol, price, now)
            except Exception as exc:
                self.engine._event("SQUARE_OFF_FAILED", symbol, None, {
                    "category": type(exc).__name__, "detail": str(exc),
                })
