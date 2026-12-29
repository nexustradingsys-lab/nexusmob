from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal, ROUND_DOWN
import json
import logging
import sqlite3
from pathlib import Path
from threading import Lock
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

import pandas as pd
from kiteconnect import KiteTicker

from kite_scanner.config import STOCK_FILE
from kite_scanner.indicators import dwma, to_heikin_ashi
from kite_scanner.intraday_scanner import (
    fetch_current_day_candles,
    normalize_historical_candles,
)
from kite_scanner.kite_client import build_instrument_maps


IST = ZoneInfo("Asia/Kolkata")
LOGGER = logging.getLogger(__name__)
ALLOCATION = Decimal("20000")
CHARGE = Decimal("100")
SLIPPAGE = Decimal("0.0005")


@dataclass(frozen=True)
class Setup:
    symbol: str
    direction: str
    setup_at: datetime
    setup_open: float
    setup_high: float
    setup_low: float
    setup_close: float
    ha_open: float
    ha_high: float
    ha_low: float
    ha_close: float
    dwma: float
    trigger: float
    instrument_token: int


@dataclass
class Position:
    symbol: str
    direction: str
    setup: Setup
    entry_spot: Decimal
    execution_price: Decimal
    slippage_pct: Decimal
    quantity: int
    remaining: int
    multiplier: Decimal
    allocation: Decimal = ALLOCATION
    target1: Decimal = Decimal("0")
    target2: Decimal = Decimal("0")
    target1_hit: bool = False
    target2_hit: bool = False
    ha_stop_used: bool = False
    reversal_used: bool = False
    reversed: bool = False
    entry_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: datetime | None = None
    exit_reason: str | None = None
    gross_pnl: Decimal = Decimal("0")
    net_pnl: Decimal = Decimal("0")
    lifecycle_id: str = ""


@dataclass(frozen=True)
class PaperEvent:
    occurred_at: datetime
    event_type: str
    symbol: str
    direction: str | None
    payload: dict


class Mission06Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _init(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS mission06_positions (
                    lifecycle_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    setup_json TEXT NOT NULL,
                    entry_spot TEXT NOT NULL,
                    execution_price TEXT NOT NULL,
                    slippage_pct TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    remaining INTEGER NOT NULL,
                    multiplier TEXT NOT NULL,
                    target1 TEXT NOT NULL,
                    target2 TEXT NOT NULL,
                    target1_hit INTEGER NOT NULL,
                    target2_hit INTEGER NOT NULL,
                    ha_stop_used INTEGER NOT NULL,
                    reversal_used INTEGER NOT NULL,
                    reversed INTEGER NOT NULL,
                    entry_at TEXT NOT NULL,
                    closed_at TEXT,
                    exit_reason TEXT,
                    gross_pnl TEXT NOT NULL,
                    net_pnl TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission06_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission06_selection (
                    trading_date TEXT NOT NULL,
                    selection_rank INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    trigger_at TEXT NOT NULL,
                    PRIMARY KEY(trading_date, selection_rank)
                );
                CREATE TABLE IF NOT EXISTS mission06_failures (
                    trading_date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    category TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    PRIMARY KEY(trading_date, symbol)
                );
                CREATE TABLE IF NOT EXISTS mission06_worker_leases (
                    lease_name TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    released_at TEXT
                );
                CREATE TABLE IF NOT EXISTS mission06_reversals (
                    trading_date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    used_at TEXT NOT NULL,
                    PRIMARY KEY(trading_date, symbol)
                );
                CREATE TABLE IF NOT EXISTS mission06_execution_ids (
                    execution_id TEXT PRIMARY KEY,
                    occurred_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission06_recovery (
                    recovery_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trading_date TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS mission06_worker_state (
                    state_key TEXT PRIMARY KEY,
                    lifecycle_state TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reason TEXT
                );
                """
            )

    def save_position(self, position: Position) -> None:
        setup = json.dumps({
            "symbol": position.setup.symbol, "direction": position.setup.direction,
            "setup_at": position.setup.setup_at.isoformat(),
            "setup_open": position.setup.setup_open, "setup_high": position.setup.setup_high,
            "setup_low": position.setup.setup_low, "setup_close": position.setup.setup_close,
            "ha_open": position.setup.ha_open, "ha_high": position.setup.ha_high,
            "ha_low": position.setup.ha_low, "ha_close": position.setup.ha_close,
            "dwma": position.setup.dwma, "trigger": position.setup.trigger,
            "instrument_token": position.setup.instrument_token,
        })
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO mission06_positions VALUES (
                    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                )
                """,
                (
                    position.lifecycle_id, position.symbol, position.direction, setup,
                    str(position.entry_spot), str(position.execution_price),
                    str(position.slippage_pct), position.quantity, position.remaining,
                    str(position.multiplier), str(position.target1), str(position.target2),
                    int(position.target1_hit), int(position.target2_hit),
                    int(position.ha_stop_used), int(position.reversal_used),
                    int(position.reversed), position.entry_at.isoformat(),
                    position.closed_at.isoformat() if position.closed_at else None,
                    position.exit_reason, str(position.gross_pnl), str(position.net_pnl),
                ),
            )

    def add_event(self, event: PaperEvent) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO mission06_events(occurred_at,event_type,symbol,direction,payload_json) "
                "VALUES(?,?,?,?,?)",
                (
                    event.occurred_at.isoformat(), event.event_type, event.symbol,
                    event.direction, json.dumps(event.payload, default=str),
                ),
            )

    def recent_events(self, limit: int = 50) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM mission06_events ORDER BY event_id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def positions(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM mission06_positions ORDER BY entry_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def load_positions(self) -> tuple[Position, ...]:
        rows = self.positions()
        result = []
        for row in rows:
            setup_data = json.loads(row["setup_json"])
            setup = Setup(
                symbol=setup_data["symbol"], direction=setup_data["direction"],
                setup_at=datetime.fromisoformat(setup_data["setup_at"]),
                setup_open=setup_data["setup_open"], setup_high=setup_data["setup_high"],
                setup_low=setup_data["setup_low"], setup_close=setup_data["setup_close"],
                ha_open=setup_data["ha_open"], ha_high=setup_data["ha_high"],
                ha_low=setup_data["ha_low"], ha_close=setup_data["ha_close"],
                dwma=setup_data["dwma"], trigger=setup_data["trigger"],
                instrument_token=setup_data["instrument_token"],
            )
            result.append(Position(
                symbol=row["symbol"], direction=row["direction"], setup=setup,
                entry_spot=Decimal(row["entry_spot"]),
                execution_price=Decimal(row["execution_price"]),
                slippage_pct=Decimal(row["slippage_pct"]), quantity=row["quantity"],
                remaining=row["remaining"], multiplier=Decimal(row["multiplier"]),
                target1=Decimal(row["target1"]), target2=Decimal(row["target2"]),
                target1_hit=bool(row["target1_hit"]), target2_hit=bool(row["target2_hit"]),
                ha_stop_used=bool(row["ha_stop_used"]),
                reversal_used=bool(row["reversal_used"]), reversed=bool(row["reversed"]),
                entry_at=datetime.fromisoformat(row["entry_at"]),
                closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
                exit_reason=row["exit_reason"], gross_pnl=Decimal(row["gross_pnl"]),
                net_pnl=Decimal(row["net_pnl"]), lifecycle_id=row["lifecycle_id"],
            ))
        return tuple(result)

    def selection(self, trading_date: date) -> list[tuple[str, str, datetime]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT symbol,direction,trigger_at FROM mission06_selection "
                "WHERE trading_date=? ORDER BY selection_rank",
                (trading_date.isoformat(),),
            ).fetchall()
        return [(r["symbol"], r["direction"], datetime.fromisoformat(r["trigger_at"])) for r in rows]

    def save_selection(self, trading_date: date, rank: int, symbol: str, direction: str, trigger_at: datetime) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO mission06_selection "
                "(trading_date,selection_rank,symbol,direction,trigger_at) VALUES(?,?,?,?,?)",
                (trading_date.isoformat(), rank, symbol, direction, trigger_at.isoformat()),
            )

    def reversal_used(self, trading_date: date, symbol: str) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM mission06_reversals WHERE trading_date=? AND symbol=?",
                (trading_date.isoformat(), symbol),
            ).fetchone() is not None

    def mark_reversal(self, trading_date: date, symbol: str, at: datetime) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO mission06_reversals(trading_date,symbol,used_at) VALUES(?,?,?)",
                (trading_date.isoformat(), symbol, at.isoformat()),
            )

    def lease_active(self, lease_name: str, now: datetime) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT expires_at,released_at FROM mission06_worker_leases WHERE lease_name=?",
                (lease_name,),
            ).fetchone()
        return bool(row and row["released_at"] is None and datetime.fromisoformat(row["expires_at"]) > now)

    def lease_info(self, lease_name: str) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT owner_id,heartbeat_at,expires_at,released_at "
                "FROM mission06_worker_leases WHERE lease_name=?",
                (lease_name,),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_lifecycle(self, state: str, at: datetime, reason: str | None = None) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO mission06_worker_state "
                "(state_key,lifecycle_state,updated_at,reason) VALUES('worker',?,?,?)",
                (state, at.isoformat(), reason),
            )

    def lifecycle(self) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT lifecycle_state,updated_at,reason FROM mission06_worker_state "
                "WHERE state_key='worker'"
            ).fetchone()
        return dict(row) if row is not None else None

    def acquire_lease(self, lease_name: str, owner_id: str, now: datetime, duration_seconds: int = 300) -> bool:
        expires = now.timestamp() + duration_seconds
        with self._connection() as connection:
            row = connection.execute(
                "SELECT expires_at,released_at FROM mission06_worker_leases WHERE lease_name=?",
                (lease_name,),
            ).fetchone()
            if row and row["released_at"] is None and datetime.fromisoformat(row["expires_at"]) > now:
                return False
            connection.execute(
                "INSERT OR REPLACE INTO mission06_worker_leases "
                "(lease_name,owner_id,heartbeat_at,expires_at,released_at) VALUES(?,?,?,?,NULL)",
                (lease_name, owner_id, now.isoformat(), datetime.fromtimestamp(expires, timezone.utc).isoformat()),
            )
        return True

    def heartbeat(self, lease_name: str, owner_id: str, now: datetime, duration_seconds: int = 300) -> bool:
        expires = datetime.fromtimestamp(now.timestamp() + duration_seconds, timezone.utc)
        with self._connection() as connection:
            updated = connection.execute(
                "UPDATE mission06_worker_leases SET heartbeat_at=?,expires_at=? "
                "WHERE lease_name=? AND owner_id=? AND released_at IS NULL",
                (now.isoformat(), expires.isoformat(), lease_name, owner_id),
            )
        return updated.rowcount == 1

    def claim_execution(self, execution_id: str, at: datetime) -> bool:
        with self._connection() as connection:
            try:
                connection.execute(
                    "INSERT INTO mission06_execution_ids(execution_id,occurred_at) VALUES(?,?)",
                    (execution_id, at.isoformat()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def mark_recovery(self, trading_date: date, reason: str, detail: str, at: datetime) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO mission06_recovery(trading_date,reason,detail,occurred_at) "
                "VALUES(?,?,?,?)",
                (trading_date.isoformat(), reason, detail, at.isoformat()),
            )

    def recovery_required(self, trading_date: date) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM mission06_recovery WHERE trading_date=? AND resolved_at IS NULL LIMIT 1",
                (trading_date.isoformat(),),
            ).fetchone() is not None

    def release(self, lease_name: str, owner_id: str, now: datetime) -> bool:
        with self._connection() as connection:
            updated = connection.execute(
                "UPDATE mission06_worker_leases SET released_at=? "
                "WHERE lease_name=? AND owner_id=? AND released_at IS NULL",
                (now.isoformat(), lease_name, owner_id),
            )
        return updated.rowcount == 1


def load_universe() -> tuple[str, ...]:
    payload = json.loads(STOCK_FILE.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("Mission 02 stock universe must be a JSON array.")
    symbols = tuple(dict.fromkeys(str(value).strip().upper() for value in payload if str(value).strip()))
    if len(symbols) != 210:
        raise ValueError("Mission 06 requires the exact 210-stock Mission 02 universe.")
    return symbols


def _setup_from_signal(symbol: str, signal: dict, token: int) -> Setup | None:
    direction = str(signal.get("direction", "")).upper()
    if direction not in {"LONG", "SHORT"}:
        return None
    setup_high = float(signal["setup_ha_high"])
    setup_low = float(signal["setup_ha_low"])
    trigger = setup_high if direction == "LONG" else setup_low
    setup_at = pd.Timestamp(signal["setup_candle_time"]).to_pydatetime()
    return Setup(
        symbol=symbol, direction=direction, setup_at=setup_at,
        setup_open=float(signal["setup_ha_open"]), setup_high=setup_high,
        setup_low=setup_low, setup_close=float(signal["setup_ha_close"]),
        ha_open=float(signal["setup_ha_open"]), ha_high=setup_high,
        ha_low=setup_low, ha_close=float(signal["setup_ha_close"]),
        dwma=float(signal["setup_dwma"]), trigger=trigger,
        instrument_token=token,
    )


def scan_setups(kite, now: datetime, *, workers: int = 10) -> tuple[tuple[Setup, ...], dict[str, str]]:
    now = now.astimezone(IST)
    symbols = load_universe()
    master = kite.instruments("NSE")
    token_map, _ = build_instrument_maps(kite, instruments=master)
    failures: dict[str, str] = {}
    setups: list[Setup] = []

    def one(symbol: str):
        token = token_map.get(symbol)
        if token is None:
            return symbol, None, "symbol_not_found"
        try:
            rows = fetch_current_day_candles(kite, token, now)
            frame = normalize_historical_candles(rows, now)
            ha = to_heikin_ashi(frame)
            ha["ma"] = dwma(ha["close"], 10)
            date_value = pd.Timestamp(now.date())
            current = ha.loc[ha["date"].dt.date == date_value.date()].copy()
            if current.empty:
                return symbol, None, "no_current_candle"
            candle = current.iloc[-1]
            ma = float(candle["ma"]) if pd.notna(candle["ma"]) else None
            if ma is None:
                return symbol, None, "dwma_warmup"
            direction = None
            if float(candle["open"]) < ma < float(candle["close"]):
                direction = "LONG"
            elif float(candle["open"]) > ma > float(candle["close"]):
                direction = "SHORT"
            if direction is None:
                return symbol, None, None
            trigger = float(candle["high"]) if direction == "LONG" else float(candle["low"])
            setup_at = pd.Timestamp(candle["date"]).to_pydatetime()
            return symbol, Setup(
                symbol=symbol, direction=direction, setup_at=setup_at,
                setup_open=float(candle["open"]), setup_high=float(candle["high"]),
                setup_low=float(candle["low"]), setup_close=float(candle["close"]),
                ha_open=float(candle["open"]), ha_high=float(candle["high"]),
                ha_low=float(candle["low"]), ha_close=float(candle["close"]),
                dwma=ma, trigger=trigger, instrument_token=token,
            ), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(one, symbol): symbol for symbol in symbols}
        for future in as_completed(futures):
            symbol, setup, failure = future.result()
            if setup is not None:
                setups.append(setup)
            if failure:
                failures[symbol] = failure
    return tuple(setups), failures


class Mission06PaperEngine:
    def __init__(self, store: Mission06Store, *, clock: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.setups: dict[str, Setup] = {}
        self.entry_setups: dict[str, Setup] = {}
        self.opposite_setups: dict[str, Setup] = {}
        self.positions: dict[str, Position] = {}
        self.selected: list[tuple[str, str, datetime]] = []
        self._ha_sequence: dict[str, list[datetime]] = {}
        self._lock = Lock()

    def arm_setups(self, setups: Iterable[Setup]) -> None:
        self.setups = {setup.symbol: setup for setup in setups}
        self.entry_setups = dict(self.setups)
        self.opposite_setups = dict(self.setups)

    def arm_opposite_setups(self, setups: Iterable[Setup]) -> None:
        self.opposite_setups = {setup.symbol: setup for setup in setups}

    def restore(self, trading_date: date) -> None:
        for position in self.store.load_positions():
            self.positions[position.lifecycle_id] = position
        self.selected = self.store.selection(trading_date)
        open_symbols = {p.symbol for p in self.positions.values() if p.closed_at is None}
        for event in reversed(self.store.recent_events(1000)):
            if event["symbol"] not in open_symbols:
                continue
            payload = json.loads(event["payload_json"])
            if event["event_type"] == "HA_STOP_SEQUENCE_BREAK":
                self._ha_sequence.pop(event["symbol"], None)
            elif event["event_type"] == "HA_STOP_CANDLE":
                at = datetime.fromisoformat(payload["candle_at"])
                self._ha_sequence.setdefault(event["symbol"], []).append(at)
                self._ha_sequence[event["symbol"]] = self._ha_sequence[event["symbol"]][-2:]

    def _event(self, event_type: str, symbol: str, direction: str | None, payload: dict) -> None:
        self.store.add_event(PaperEvent(self.clock(), event_type, symbol, direction, payload))

    def _fill(self, spot: Decimal, direction: str, side: str) -> tuple[Decimal, Decimal]:
        adverse = Decimal("1") + SLIPPAGE if side == "ENTRY" and direction == "LONG" else Decimal("1") - SLIPPAGE
        if side == "EXIT" and direction == "LONG":
            adverse = Decimal("1") - SLIPPAGE
        if side == "EXIT" and direction == "SHORT":
            adverse = Decimal("1") + SLIPPAGE
        execution = spot * adverse
        slippage = ((execution - spot) / spot * 100 if direction == "LONG" else (spot - execution) / spot * 100)
        if side == "EXIT":
            slippage = -slippage if direction == "LONG" else -slippage
        return execution, slippage

    def multiplier(self, kite, symbol: str, spot: Decimal) -> Decimal:
        master = kite.instruments("NSE")
        token_map, _ = build_instrument_maps(kite, instruments=master)
        token = token_map.get(symbol)
        if token is None:
            raise ValueError("Instrument token unavailable.")
        params = [{
            "exchange": "NSE", "tradingsymbol": symbol, "transaction_type": "BUY",
            "quantity": 1, "product": "MIS", "order_type": "MARKET", "variety": "regular",
        }]
        response = kite.order_margins(params)
        if not isinstance(response, list) or not response:
            raise ValueError("Kite MIS margin unavailable.")
        total = response[0].get("total")
        if total is None:
            raise ValueError("Kite MIS margin total unavailable.")
        required = Decimal(str(total))
        if required <= 0:
            raise ValueError("Kite MIS margin invalid.")
        multiplier = spot / required
        if multiplier <= 0 or not multiplier.is_finite():
            raise ValueError("Kite MIS multiplier invalid.")
        return multiplier

    def process_tick(
        self, kite, symbol: str, spot: Decimal, timestamp: datetime,
        *, received_at: datetime | None = None,
    ) -> Position | None:
        received_at = received_at or self.clock()
        local = received_at.astimezone(IST)
        setup = self.entry_setups.get(symbol)
        opposite = self.opposite_setups.get(symbol)
        existing = next(
            (p for p in self.positions.values()
             if p.symbol == symbol and p.closed_at is None),
            None,
        )
        if existing is not None and opposite is not None:
            confirmation_open = opposite.setup_at.astimezone(IST) + __import__("datetime").timedelta(minutes=15)
            confirmation_close = confirmation_open + __import__("datetime").timedelta(minutes=15)
            if not confirmation_open <= local < confirmation_close:
                return None
            if opposite.direction != existing.direction and (
                opposite.direction == "LONG" and spot > Decimal(str(opposite.trigger))
                or opposite.direction == "SHORT" and spot < Decimal(str(opposite.trigger))
            ):
                self._exit(existing, existing.remaining, "OPPOSITE_SIGNAL", spot, received_at)
                existing.closed_at = received_at
                existing.exit_reason = "OPPOSITE_SIGNAL"
                self.store.save_position(existing)
                if local.time() <= time(12, 45) and not self.store.reversal_used(local.date(), symbol):
                    self.store.mark_reversal(local.date(), symbol, received_at)
                    existing.reversal_used = True
                    self.store.save_position(existing)
                    return self._reverse(kite, opposite, spot, received_at)
                return existing
        if setup is None or not (
            time(9, 30) <= local.time() < time(9, 45)
        ):
            return None
        if setup.direction == "LONG" and spot <= Decimal(str(setup.trigger)):
            return None
        if setup.direction == "SHORT" and spot >= Decimal(str(setup.trigger)):
            return None
        with self._lock:
            if len(self.selected) >= 5 or any(item[0] == symbol for item in self.selected):
                return None
            self.selected.append((symbol, setup.direction, timestamp))
            rank = len(self.selected)
            self.store.save_selection(local.date(), rank, symbol, setup.direction, timestamp)
        try:
            multiplier = self.multiplier(kite, symbol, spot)
            buying_power = ALLOCATION * multiplier
            quantity = int((buying_power / spot).to_integral_value(rounding=ROUND_DOWN))
            if quantity <= 0:
                raise ValueError("Zero quantity.")
            execution, slippage = self._fill(spot, setup.direction, "ENTRY")
            target1 = spot * (Decimal("1.005") if setup.direction == "LONG" else Decimal("0.995"))
            target2 = spot * (Decimal("1.01") if setup.direction == "LONG" else Decimal("0.99"))
            position = Position(
                symbol=symbol, direction=setup.direction, setup=setup,
                entry_spot=spot, execution_price=execution, slippage_pct=slippage,
                quantity=quantity, remaining=quantity, multiplier=multiplier,
                target1=target1, target2=target2, entry_at=received_at,
                lifecycle_id=f"{symbol}:{received_at.isoformat()}",
            )
            self.positions[position.lifecycle_id] = position
            self.store.save_position(position)
            self._event("PAPER_ENTRY", symbol, setup.direction, {
                "rank": rank, "entry_spot": str(spot), "execution_price": str(execution),
                "slippage_pct": str(slippage), "quantity": quantity,
                "multiplier": str(multiplier), "buying_power": str(buying_power),
                "trigger_at": timestamp.isoformat(), "received_at": received_at.isoformat(),
            })
            return position
        except Exception as exc:
            self._event("ENTRY_REJECTED", symbol, setup.direction, {
                "rank": rank, "category": type(exc).__name__, "detail": str(exc),
            })
            return None

    def _reverse(
        self, kite, setup: Setup, spot: Decimal, at: datetime
    ) -> Position | None:
        try:
            multiplier = self.multiplier(kite, setup.symbol, spot)
            buying_power = ALLOCATION * multiplier
            quantity = int((buying_power / spot).to_integral_value(rounding=ROUND_DOWN))
            if quantity <= 0:
                raise ValueError("Zero reverse quantity.")
            execution, slippage = self._fill(spot, setup.direction, "ENTRY")
            target1 = spot * (Decimal("1.005") if setup.direction == "LONG" else Decimal("0.995"))
            target2 = spot * (Decimal("1.01") if setup.direction == "LONG" else Decimal("0.99"))
            position = Position(
                symbol=setup.symbol, direction=setup.direction, setup=setup,
                entry_spot=spot, execution_price=execution, slippage_pct=slippage,
                quantity=quantity, remaining=quantity, multiplier=multiplier,
                target1=target1, target2=target2, entry_at=at,
                lifecycle_id=f"{setup.symbol}:reverse:{at.isoformat()}",
                reversed=True,
            )
            self.positions[position.lifecycle_id] = position
            self.store.save_position(position)
            self._event("REVERSAL_FILLED", setup.symbol, setup.direction, {
                "entry_spot": str(spot), "execution_price": str(execution),
                "slippage_pct": str(slippage), "quantity": quantity,
                "multiplier": str(multiplier), "allocation": "20000",
            })
            return position
        except Exception as exc:
            self._event("REVERSAL_FAILED", setup.symbol, setup.direction, {
                "category": type(exc).__name__, "detail": str(exc),
            })
            return None

    def _exit(self, position: Position, quantity: int, reason: str, spot: Decimal, at: datetime) -> None:
        if quantity <= 0 or quantity > position.remaining:
            return
        execution_id = f"{position.lifecycle_id}:{reason}:{at.isoformat()}:{quantity}"
        if not self.store.claim_execution(execution_id, at):
            return
        execution, slippage = self._fill(spot, position.direction, "EXIT")
        sign = Decimal("1") if position.direction == "LONG" else Decimal("-1")
        pnl = sign * (execution - position.execution_price) * quantity
        position.remaining -= quantity
        position.gross_pnl += pnl
        position.net_pnl = position.gross_pnl - CHARGE
        self.store.save_position(position)
        self._event(reason, position.symbol, position.direction, {
            "quantity": quantity, "remaining": position.remaining,
            "spot_reference": str(spot), "execution_price": str(execution),
            "slippage_pct": str(slippage), "gross_pnl": str(pnl),
            "at": at.isoformat(),
        })

    def monitor(self, symbol: str, spot: Decimal, at: datetime) -> None:
        position = next((p for p in self.positions.values() if p.symbol == symbol and p.closed_at is None), None)
        if position is None:
            return
        if position.direction == "LONG":
            target1 = spot >= position.target1
            target2 = spot >= position.target2
        else:
            target1 = spot <= position.target1
            target2 = spot <= position.target2
        if target1 and not position.target1_hit:
            quantity = int((Decimal(position.quantity) * Decimal("0.5")).to_integral_value(rounding=ROUND_DOWN))
            self._exit(position, quantity, "TARGET_1", spot, at)
            position.target1_hit = True
            self.store.save_position(position)
        if target2 and not position.target2_hit:
            quantity = int((Decimal(position.quantity) * Decimal("0.25")).to_integral_value(rounding=ROUND_DOWN))
            self._exit(position, quantity, "TARGET_2", spot, at)
            position.target2_hit = True
            self.store.save_position(position)

    def monitor_candle(
        self, symbol: str, candle_direction: str, spot: Decimal, at: datetime
    ) -> None:
        position = next(
            (p for p in self.positions.values()
             if p.symbol == symbol and p.closed_at is None),
            None,
        )
        if position is None or position.ha_stop_used:
            return
        if at <= position.entry_at:
            return
        opposite = "SHORT" if position.direction == "LONG" else "LONG"
        if candle_direction != opposite:
            self._ha_sequence.pop(symbol, None)
            self._event("HA_STOP_SEQUENCE_BREAK", symbol, position.direction, {
                "candle_at": at.isoformat(), "candle_direction": candle_direction,
            })
            return
        sequence = self._ha_sequence.get(symbol, [])
        sequence.append(at)
        self._ha_sequence[symbol] = sequence[-2:]
        self._event("HA_STOP_CANDLE", symbol, position.direction, {
            "candle_at": at.isoformat(), "candle_direction": candle_direction,
        })
        if len(sequence) < 2:
            return
        quantity = int((Decimal(position.remaining) * Decimal("0.5")).to_integral_value(rounding=ROUND_DOWN))
        if quantity <= 0:
            return
        self._exit(position, quantity, "HA_STOP", spot, at)
        position.ha_stop_used = True
        self.store.save_position(position)

    def square_off(self, symbol: str, spot: Decimal, at: datetime) -> None:
        position = next((p for p in self.positions.values() if p.symbol == symbol and p.closed_at is None), None)
        if position is None:
            return
        self._exit(position, position.remaining, "SQUARE_OFF", spot, at)
        position.closed_at = at
        position.exit_reason = "SQUARE_OFF"
        self.store.save_position(position)

    def status(self) -> dict:
        open_positions = [p for p in self.positions.values() if p.closed_at is None]
        return {
            "paper_mode": "PAPER TRADING ONLY",
            "selected_count": len(self.selected),
            "open_positions": len(open_positions),
            "positions": [
                {
                    "symbol": p.symbol, "direction": p.direction,
                    "entry_spot": str(p.entry_spot), "execution_price": str(p.execution_price),
                    "slippage_pct": str(p.slippage_pct), "quantity": p.quantity,
                    "remaining": p.remaining, "multiplier": str(p.multiplier),
                    "target1": str(p.target1), "target2": str(p.target2),
                    "gross_pnl": str(p.gross_pnl), "net_pnl": str(p.net_pnl),
                    "setup_at": p.setup.setup_at.isoformat(),
                    "setup_open": p.setup.setup_open, "setup_high": p.setup.setup_high,
                    "setup_low": p.setup.setup_low, "setup_close": p.setup.setup_close,
                    "ha_open": p.setup.ha_open, "ha_high": p.setup.ha_high,
                    "ha_low": p.setup.ha_low, "ha_close": p.setup.ha_close,
                    "dwma": p.setup.dwma, "trigger": p.setup.trigger,
                    "target1_hit": p.target1_hit, "target2_hit": p.target2_hit,
                    "ha_stop_used": p.ha_stop_used, "reversal_used": p.reversal_used,
                    "reversed": p.reversed, "closed_at": p.closed_at.isoformat() if p.closed_at else None,
                    "exit_reason": p.exit_reason, "charges": "100",
                }
                for p in open_positions
            ],
            "recent_events": self.store.recent_events(20),
        }
