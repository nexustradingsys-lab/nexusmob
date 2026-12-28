from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Generator


DEFAULT_DATABASE_PATH = Path("/var/lib/nexus-mobile/mission04/mission04.sqlite3")
CURRENT_SCHEMA_VERSION = 10


class Mission04DatabaseError(RuntimeError):
    pass


class UnsupportedSchemaVersionError(Mission04DatabaseError):
    pass


class DatabaseIntegrityError(Mission04DatabaseError):
    pass


_MIGRATION_1_PREFIX_START = """
CREATE TABLE trading_sessions (
    session_id TEXT PRIMARY KEY,
    trading_date TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN (
        'CALENDAR_CHECK', 'WAITING_AUTH', 'ARMED', 'SCANNING', 'POSITION_OPEN',
        'NO_TRADE', 'DAY_COMPLETE', 'RECOVERY_REQUIRED', 'BLOCKED'
    )),
    calendar_version TEXT,
    auth_epoch TEXT,
    auth_baseline_at TEXT CHECK (auth_baseline_at IS NULL OR substr(auth_baseline_at, -1) = 'Z'),
    last_entry_candle_close_at TEXT CHECK (
        last_entry_candle_close_at IS NULL OR substr(last_entry_candle_close_at, -1) = 'Z'
    ),
    strategy_version TEXT NOT NULL,
    started_at TEXT CHECK (started_at IS NULL OR substr(started_at, -1) = 'Z'),
    finished_at TEXT CHECK (finished_at IS NULL OR substr(finished_at, -1) = 'Z'),
    reason TEXT,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at TEXT NOT NULL CHECK (substr(created_at, -1) = 'Z'),
    updated_at TEXT NOT NULL CHECK (substr(updated_at, -1) = 'Z'),
    UNIQUE (session_id, trading_date)
);

CREATE TABLE market_candles (
    candle_id TEXT PRIMARY KEY,
    instrument_role TEXT NOT NULL CHECK (instrument_role = 'SPOT'),
    instrument_token INTEGER NOT NULL CHECK (instrument_token > 0),
    interval TEXT NOT NULL CHECK (interval = '15minute'),
    candle_open_at TEXT NOT NULL CHECK (substr(candle_open_at, -1) = 'Z'),
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL CHECK (volume IS NULL OR volume >= 0),
    source TEXT NOT NULL,
    received_at TEXT NOT NULL CHECK (substr(received_at, -1) = 'Z'),
    payload_hash TEXT NOT NULL,
    UNIQUE (instrument_token, interval, candle_open_at),
    CHECK (high >= open AND high >= close AND high >= low),
    CHECK (low <= open AND low <= close AND low <= high)
);

CREATE TABLE scan_evaluations (
    evaluation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES trading_sessions(session_id),
    candle_b_close_at TEXT NOT NULL CHECK (substr(candle_b_close_at, -1) = 'Z'),
    strategy_version TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('NO_SIGNAL', 'LONG', 'SHORT', 'DATA_INVALID')),
    evaluation_json TEXT NOT NULL,
    created_at TEXT NOT NULL CHECK (substr(created_at, -1) = 'Z'),
"""

_MIGRATION_1_PREFIX_END = """
);

CREATE TABLE signals (
    signal_id TEXT PRIMARY KEY,
    evaluation_id TEXT NOT NULL UNIQUE REFERENCES scan_evaluations(evaluation_id),
    session_id TEXT NOT NULL REFERENCES trading_sessions(session_id),
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    candle_a_open_at TEXT NOT NULL CHECK (substr(candle_a_open_at, -1) = 'Z'),
    candle_b_open_at TEXT NOT NULL CHECK (substr(candle_b_open_at, -1) = 'Z'),
    opportunity_at TEXT NOT NULL CHECK (substr(opportunity_at, -1) = 'Z'),
    strategy_version TEXT NOT NULL,
    values_json TEXT NOT NULL,
    created_at TEXT NOT NULL CHECK (substr(created_at, -1) = 'Z'),
    UNIQUE (session_id, opportunity_at, strategy_version),
    CHECK (
        CAST(strftime('%s', candle_b_open_at) AS INTEGER)
        - CAST(strftime('%s', candle_a_open_at) AS INTEGER) = 900
    ),
    CHECK (
"""

_MIGRATION_1_PREFIX = (
    _MIGRATION_1_PREFIX_START
    + "    UNIQUE (session_id, candle_b_close_at, strategy_version)"
    + _MIGRATION_1_PREFIX_END
)

_MIGRATION_1_SUFFIX = """
    )
);

CREATE TABLE paper_trades (
    trade_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE,
    trading_date TEXT NOT NULL UNIQUE,
    signal_id TEXT NOT NULL UNIQUE REFERENCES signals(signal_id),
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    status TEXT NOT NULL CHECK (status IN (
        'OPEN', 'CLOSED_TARGET', 'CLOSED_STOP_LOSS', 'CLOSED_SQUARE_OFF', 'RECOVERY_REQUIRED'
    )),
    futures_exchange TEXT NOT NULL,
    futures_segment TEXT NOT NULL,
    futures_instrument_type TEXT NOT NULL,
    futures_underlying TEXT NOT NULL,
    futures_symbol TEXT NOT NULL,
    futures_token INTEGER NOT NULL CHECK (futures_token > 0),
    futures_expiry TEXT NOT NULL,
    lot_size INTEGER NOT NULL CHECK (lot_size > 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0 AND quantity = lot_size),
    master_fetched_at TEXT NOT NULL CHECK (substr(master_fetched_at, -1) = 'Z'),
    master_fingerprint TEXT NOT NULL,
    entry_price REAL NOT NULL CHECK (entry_price > 0),
    entry_at TEXT NOT NULL CHECK (substr(entry_at, -1) = 'Z'),
    target_price REAL NOT NULL CHECK (target_price > 0),
    exit_price REAL CHECK (exit_price IS NULL OR exit_price > 0),
    exit_at TEXT CHECK (exit_at IS NULL OR substr(exit_at, -1) = 'Z'),
    exit_reason TEXT CHECK (exit_reason IS NULL OR exit_reason IN ('SQUARE_OFF', 'STOP_LOSS', 'TARGET')),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at TEXT NOT NULL CHECK (substr(created_at, -1) = 'Z'),
    updated_at TEXT NOT NULL CHECK (substr(updated_at, -1) = 'Z'),
    CHECK (
        (status IN ('OPEN', 'RECOVERY_REQUIRED') AND exit_price IS NULL AND exit_at IS NULL AND exit_reason IS NULL)
        OR
        (status IN ('CLOSED_TARGET', 'CLOSED_STOP_LOSS', 'CLOSED_SQUARE_OFF')
         AND exit_price IS NOT NULL AND exit_at IS NOT NULL AND exit_reason IS NOT NULL)
    ),
    FOREIGN KEY (session_id, trading_date)
        REFERENCES trading_sessions(session_id, trading_date)
);

CREATE TABLE market_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES trading_sessions(session_id),
    trade_id TEXT REFERENCES paper_trades(trade_id),
    role TEXT NOT NULL CHECK (role IN ('SPOT', 'FUTURES')),
    instrument_token INTEGER NOT NULL CHECK (instrument_token > 0),
    sampled_at TEXT NOT NULL CHECK (substr(sampled_at, -1) = 'Z'),
    source_at TEXT CHECK (source_at IS NULL OR substr(source_at, -1) = 'Z'),
    last_price REAL NOT NULL CHECK (last_price > 0),
    freshness TEXT NOT NULL,
    source TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE
);

CREATE TABLE trade_events (
    event_id TEXT PRIMARY KEY,
    trade_id TEXT NOT NULL REFERENCES paper_trades(trade_id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'PAPER_ENTRY', 'EXIT_CONDITION_OBSERVED', 'PAPER_EXIT', 'RECOVERY_REQUIRED'
    )),
    occurred_at TEXT NOT NULL CHECK (substr(occurred_at, -1) = 'Z'),
    payload_json TEXT NOT NULL,
    UNIQUE (trade_id, sequence)
);

CREATE TABLE system_events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT REFERENCES trading_sessions(session_id),
    idempotency_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('INFO', 'WARNING', 'ERROR', 'CRITICAL')),
    occurred_at TEXT NOT NULL CHECK (substr(occurred_at, -1) = 'Z'),
    payload_json TEXT NOT NULL,
    notification_state TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (notification_state IN ('PENDING', 'SENT', 'FAILED', 'NOT_REQUIRED'))
);

CREATE TABLE worker_leases (
    lease_name TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    fencing_token INTEGER NOT NULL CHECK (fencing_token > 0),
    acquired_at TEXT NOT NULL CHECK (substr(acquired_at, -1) = 'Z'),
    heartbeat_at TEXT NOT NULL CHECK (substr(heartbeat_at, -1) = 'Z'),
    expires_at TEXT NOT NULL CHECK (substr(expires_at, -1) = 'Z'),
    CHECK (julianday(expires_at) > julianday(heartbeat_at))
);

CREATE INDEX idx_sessions_state_date ON trading_sessions(state, trading_date);
CREATE INDEX idx_candles_instrument_time ON market_candles(instrument_token, candle_open_at);
CREATE INDEX idx_evaluations_session_time ON scan_evaluations(session_id, candle_b_close_at);
CREATE INDEX idx_signals_session_time ON signals(session_id, opportunity_at);
CREATE INDEX idx_trades_status_date ON paper_trades(status, trading_date);
CREATE INDEX idx_snapshots_trade_role_time ON market_snapshots(trade_id, role, sampled_at);
CREATE INDEX idx_trade_events_trade_sequence ON trade_events(trade_id, sequence);
CREATE INDEX idx_system_events_time_type ON system_events(occurred_at, event_type);
"""

_MIGRATION_1 = (
    _MIGRATION_1_PREFIX
    + "        CAST(strftime('%s', opportunity_at) AS INTEGER)\n"
    + "        - CAST(strftime('%s', candle_b_open_at) AS INTEGER) = 900"
    + _MIGRATION_1_SUFFIX
)

_MIGRATION_2 = """
CREATE TABLE persistence_attempts (
    event_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('EVALUATION', 'SIGNAL')),
    entity_id TEXT NOT NULL,
    original_event_at TEXT NOT NULL CHECK (
        length(original_event_at) = 27 AND substr(original_event_at, 27, 1) = 'Z'
    ),
    attempted_at TEXT NOT NULL CHECK (
        length(attempted_at) = 27 AND substr(attempted_at, 27, 1) = 'Z'
    ),
    attempt_type TEXT NOT NULL CHECK (attempt_type IN ('INITIAL', 'RETRY')),
    outcome TEXT NOT NULL CHECK (outcome IN ('SUCCESS', 'DUPLICATE', 'FAILURE')),
    retry_number INTEGER NOT NULL CHECK (retry_number >= 0),
    error_classification TEXT,
    UNIQUE (entity_type, entity_id, retry_number),
    CHECK (
        (retry_number = 0 AND attempt_type = 'INITIAL')
        OR (retry_number > 0 AND attempt_type = 'RETRY')
    ),
    CHECK (
        (outcome = 'FAILURE' AND error_classification IS NOT NULL
            AND length(trim(error_classification)) > 0)
        OR (outcome != 'FAILURE' AND error_classification IS NULL)
    )
);
CREATE INDEX idx_persistence_attempts_time
    ON persistence_attempts(attempted_at, event_id);
"""

_MIGRATION_3 = """
ALTER TABLE trading_sessions ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'WAITING_FOR_SESSION'
    CHECK (lifecycle_state IN (
        'WAITING_FOR_SESSION', 'CALENDAR_VALIDATION', 'WAITING_FOR_AUTH',
        'SESSION_ARMED', 'SCANNING', 'POSITION_OPEN', 'RECOVERY_REQUIRED',
        'DAY_COMPLETE', 'NO_TRADE', 'DAY_LOCKED', 'ERROR'
    ));

CREATE TABLE mission04_scheduler_tasks (
    task_key TEXT PRIMARY KEY,
    trading_date TEXT NOT NULL,
    task_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'SKIPPED'
    )),
    scheduled_at TEXT NOT NULL CHECK (substr(scheduled_at, -1) = 'Z'),
    last_attempt_at TEXT CHECK (last_attempt_at IS NULL OR substr(last_attempt_at, -1) = 'Z'),
    completed_at TEXT CHECK (completed_at IS NULL OR substr(completed_at, -1) = 'Z'),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    payload_json TEXT NOT NULL
);

CREATE UNIQUE INDEX uq_mission04_task_date_name
    ON mission04_scheduler_tasks(trading_date, task_name);
CREATE INDEX idx_mission04_tasks_status_time
    ON mission04_scheduler_tasks(status, scheduled_at);
"""

_MIGRATION_4 = """
ALTER TABLE mission04_scheduler_tasks ADD COLUMN lease_name TEXT;
ALTER TABLE mission04_scheduler_tasks ADD COLUMN owner_id TEXT;
ALTER TABLE mission04_scheduler_tasks ADD COLUMN fencing_token INTEGER;
ALTER TABLE mission04_scheduler_tasks ADD COLUMN claim_expires_at TEXT
    CHECK (claim_expires_at IS NULL OR substr(claim_expires_at, -1) = 'Z');

CREATE INDEX idx_mission04_task_claim_expiry
    ON mission04_scheduler_tasks(status, claim_expires_at);

UPDATE mission04_scheduler_tasks
SET claim_expires_at = last_attempt_at
WHERE status = 'RUNNING' AND claim_expires_at IS NULL;
"""

_MIGRATION_5 = """
ALTER TABLE worker_leases ADD COLUMN released_at TEXT
    CHECK (released_at IS NULL OR substr(released_at, -1) = 'Z');
"""

_MIGRATION_6 = """
ALTER TABLE system_events ADD COLUMN notification_attempt_count INTEGER NOT NULL
    DEFAULT 0 CHECK (notification_attempt_count >= 0);
ALTER TABLE system_events ADD COLUMN notification_last_attempt_at TEXT
    CHECK (notification_last_attempt_at IS NULL OR substr(notification_last_attempt_at, -1) = 'Z');
ALTER TABLE system_events ADD COLUMN notification_next_attempt_at TEXT
    CHECK (notification_next_attempt_at IS NULL OR substr(notification_next_attempt_at, -1) = 'Z');

UPDATE system_events
SET notification_attempt_count = 1
WHERE notification_state = 'FAILED';
"""

_MIGRATION_7 = """
ALTER TABLE paper_trades ADD COLUMN target_basis TEXT NOT NULL DEFAULT 'FUTURES'
    CHECK (target_basis IN ('FUTURES', 'SPOT'));
ALTER TABLE paper_trades ADD COLUMN spot_entry_price REAL
    CHECK (spot_entry_price IS NULL OR spot_entry_price > 0);
ALTER TABLE market_candles ADD COLUMN api_timestamp TEXT;
"""


class Mission04Database:
    supported_schema_version = CURRENT_SCHEMA_VERSION

    def __init__(
        self,
        path: str | Path = DEFAULT_DATABASE_PATH,
        *,
        busy_timeout_ms: int = 5_000,
    ) -> None:
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms cannot be negative.")
        self.path = Path(path).expanduser().resolve()
        self.busy_timeout_ms = busy_timeout_ms
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            os.chmod(self.path.parent, 0o700)
        self._migrate()

    @contextmanager
    def connection(
        self, *, read_only: bool = False
    ) -> Generator[sqlite3.Connection, None, None]:
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(f"Mission 04 database does not exist: {self.path}")
            uri = self.path.as_uri() + "?mode=ro"
            connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        else:
            connection = sqlite3.connect(
                str(self.path),
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if read_only:
                connection.execute("PRAGMA query_only = ON")
            else:
                connection.execute("PRAGMA synchronous = FULL")
            yield connection
        finally:
            connection.close()
            if not read_only:
                self._secure_storage_permissions()

    def _secure_storage_permissions(self) -> None:
        if os.name != "posix":
            return
        os.chmod(self.path.parent, 0o700)
        for path in (
            self.path,
            Path(f"{self.path}-wal"),
            Path(f"{self.path}-shm"),
        ):
            if path.exists():
                os.chmod(path, 0o600)

    @contextmanager
    def transaction(
        self,
        *,
        read_only: bool = False,
    ) -> Generator[sqlite3.Connection, None, None]:
        with self.connection(read_only=read_only) as connection:
            connection.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()

    def integrity_check(self) -> None:
        with self.connection(read_only=True) as connection:
            integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
            foreign_key_errors = list(connection.execute("PRAGMA foreign_key_check"))
        if integrity != ["ok"] or foreign_key_errors:
            raise DatabaseIntegrityError(
                f"Mission 04 integrity failure: integrity={integrity!r}, "
                f"foreign_key_violations={len(foreign_key_errors)}"
            )

    def schema_version(self) -> int:
        with self.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
            ).fetchone()
        if row is None:
            raise Mission04DatabaseError("Mission 04 schema version is missing.")
        return int(row["version"])

    def backup_to(self, destination: str | Path) -> Path:
        return self.backup_existing(self.path, destination)

    @staticmethod
    def backup_existing(
        source: str | Path,
        destination: str | Path,
    ) -> Path:
        destination_path = Path(destination).expanduser().resolve()
        _copy_database_file(Path(source), destination_path)
        return destination_path

    @classmethod
    def restore_from(
        cls,
        backup_path: str | Path,
        destination: str | Path,
    ) -> Mission04Database:
        destination_path = Path(destination).expanduser().resolve()
        _copy_database_file(Path(backup_path), destination_path)
        return cls(destination_path)

    def _migrate(self) -> None:
        try:
            with self.connection() as connection:
                mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise Mission04DatabaseError(
                        f"SQLite did not enable WAL mode (reported {mode!r})."
                    )
                connection.execute("PRAGMA synchronous = FULL")
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS schema_version "
                        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL "
                        "CHECK (substr(applied_at, -1) = 'Z'))"
                    )
                    row = connection.execute(
                        "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
                    ).fetchone()
                    version = int(row["version"]) if row else 0
                    if version > self.supported_schema_version:
                        raise UnsupportedSchemaVersionError(
                            f"Database schema {version} is newer than supported "
                            f"schema {self.supported_schema_version}."
                        )
                    if version == 0:
                        self._apply_migration_1(connection)
                        version = 1
                    if version == 1:
                        self._apply_migration_2(connection)
                        version = 2
                    if version == 2:
                        self._apply_migration_3(connection)
                        version = 3
                    if version == 3:
                        self._apply_migration_4(connection)
                        version = 4
                    if version == 4:
                        self._apply_migration_5(connection)
                        version = 5
                    if version == 5:
                        self._apply_migration_6(connection)
                        version = 6
                    if version == 6:
                        self._apply_migration_7(connection)
                        version = 7
                    if version == 7 and self.supported_schema_version >= 8:
                        self._apply_migration_8(connection)
                        version = 8
                    if version == 8 and self.supported_schema_version >= 9:
                        self._apply_migration_9(connection)
                        version = 9
                    if version == 9 and self.supported_schema_version >= 10:
                        self._apply_migration_10(connection)
                    if connection.execute("PRAGMA foreign_key_check").fetchone():
                        raise DatabaseIntegrityError(
                            "Database migration produced foreign-key violations."
                        )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        except sqlite3.Error as exc:
            raise Mission04DatabaseError(
                f"Could not initialize Mission 04 database ({type(exc).__name__})."
            ) from exc

    @staticmethod
    def _apply_migration_1(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_1.split(";"):
            if statement.strip():
                connection.execute(statement)
        applied_at = _migration_timestamp()
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (1, applied_at),
        )

    @staticmethod
    def _apply_migration_2(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_2.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            """
            CREATE TRIGGER persistence_attempts_no_update
            BEFORE UPDATE ON persistence_attempts
            BEGIN
                SELECT RAISE(ABORT, 'persistence attempts are append-only');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER persistence_attempts_no_delete
            BEFORE DELETE ON persistence_attempts
            BEGIN
                SELECT RAISE(ABORT, 'persistence attempts are append-only');
            END
            """
        )
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (2, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_3(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_3.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (3, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_4(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_4.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (4, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_5(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_5.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (5, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_6(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_6.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (6, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_7(connection: sqlite3.Connection) -> None:
        for statement in _MIGRATION_7.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (7, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_8(connection: sqlite3.Connection) -> None:
        for table in ("signals", "paper_trades"):
            schema = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()["sql"]
            indexes = [
                row["sql"]
                for row in connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' "
                    "AND tbl_name = ? AND sql IS NOT NULL",
                    (table,),
                )
            ]
            if table == "signals":
                old = "- CAST(strftime('%s', candle_b_open_at) AS INTEGER) = 900"
                new = (
                    "- CAST(strftime('%s', candle_b_open_at) AS INTEGER) = 900"
                    " OR (strategy_version = 'mission04-intrabar-v1' AND "
                    "CAST(strftime('%s', opportunity_at) AS INTEGER) - "
                    "CAST(strftime('%s', candle_b_open_at) AS INTEGER) >= 0 AND "
                    "CAST(strftime('%s', opportunity_at) AS INTEGER) - "
                    "CAST(strftime('%s', candle_b_open_at) AS INTEGER) < 900)"
                )
                if old not in schema:
                    raise Mission04DatabaseError("Unexpected Mission 04 signal schema.")
                schema = schema.replace(old, new, 1)
            else:
                for column in ("session_id", "trading_date"):
                    old = f"{column} TEXT NOT NULL UNIQUE"
                    if old not in schema:
                        raise Mission04DatabaseError("Unexpected Mission 04 trade schema.")
                    schema = schema.replace(old, f"{column} TEXT NOT NULL", 1)
            schema = schema.replace(f"CREATE TABLE {table} (", f"CREATE TABLE {table}_new (", 1)
            connection.execute(schema)
            connection.execute(f"INSERT INTO {table}_new SELECT * FROM {table}")
            connection.execute(f"DROP TABLE {table}")
            connection.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
            for statement in indexes:
                connection.execute(statement)
        connection.execute(
            "CREATE UNIQUE INDEX uq_mission04_open_trade ON paper_trades(trading_date) "
            "WHERE status IN ('OPEN', 'RECOVERY_REQUIRED')"
        )
        connection.execute(
            """
            CREATE TRIGGER mission04_trade_limit
            BEFORE INSERT ON paper_trades
            WHEN (SELECT COUNT(*) FROM paper_trades
                  WHERE trading_date = NEW.trading_date) >= 2
            BEGIN
                SELECT RAISE(ABORT, 'Mission 04 permits at most two trades per day');
            END
            """
        )
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise DatabaseIntegrityError("Mission 04 migration broke foreign-key references.")
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (8, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_9(connection: sqlite3.Connection) -> None:
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'paper_trades'"
        ).fetchone()["sql"]
        old = "quantity > 0 AND quantity = lot_size"
        if old not in schema:
            raise Mission04DatabaseError("Unexpected Mission 04 trade quantity schema.")
        objects = [
            row["sql"] for row in connection.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = 'paper_trades' "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            )
        ]
        schema = schema.replace(old, "quantity IN (lot_size, 2 * lot_size)", 1)
        if 'CREATE TABLE "paper_trades" (' in schema:
            schema = schema.replace(
                'CREATE TABLE "paper_trades" (', "CREATE TABLE paper_trades_new (", 1
            )
        elif "CREATE TABLE paper_trades (" in schema:
            schema = schema.replace(
                "CREATE TABLE paper_trades (", "CREATE TABLE paper_trades_new (", 1
            )
        else:
            raise Mission04DatabaseError("Unexpected Mission 04 trade table definition.")
        connection.execute(schema)
        connection.execute("INSERT INTO paper_trades_new SELECT * FROM paper_trades")
        connection.execute("DROP TABLE paper_trades")
        connection.execute("ALTER TABLE paper_trades_new RENAME TO paper_trades")
        for statement in objects:
            connection.execute(statement)
        connection.execute(
            """
            CREATE TABLE mission04_lot_exits (
                trade_id TEXT NOT NULL REFERENCES paper_trades(trade_id),
                lot_number INTEGER NOT NULL CHECK (lot_number IN (1, 2)),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                exit_price REAL NOT NULL CHECK (exit_price > 0),
                exit_at TEXT NOT NULL CHECK (substr(exit_at, -1) = 'Z'),
                reason TEXT NOT NULL CHECK (reason IN (
                    'TARGET_50', 'TARGET_100', 'TRAILING_50', 'STOP_LOSS', 'SQUARE_OFF'
                )),
                spot_price REAL CHECK (spot_price IS NULL OR spot_price > 0),
                PRIMARY KEY (trade_id, lot_number)
            )
            """
        )
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (9, _migration_timestamp()),
        )

    @staticmethod
    def _apply_migration_10(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE mission04_lot_exits_new (
                trade_id TEXT NOT NULL REFERENCES paper_trades(trade_id),
                lot_number INTEGER NOT NULL CHECK (lot_number IN (1, 2)),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                exit_price REAL NOT NULL CHECK (exit_price > 0),
                exit_at TEXT NOT NULL CHECK (substr(exit_at, -1) = 'Z'),
                reason TEXT NOT NULL CHECK (reason IN (
                    'TARGET_50', 'TARGET_100', 'TRAILING_50', 'TRAILING_30',
                    'STOP_LOSS', 'SQUARE_OFF'
                )),
                spot_price REAL CHECK (spot_price IS NULL OR spot_price > 0),
                PRIMARY KEY (trade_id, lot_number)
            )
            """
        )
        connection.execute("INSERT INTO mission04_lot_exits_new SELECT * FROM mission04_lot_exits")
        connection.execute("DROP TABLE mission04_lot_exits")
        connection.execute("ALTER TABLE mission04_lot_exits_new RENAME TO mission04_lot_exits")
        connection.execute(
            """
            CREATE TABLE mission04_trailing_peaks (
                trade_id TEXT PRIMARY KEY REFERENCES paper_trades(trade_id),
                spot_price REAL NOT NULL CHECK (spot_price > 0),
                observed_at TEXT NOT NULL CHECK (substr(observed_at, -1) = 'Z')
            )
            """
        )
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (10, _migration_timestamp()),
        )


def _copy_database_file(source: Path, destination: Path) -> None:
    source_path = source.expanduser().resolve()
    destination_path = destination.expanduser().resolve()
    if source_path == destination_path:
        raise ValueError("Database source and destination must be different files.")
    if not source_path.is_file():
        raise FileNotFoundError(f"Mission 04 database does not exist: {source_path}")
    if destination_path.exists():
        raise FileExistsError(f"Mission 04 destination already exists: {destination_path}")

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination_path.name}.",
        suffix=".tmp",
        dir=destination_path.parent,
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        source_uri = source_path.as_uri() + "?mode=ro"
        source_connection = sqlite3.connect(
            source_uri,
            uri=True,
            timeout=5,
            isolation_level=None,
        )
        destination_connection = sqlite3.connect(
            str(temporary_path),
            timeout=5,
            isolation_level=None,
        )
        try:
            source_connection.backup(destination_connection)
            journal_mode = destination_connection.execute(
                "PRAGMA journal_mode = DELETE"
            ).fetchone()[0]
            if str(journal_mode).lower() != "delete":
                raise Mission04DatabaseError(
                    "SQLite backup could not be made self-contained."
                )
        finally:
            destination_connection.close()
            source_connection.close()

        _validate_database_file(temporary_path)
        os.link(temporary_path, destination_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _validate_database_file(path: Path) -> int:
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=5,
        isolation_level=None,
    )
    try:
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        foreign_key_errors = list(connection.execute("PRAGMA foreign_key_check"))
        if integrity != ["ok"] or foreign_key_errors:
            raise DatabaseIntegrityError(
                f"Mission 04 integrity failure: integrity={integrity!r}, "
                f"foreign_key_violations={len(foreign_key_errors)}"
            )
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "schema_version" not in tables:
            raise Mission04DatabaseError("Mission 04 database schema version is missing.")
        row = connection.execute(
            "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise Mission04DatabaseError("Mission 04 database schema version is missing.")
        version = int(row[0])
        if version > CURRENT_SCHEMA_VERSION:
            raise UnsupportedSchemaVersionError(
                f"Database schema {version} is newer than supported "
                f"schema {CURRENT_SCHEMA_VERSION}."
            )
        return version
    finally:
        connection.close()


def _migration_timestamp() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )
