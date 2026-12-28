from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from app.mission04.database import (
    Mission04Database,
    Mission04DatabaseError,
    _MIGRATION_1_PREFIX_END,
    _MIGRATION_1_PREFIX_START,
    _MIGRATION_1_SUFFIX,
    _migration_timestamp,
)


class Mission05DatabaseError(Mission04DatabaseError):
    pass


class Mission05Database(Mission04Database):
    supported_schema_version = 8

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        resolved = Path(path).expanduser().resolve()
        if resolved.is_file() and resolved.stat().st_size:
            try:
                with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)) as connection:
                    marker = connection.execute(
                        "SELECT mission FROM mission_identity"
                    ).fetchall()
            except sqlite3.Error as exc:
                raise Mission05DatabaseError(
                    "The existing database is not a verified Mission 05 ledger."
                ) from exc
            if marker != [("mission05",)]:
                raise Mission05DatabaseError(
                    "The existing database is not a verified Mission 05 ledger."
                )
        super().__init__(resolved, busy_timeout_ms=busy_timeout_ms)
        with self.connection(read_only=True) as connection:
            indexes = connection.execute("PRAGMA index_list(scan_evaluations)").fetchall()
            unique_columns = {
                tuple(row["name"] for row in connection.execute(
                    "SELECT name FROM pragma_index_info(?)", (index["name"],)
                ))
                for index in indexes if index["unique"]
            }
        if ("session_id", "candle_b_close_at", "strategy_version") in unique_columns:
            raise Mission05DatabaseError("Mission 05 ledger has an unsupported preliminary schema.")

    @staticmethod
    def _apply_migration_1(connection: sqlite3.Connection) -> None:
        schema = (
            _MIGRATION_1_PREFIX_START
            + "    UNIQUE (session_id, candle_b_close_at, strategy_version, evaluation_id)"
            + _MIGRATION_1_PREFIX_END
            + "        CAST(strftime('%s', opportunity_at) AS INTEGER)\n"
            + "        - CAST(strftime('%s', candle_b_open_at) AS INTEGER) >= 0\n"
            + "        AND CAST(strftime('%s', opportunity_at) AS INTEGER)\n"
            + "        - CAST(strftime('%s', candle_b_open_at) AS INTEGER) < 900\n"
            + _MIGRATION_1_SUFFIX
        )
        for statement in schema.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "CREATE TABLE mission_identity (mission TEXT PRIMARY KEY "
            "CHECK (mission = 'mission05'))"
        )
        connection.execute("INSERT INTO mission_identity(mission) VALUES ('mission05')")
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (1, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_8(connection: sqlite3.Connection) -> None:
        connection.execute("""
            CREATE TABLE mission05_option_trades (
                trade_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES trading_sessions(session_id),
                trading_date TEXT NOT NULL,
                signal_id TEXT NOT NULL UNIQUE REFERENCES signals(signal_id),
                direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
                status TEXT NOT NULL CHECK (status IN ('OPEN', 'RECOVERY_REQUIRED', 'CLOSED')),
                symbol TEXT NOT NULL,
                instrument_token INTEGER NOT NULL CHECK (instrument_token > 0),
                expiry TEXT NOT NULL,
                strike INTEGER NOT NULL CHECK (strike > 0),
                option_type TEXT NOT NULL CHECK (option_type IN ('CE', 'PE')),
                lot_size INTEGER NOT NULL CHECK (lot_size > 0),
                tick_size TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                entry_spot TEXT NOT NULL,
                entry_at TEXT NOT NULL,
                peak_spot TEXT,
                peak_at TEXT,
                latest_price TEXT,
                latest_price_at TEXT,
                recovery_reason TEXT,
                CHECK ((direction = 'LONG' AND option_type = 'CE')
                    OR (direction = 'SHORT' AND option_type = 'PE')),
                FOREIGN KEY (session_id, trading_date)
                    REFERENCES trading_sessions(session_id, trading_date)
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX mission05_option_one_open
            ON mission05_option_trades(trading_date)
            WHERE status IN ('OPEN', 'RECOVERY_REQUIRED')
        """)
        connection.execute("""
            CREATE TABLE mission05_option_lots (
                trade_id TEXT NOT NULL REFERENCES mission05_option_trades(trade_id),
                lot_number INTEGER NOT NULL CHECK (lot_number IN (1, 2)),
                exit_price TEXT,
                exit_spot TEXT,
                exit_at TEXT,
                exit_reason TEXT CHECK (exit_reason IN (
                    'TARGET_50', 'TARGET_100', 'TRAILING_30', 'STOP_LOSS', 'SQUARE_OFF'
                )),
                PRIMARY KEY (trade_id, lot_number),
                CHECK ((exit_price IS NULL AND exit_spot IS NULL AND exit_at IS NULL AND exit_reason IS NULL)
                    OR (exit_price IS NOT NULL AND exit_at IS NOT NULL AND exit_reason IS NOT NULL))
            )
        """)
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (8, _migration_timestamp()),
        )
