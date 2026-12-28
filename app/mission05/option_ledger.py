from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import sqlite3
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from app.mission04.models import (
    Direction, EventSeverity, SessionState, SystemEvent, WorkerLease, parse_utc, utc_iso,
)
from app.mission04.repository import ConcurrentUpdateError, RepositoryError
from app.mission05.option_market_data import OptionQuote
from app.mission05.option_selection import OptionContract
from app.mission05.repository import Mission05Repository


_IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class OptionLot:
    number: int
    exit_price: Decimal | None
    exit_spot: Decimal | None
    exit_at: datetime | None
    reason: str | None


@dataclass(frozen=True)
class OptionTrade:
    trade_id: str
    session_id: str
    trading_date: date
    signal_id: str
    direction: Direction
    status: str
    contract: OptionContract
    entry_price: Decimal
    entry_spot: Decimal
    entry_at: datetime
    lots: tuple[OptionLot, ...]
    peak_spot: Decimal | None
    peak_at: datetime | None
    latest_price: Decimal | None
    latest_price_at: datetime | None
    recovery_reason: str | None


@dataclass(frozen=True)
class OptionEntry:
    signal_id: str
    session_id: str
    trading_date: date
    direction: Direction
    spot: Decimal
    quote: OptionQuote
    at: datetime


class OptionLedger:
    def __init__(self, repository: Mission05Repository) -> None:
        self.repository = repository

    def get(self, trade_id: str) -> OptionTrade | None:
        with self.repository.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM mission05_option_trades WHERE trade_id = ?", (trade_id,)
            ).fetchone()
            return self._trade(connection, row) if row is not None else None

    def for_date(self, trading_date: date) -> tuple[OptionTrade, ...]:
        with self.repository.database.connection(read_only=True) as connection:
            rows = connection.execute(
                "SELECT * FROM mission05_option_trades WHERE trading_date = ? ORDER BY entry_at",
                (trading_date.isoformat(),),
            ).fetchall()
            return tuple(self._trade(connection, row) for row in rows)

    def unresolved(self) -> tuple[OptionTrade, ...]:
        with self.repository.database.connection(read_only=True) as connection:
            rows = connection.execute(
                "SELECT * FROM mission05_option_trades "
                "WHERE status IN ('OPEN', 'RECOVERY_REQUIRED') ORDER BY entry_at"
            ).fetchall()
            return tuple(self._trade(connection, row) for row in rows)

    def enter(self, entry: OptionEntry, *, lease: WorkerLease) -> OptionTrade:
        with self.repository.database.transaction() as connection:
            self.repository._assert_current_lease(connection, lease)
            trade_id = self._insert_entry(connection, entry, reversal=False)
        trade = self.get(trade_id)
        if trade is None:
            raise RepositoryError("Recorded option trade disappeared.")
        return trade

    def exit(
        self, trade: OptionTrade, *, lot_numbers: tuple[int, ...], quote: OptionQuote,
        spot: Decimal | None, at: datetime, reason: str, lease: WorkerLease,
        reversal: OptionEntry | None = None, observed_at: datetime | None = None,
    ) -> OptionTrade | None:
        if reason not in {"TARGET_50", "TARGET_100", "TRAILING_30", "STOP_LOSS", "SQUARE_OFF"}:
            raise ValueError("Invalid option exit reason.")
        if quote.contract != trade.contract or not lot_numbers or len(set(lot_numbers)) != len(lot_numbers):
            raise ValueError("Option exit identity or lots are invalid.")
        if at < quote.received_at or at < trade.entry_at:
            raise ValueError("Option exit precedes its quote or entry.")
        if spot is not None and (not spot.is_finite() or spot <= 0):
            raise ValueError("Option exit spot reference is invalid.")
        if reason in {"TARGET_50", "TARGET_100", "TRAILING_30"}:
            if spot is None:
                raise ValueError("Spot-triggered option exits require an observed spot price.")
            sign = 1 if trade.direction is Direction.LONG else -1
            progress = (spot - trade.entry_spot) * sign
            if reason == "TARGET_50" and progress < 50:
                raise ValueError("The first spot target has not been reached.")
            if reason == "TARGET_100" and progress < 100:
                raise ValueError("The second spot target has not been reached.")
            if reason == "TRAILING_30" and (
                trade.peak_spot is None or progress > (trade.peak_spot - trade.entry_spot) * sign - 30
            ):
                raise ValueError("The spot trailing stop has not been reached.")
        if reversal is not None and (reason != "STOP_LOSS" or at.astimezone(_IST).time() > time(12, 45)):
            raise ValueError("Only a timely opposite stop may reverse.")
        with self.repository.database.transaction() as connection:
            self.repository._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT * FROM mission05_option_trades WHERE trade_id = ?", (trade.trade_id,)
            ).fetchone()
            if row is None or row["status"] not in ("OPEN", "RECOVERY_REQUIRED"):
                raise ConcurrentUpdateError("Option trade is no longer open.")
            if row["status"] == "RECOVERY_REQUIRED" and reason != "SQUARE_OFF":
                raise RepositoryError("A recovery-locked option position cannot take a normal exit.")
            if self._trade(connection, row) != trade:
                raise ConcurrentUpdateError("Option trade changed before exit.")
            open_numbers = tuple(lot.number for lot in trade.lots if lot.exit_at is None)
            if any(number not in open_numbers for number in lot_numbers):
                raise ConcurrentUpdateError("Option lot is already closed.")
            if reason == "TARGET_50" and lot_numbers != (1,):
                raise ValueError("The first target closes lot one only.")
            if reason != "TARGET_50" and tuple(lot_numbers) != open_numbers:
                raise ValueError("The exit must close all remaining lots.")
            for number in lot_numbers:
                connection.execute(
                    "UPDATE mission05_option_lots SET exit_price = ?, exit_spot = ?, "
                    "exit_at = ?, exit_reason = ? WHERE trade_id = ? AND lot_number = ?",
                    (str(quote.last_price), str(spot) if spot is not None else None,
                     utc_iso(at), reason, trade.trade_id, number),
                )
                self._alert(connection, trade, number, at, quote.last_price, spot, reason)
            if reason == "TARGET_50":
                if spot is None or observed_at is None or not trade.entry_at < observed_at <= at:
                    raise ValueError("First target requires the observed spot price.")
                connection.execute(
                    "UPDATE mission05_option_trades SET peak_spot = ?, peak_at = ?, "
                    "latest_price = ?, latest_price_at = ? WHERE trade_id = ?",
                    (str(spot), utc_iso(observed_at), str(quote.last_price), utc_iso(quote.source_at),
                     trade.trade_id),
                )
            else:
                connection.execute(
                    "UPDATE mission05_option_trades SET status = 'CLOSED', latest_price = ?, "
                    "latest_price_at = ? WHERE trade_id = ?",
                    (str(quote.last_price), utc_iso(quote.source_at), trade.trade_id),
                )
            self._event(connection, trade.session_id, at, "OPTION_LOT_EXIT", {
                "trade_id": trade.trade_id, "lots": list(lot_numbers), "reason": reason,
                "option_price": str(quote.last_price), "spot_price": str(spot) if spot else None,
            })
            if reversal is not None:
                if reversal.direction is trade.direction or reversal.session_id != trade.session_id:
                    raise ValueError("Reversal must be the opposite direction in the same session.")
                trade_id = self._insert_entry(connection, reversal, reversal=True)
            else:
                trade_id = None
                if reason != "TARGET_50":
                    connection.execute(
                        "UPDATE trading_sessions SET state = 'DAY_COMPLETE', "
                        "version = version + 1, updated_at = ?, finished_at = ? "
                        "WHERE session_id = ?",
                        (utc_iso(at), utc_iso(at), trade.session_id),
                    )
        return self.get(trade_id) if trade_id else None

    def update_peak(
        self, trade: OptionTrade, *, spot: Decimal, at: datetime, lease: WorkerLease,
    ) -> None:
        with self.repository.database.transaction() as connection:
            self.repository._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT * FROM mission05_option_trades WHERE trade_id = ?", (trade.trade_id,)
            ).fetchone()
            if row is None or row["status"] != "OPEN" or row["peak_spot"] is None:
                raise ConcurrentUpdateError("A trailing option position is required.")
            old = Decimal(row["peak_spot"])
            better = spot > old if trade.direction is Direction.LONG else spot < old
            if better:
                if at < parse_utc(row["peak_at"]):
                    raise ValueError("Trailing peak time moved backwards.")
                connection.execute(
                    "UPDATE mission05_option_trades SET peak_spot = ?, peak_at = ? WHERE trade_id = ?",
                    (str(spot), utc_iso(at), trade.trade_id),
                )

    def record_quote(self, trade: OptionTrade, quote: OptionQuote, *, lease: WorkerLease) -> None:
        if quote.contract != trade.contract:
            raise ValueError("Option quote identity does not match the trade.")
        with self.repository.database.transaction() as connection:
            self.repository._assert_current_lease(connection, lease)
            changed = connection.execute(
                "UPDATE mission05_option_trades SET latest_price = ?, latest_price_at = ? "
                "WHERE trade_id = ? AND status IN ('OPEN', 'RECOVERY_REQUIRED')",
                (str(quote.last_price), utc_iso(quote.source_at), trade.trade_id),
            )
            if changed.rowcount != 1:
                raise ConcurrentUpdateError("Option trade changed before quote recording.")

    def mark_recovery(self, trade: OptionTrade, *, at: datetime, reason: str, lease: WorkerLease) -> None:
        with self.repository.database.transaction() as connection:
            self.repository._assert_current_lease(connection, lease)
            updated = connection.execute(
                "UPDATE mission05_option_trades SET status = 'RECOVERY_REQUIRED', recovery_reason = ? "
                "WHERE trade_id = ? AND status = 'OPEN'",
                (reason, trade.trade_id),
            )
            if updated.rowcount:
                self._event(connection, trade.session_id, at, "RECOVERY_REQUIRED", {
                    "trade_id": trade.trade_id, "reason": reason, "paper_only": True,
                }, severity=EventSeverity.ERROR)

    def _insert_entry(self, connection: sqlite3.Connection, entry: OptionEntry, *, reversal: bool) -> str:
        contract = entry.quote.contract
        if entry.spot <= 0 or not entry.spot.is_finite() or entry.at < entry.quote.received_at:
            raise ValueError("Option entry quote or spot is invalid.")
        if contract.option_type != ("CE" if entry.direction is Direction.LONG else "PE"):
            raise ValueError("Option type does not match signal direction.")
        session = connection.execute(
            "SELECT * FROM trading_sessions WHERE session_id = ?", (entry.session_id,)
        ).fetchone()
        signal = connection.execute(
            "SELECT * FROM signals WHERE signal_id = ?", (entry.signal_id,)
        ).fetchone()
        if (
            session is None or signal is None or session["trading_date"] != entry.trading_date.isoformat()
            or signal["session_id"] != entry.session_id or signal["direction"] != entry.direction.value
            or signal["strategy_version"] != session["strategy_version"]
            or session["auth_baseline_at"] is None
            or signal["opportunity_at"] <= session["auth_baseline_at"]
            or signal["opportunity_at"] > utc_iso(entry.at)
        ):
            raise RepositoryError("Option entry signal or authentication baseline is invalid.")
        existing = connection.execute(
            "SELECT COUNT(*) FROM mission05_option_trades WHERE trading_date = ?",
            (entry.trading_date.isoformat(),),
        ).fetchone()[0]
        legacy = connection.execute(
            "SELECT 1 FROM paper_trades WHERE trading_date = ?", (entry.trading_date.isoformat(),)
        ).fetchone()
        expected_state = SessionState.POSITION_OPEN.value if reversal else None
        if legacy or existing != (1 if reversal else 0):
            raise RepositoryError("Option trade limit or legacy futures day lock is active.")
        if reversal:
            if session["state"] != expected_state:
                raise RepositoryError("Option reversal requires an open session.")
        elif session["state"] not in (SessionState.ARMED.value, SessionState.SCANNING.value):
            raise RepositoryError("Session is not armed for an option entry.")
        trade_id = str(uuid4())
        connection.execute(
            "INSERT INTO mission05_option_trades "
            "(trade_id, session_id, trading_date, signal_id, direction, status, symbol, "
            "instrument_token, expiry, strike, option_type, lot_size, tick_size, entry_price, "
            "entry_spot, entry_at, latest_price, latest_price_at) "
            "VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (trade_id, entry.session_id, entry.trading_date.isoformat(), entry.signal_id,
             entry.direction.value, contract.symbol, contract.instrument_token, contract.expiry.isoformat(),
             contract.strike, contract.option_type, contract.lot_size, str(contract.tick_size),
             str(entry.quote.last_price), str(entry.spot), utc_iso(entry.at),
             str(entry.quote.last_price), utc_iso(entry.quote.source_at)),
        )
        connection.executemany(
            "INSERT INTO mission05_option_lots (trade_id, lot_number) VALUES (?, ?)",
            ((trade_id, 1), (trade_id, 2)),
        )
        row = connection.execute(
            "SELECT * FROM mission05_option_trades WHERE trade_id = ?", (trade_id,)
        ).fetchone()
        trade = self._trade(connection, row)
        for number in (1, 2):
            self._alert(connection, trade, number, entry.at)
        self._event(connection, entry.session_id, entry.at, "OPTION_PAPER_ENTRY", {
            "trade_id": trade_id, "contract": contract.symbol, "option_type": contract.option_type,
            "strike": contract.strike, "expiry": contract.expiry.isoformat(),
            "quantity": 2 * contract.lot_size, "spot_price": str(entry.spot),
            "option_price": str(entry.quote.last_price), "paper_only": True,
        })
        connection.execute(
            "UPDATE trading_sessions SET state = 'POSITION_OPEN', version = version + 1, "
            "updated_at = ? WHERE session_id = ?", (utc_iso(entry.at), entry.session_id)
        )
        return trade_id

    def _alert(self, connection, trade, number, at, exit_price=None, exit_spot=None, reason=None):
        target = trade.entry_spot + (
            Decimal(50 if number == 1 else 100)
            * (1 if trade.direction is Direction.LONG else -1)
        )
        action = "EXIT" if exit_price is not None else "ENTRY"
        key = f"mission05:lot-alert:{trade.trade_id}:{number}:{action}"
        payload = {
            "trade_id": trade.trade_id, "lot_number": number, "instrument_kind": "OPTION",
            "contract": trade.contract.symbol, "direction": trade.direction.value,
            "option_type": trade.contract.option_type, "strike": trade.contract.strike,
            "expiry": trade.contract.expiry.isoformat(), "quantity": trade.contract.lot_size,
            "entry_at": utc_iso(trade.entry_at), "entry_spot": str(trade.entry_spot),
            "entry_price": str(trade.entry_price), "target": str(target), "target_basis": "SPOT",
            "stop_loss": "Opposite HA/DWMA breakout" + (
                "; 30-point spot trail after +50" if number == 2 else ""
            ),
        }
        if exit_price is not None:
            payload.update({
                "exit_at": utc_iso(at), "exit_spot": str(exit_spot) if exit_spot is not None else None,
                "exit_price": str(exit_price), "exit_reason": reason,
                "gross_pnl": str((exit_price - trade.entry_price) * trade.contract.lot_size),
            })
        self.repository._insert_system_event(connection, SystemEvent(
            event_id=str(uuid5(NAMESPACE_URL, key)), idempotency_key=key,
            session_id=trade.session_id, event_type=f"PAPER_LOT_{action}",
            severity=EventSeverity.INFO, occurred_at=at, payload=payload,
        ))

    def _event(self, connection, session_id, at, event_type, payload, severity=EventSeverity.INFO):
        key = f"mission05:{event_type}:{uuid4().hex}"
        self.repository._insert_system_event(connection, SystemEvent(
            event_id=str(uuid4()), idempotency_key=key, session_id=session_id,
            event_type=event_type, severity=severity, occurred_at=at, payload=payload,
        ))

    @staticmethod
    def _trade(connection: sqlite3.Connection, row: sqlite3.Row) -> OptionTrade:
        lots = connection.execute(
            "SELECT * FROM mission05_option_lots WHERE trade_id = ? ORDER BY lot_number",
            (row["trade_id"],),
        ).fetchall()
        if [lot["lot_number"] for lot in lots] != [1, 2]:
            raise RepositoryError("Option trade must contain exactly two lots.")
        return OptionTrade(
            trade_id=row["trade_id"], session_id=row["session_id"],
            trading_date=date.fromisoformat(row["trading_date"]), signal_id=row["signal_id"],
            direction=Direction(row["direction"]), status=row["status"],
            contract=OptionContract(
                row["symbol"], row["instrument_token"], date.fromisoformat(row["expiry"]),
                row["strike"], row["option_type"], row["lot_size"], Decimal(row["tick_size"]),
            ),
            entry_price=Decimal(row["entry_price"]), entry_spot=Decimal(row["entry_spot"]),
            entry_at=parse_utc(row["entry_at"]),
            lots=tuple(OptionLot(
                lot["lot_number"], Decimal(lot["exit_price"]) if lot["exit_price"] else None,
                Decimal(lot["exit_spot"]) if lot["exit_spot"] else None,
                parse_utc(lot["exit_at"]) if lot["exit_at"] else None, lot["exit_reason"],
            ) for lot in lots),
            peak_spot=Decimal(row["peak_spot"]) if row["peak_spot"] else None,
            peak_at=parse_utc(row["peak_at"]) if row["peak_at"] else None,
            latest_price=Decimal(row["latest_price"]) if row["latest_price"] else None,
            latest_price_at=parse_utc(row["latest_price_at"]) if row["latest_price_at"] else None,
            recovery_reason=row["recovery_reason"],
        )
