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
    supported_schema_version = 7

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
