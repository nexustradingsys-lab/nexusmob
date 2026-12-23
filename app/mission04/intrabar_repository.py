from __future__ import annotations

from datetime import timedelta
import json
import sqlite3

from app.mission04.models import IntrabarSignal, Signal, utc_iso
from app.mission04.repository import Mission04Repository


STRATEGY_VERSION = "mission04-intrabar-v1"


class Mission04IntrabarRepository(Mission04Repository):
    def has_stream_recovery_lock(self, trade_id: str) -> bool:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT 1 FROM system_events WHERE idempotency_key = ?",
                (f"mission04:intrabar-stream-gap:{trade_id}",),
            ).fetchone()
        return row is not None

    def _evaluation_matches_signal(self, evaluation: sqlite3.Row, signal: Signal) -> bool:
        if signal.strategy_version != STRATEGY_VERSION:
            return super()._evaluation_matches_signal(evaluation, signal)
        return (
            isinstance(signal, IntrabarSignal)
            and evaluation["session_id"] == signal.session_id
            and evaluation["strategy_version"] == signal.strategy_version
            and evaluation["candle_b_close_at"]
            == utc_iso(signal.candle_b_open_at + timedelta(minutes=15))
            and evaluation["result"] == signal.direction.value
            and json.loads(evaluation["evaluation_json"]) == signal.values
        )
