from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import json
import sqlite3
from typing import Any

from app.mission04.models import Signal, TradingSession, WorkerLease, utc_iso
from app.mission04.repository import (
    ConcurrentUpdateError, InvalidStateTransitionError, Mission04Repository, _signal_from_row,
)
from app.mission05.database import Mission05Database
from app.mission05.entry_engine import STRATEGY_VERSION
from app.mission05.models import IntrabarSignal


class Mission05Repository(Mission04Repository):
    worker_lease_name = "mission05"

    def __init__(
        self,
        database: Mission05Database,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(database, Mission05Database):
            raise TypeError("Mission 05 requires its own verified database.")
        super().__init__(database, clock=clock)

    def _evaluation_identity(
        self, connection: sqlite3.Connection, values: tuple[Any, ...]
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM scan_evaluations WHERE evaluation_id = ?", values[:1]
        ).fetchone()

    def refresh_entry_authentication(
        self, session: TradingSession, *, auth_epoch: str, auth_baseline_at: datetime,
        updated_at: datetime, lease: WorkerLease,
    ) -> TradingSession:
        if not auth_epoch.strip():
            raise ValueError("Authentication epoch is required.")
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT state, version FROM trading_sessions WHERE session_id = ?",
                (session.session_id,),
            ).fetchone()
            if row is None or row["state"] not in ("ARMED", "SCANNING"):
                raise InvalidStateTransitionError("An armed entry session is required.")
            if row["version"] != session.version:
                raise ConcurrentUpdateError("Entry session changed during authentication refresh.")
            if connection.execute(
                "SELECT 1 FROM mission05_option_trades WHERE session_id = ? "
                "UNION ALL SELECT 1 FROM paper_trades WHERE session_id = ? LIMIT 1",
                (session.session_id, session.session_id),
            ).fetchone():
                raise InvalidStateTransitionError("A prior paper trade prevents entry re-arming.")
            connection.execute(
                "UPDATE trading_sessions SET auth_epoch = ?, auth_baseline_at = ?, "
                "updated_at = ?, version = version + 1 WHERE session_id = ? AND version = ?",
                (auth_epoch, utc_iso(auth_baseline_at), utc_iso(updated_at),
                 session.session_id, session.version),
            )
        refreshed = self.get_session(session.session_id)
        if refreshed is None:
            raise ConcurrentUpdateError("Entry session disappeared after authentication refresh.")
        return refreshed

    def _evaluation_matches_signal(self, evaluation: sqlite3.Row, signal: Signal) -> bool:
        return (
            isinstance(signal, IntrabarSignal)
            and signal.strategy_version == STRATEGY_VERSION
            and evaluation["session_id"] == signal.session_id
            and evaluation["strategy_version"] == signal.strategy_version
            and evaluation["candle_b_close_at"]
            == utc_iso(signal.candle_b_open_at + timedelta(minutes=15))
            and evaluation["result"] == signal.direction.value
            and json.loads(evaluation["evaluation_json"]) == signal.values
        )

    def get_signal(self, signal_id: str) -> IntrabarSignal | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM signals WHERE signal_id = ?", (signal_id,)
            ).fetchone()
        return _intrabar_signal_from_row(row) if row is not None else None

    def recent_signals(self, *, limit: int = 20) -> tuple[IntrabarSignal, ...]:
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500.")
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                "SELECT * FROM signals ORDER BY opportunity_at DESC, "
                "created_at DESC, signal_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return tuple(_intrabar_signal_from_row(row) for row in rows)


def _intrabar_signal_from_row(row: sqlite3.Row) -> IntrabarSignal:
    signal = _signal_from_row(row, IntrabarSignal)
    if not isinstance(signal, IntrabarSignal):
        raise TypeError("Mission 05 signal deserialization returned an invalid type.")
    return signal
