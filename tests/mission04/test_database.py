import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from datetime import timedelta

import pytest

from app.mission04.database import (
    CURRENT_SCHEMA_VERSION,
    Mission04Database,
    UnsupportedSchemaVersionError,
)
from app.mission04.models import (
    SessionState,
    model_to_dict,
    safe_json_dumps,
)
from app.mission04.repository import (
    DuplicateTradingDateError,
)

from tests.mission04.conftest import (
    BASE, TRADING_DATE, arm_session, make_entry_event, make_entry_snapshot,
    make_evaluation, make_session, make_signal, make_trade,
)


def test_schema_creation_migration_and_reopen_is_idempotent(tmp_path):
    path = tmp_path / "mission04.sqlite3"
    first = Mission04Database(path)
    assert first.schema_version() == CURRENT_SCHEMA_VERSION
    first.integrity_check()

    second = Mission04Database(path)
    assert second.schema_version() == CURRENT_SCHEMA_VERSION
    second.integrity_check()

    with second.connection(read_only=True) as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {
        "schema_version",
        "trading_sessions",
        "market_candles",
        "scan_evaluations",
        "signals",
        "paper_trades",
        "market_snapshots",
        "trade_events",
        "system_events",
        "worker_leases",
    }.issubset(tables)


def test_v7_migration_preserves_populated_trade_and_references(tmp_path):
    class LegacyDatabase(Mission04Database):
        supported_schema_version = 8

        @staticmethod
        def _apply_migration_8(connection):
            connection.execute(
                "INSERT INTO schema_version VALUES (8, '2026-12-20T00:00:00Z')"
            )

    from app.mission04.repository import Mission04Repository

    path = tmp_path / "populated.sqlite3"
    legacy = LegacyDatabase(path)
    repo = Mission04Repository(legacy, clock=lambda: BASE)
    arm_session(repo)
    repo.persist_evaluation(make_evaluation())
    repo.persist_signal(make_signal())
    trade = make_trade()
    lease = repo.acquire_worker_lease("test-owner", lease_duration=timedelta(hours=1))
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    with legacy.transaction() as connection:
        connection.execute("DELETE FROM schema_version WHERE version = 8")

    migrated = Mission04Database(path)
    migrated.integrity_check()
    with migrated.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0] == 1


def test_v8_migration_preserves_existing_trade_and_audit(tmp_path):
    class Version8Database(Mission04Database):
        supported_schema_version = 8

    from app.mission04.repository import Mission04Repository

    path = tmp_path / "version8.sqlite3"
    legacy = Version8Database(path)
    repo = Mission04Repository(legacy, clock=lambda: BASE)
    arm_session(repo)
    repo.persist_evaluation(make_evaluation())
    repo.persist_signal(make_signal())
    trade = make_trade()
    lease = repo.acquire_worker_lease("test-owner", lease_duration=timedelta(hours=1))
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    migrated = Mission04Database(path)
    migrated.integrity_check()
    migrated_repo = Mission04Repository(migrated, clock=lambda: BASE)
    assert migrated_repo.get_trade(trade.trade_id) == trade
    assert len(migrated_repo.trade_events(trade.trade_id)) == 1
    assert migrated_repo.lot_exits(trade.trade_id) == ()


def test_v9_migration_preserves_historical_trailing_exits(tmp_path):
    class Version9Database(Mission04Database):
        supported_schema_version = 9

    from app.mission04.repository import Mission04Repository

    path = tmp_path / "version9.sqlite3"
    legacy = Version9Database(path)
    repo = Mission04Repository(legacy, clock=lambda: BASE)
    arm_session(repo)
    repo.persist_evaluation(make_evaluation())
    repo.persist_signal(make_signal())
    trade = make_trade()
    lease = repo.acquire_worker_lease("test-owner", lease_duration=timedelta(hours=1))
    repo.record_paper_entry(
        trade, entry_event=make_entry_event(trade),
        entry_snapshot=make_entry_snapshot(trade), lease=lease,
    )
    with legacy.transaction() as connection:
        connection.executemany(
            "INSERT INTO mission04_lot_exits VALUES (?, ?, ?, 150, "
            "'2026-12-20T08:30:00Z', ?, 25000)",
            [
                (trade.trade_id, 1, trade.contract.lot_size, "TARGET_50"),
                (trade.trade_id, 2, trade.contract.lot_size, "TRAILING_50"),
            ],
        )
    migrated = Mission04Database(path)
    migrated.integrity_check()
    migrated_repo = Mission04Repository(migrated, clock=lambda: BASE)
    assert migrated_repo.get_trade(trade.trade_id) == trade
    assert [item.reason for item in migrated_repo.lot_exits(trade.trade_id)] == [
        "TARGET_50", "TRAILING_50"
    ]
    assert migrated_repo.trailing_peak(trade.trade_id) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes are required")
def test_database_and_sqlite_sidecars_use_private_permissions(tmp_path):
    database = Mission04Database(tmp_path / "mission04" / "mission04.sqlite3")

    with database.transaction() as connection:
        connection.execute("CREATE TABLE permission_probe (value TEXT NOT NULL)")

    assert database.path.parent.stat().st_mode & 0o777 == 0o700
    assert database.path.stat().st_mode & 0o777 == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{database.path}{suffix}")
        if sidecar.exists():
            assert sidecar.stat().st_mode & 0o777 == 0o600


def test_schema_v4_migration_adds_durable_worker_lease_release_marker(tmp_path):
    path = tmp_path / "mission04-v4.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for version in range(1, 5):
        getattr(Mission04Database, f"_apply_migration_{version}")(connection)
    connection.execute(
        """
        INSERT INTO worker_leases
        VALUES ('mission04', 'prior-owner', 7, '2026-12-16T00:00:00Z',
                '2026-12-16T00:01:00Z', '2026-12-16T00:06:00Z')
        """
    )
    connection.commit()
    connection.close()

    database = Mission04Database(path)

    assert database.schema_version() == CURRENT_SCHEMA_VERSION
    with database.connection(read_only=True) as migrated:
        lease = migrated.execute(
            "SELECT owner_id, fencing_token, released_at "
            "FROM worker_leases WHERE lease_name = 'mission04'"
        ).fetchone()
    assert lease["owner_id"] == "prior-owner"
    assert lease["fencing_token"] == 7
    assert lease["released_at"] is None


def test_schema_v5_migration_adds_retry_state_for_failed_recovery_alerts(tmp_path):
    path = tmp_path / "mission04-v5.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for version in range(1, 6):
        getattr(Mission04Database, f"_apply_migration_{version}")(connection)
    connection.execute(
        "INSERT INTO system_events "
        "(event_id, idempotency_key, event_type, severity, occurred_at, payload_json, notification_state) "
        "VALUES ('failed-recovery', 'failed-recovery', 'RECOVERY_REQUIRED', 'ERROR', "
        "'2026-12-16T00:00:00Z', '{}', 'FAILED')"
    )
    connection.commit()
    connection.close()

    database = Mission04Database(path)

    assert database.schema_version() == CURRENT_SCHEMA_VERSION
    with database.connection(read_only=True) as migrated:
        event = migrated.execute(
            """
            SELECT notification_attempt_count, notification_last_attempt_at,
                notification_next_attempt_at
            FROM system_events WHERE event_id = 'failed-recovery'
            """
        ).fetchone()
    assert event["notification_attempt_count"] == 1
    assert event["notification_last_attempt_at"] is None
    assert event["notification_next_attempt_at"] is None


def test_online_backup_restore_preserves_committed_database_state(tmp_path):
    source = Mission04Database(tmp_path / "source.sqlite3")
    with source.transaction() as connection:
        connection.execute("CREATE TABLE backup_probe (value TEXT NOT NULL)")
        connection.execute("INSERT INTO backup_probe(value) VALUES ('before-backup')")

    backup_path = source.backup_to(tmp_path / "backups" / "mission04.sqlite3")

    with source.transaction() as connection:
        connection.execute(
            "INSERT INTO backup_probe(value) VALUES ('after-backup')"
        )
    restored = Mission04Database.restore_from(
        backup_path,
        tmp_path / "restored" / "mission04.sqlite3",
    )
    restored.integrity_check()

    with restored.connection(read_only=True) as connection:
        values = [
            row[0]
            for row in connection.execute(
                "SELECT value FROM backup_probe ORDER BY rowid"
            )
        ]

    assert values == ["before-backup"]
    assert restored.schema_version() == source.schema_version()


def test_backup_and_restore_never_overwrite_existing_files(tmp_path):
    database = Mission04Database(tmp_path / "mission04.sqlite3")
    backup = database.backup_to(tmp_path / "backup.sqlite3")

    with pytest.raises(FileExistsError):
        database.backup_to(backup)
    with pytest.raises(ValueError):
        database.backup_to(database.path)
    with pytest.raises(FileExistsError):
        Mission04Database.restore_from(backup, database.path)


def test_unknown_future_schema_is_rejected_without_downgrade(tmp_path):
    path = tmp_path / "future.sqlite3"
    database = Mission04Database(path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
            (CURRENT_SCHEMA_VERSION + 1, "2026-12-15T00:00:00.000000Z"),
        )

    with pytest.raises(UnsupportedSchemaVersionError):
        Mission04Database(path)


def test_session_trading_date_is_unique(repo):
    repo.create_session(make_session())
    with pytest.raises(DuplicateTradingDateError):
        repo.create_session(make_session(session_id="session-duplicate"))


def test_foreign_keys_and_database_constraints_are_enabled(db, repo):
    repo.create_session(make_session())
    with db.connection() as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO scan_evaluations (
                    evaluation_id, session_id, candle_b_close_at, strategy_version,
                    result, evaluation_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "orphan-eval",
                    "not-a-session",
                    "2026-12-15T04:15:00.000000Z",
                    "dwma10-v1",
                    "NO_SIGNAL",
                    "{}",
                    "2026-12-15T04:15:00.000000Z",
                ),
            )

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO market_candles (
                    candle_id, instrument_role, instrument_token, interval,
                    candle_open_at, open, high, low, close, volume, source,
                    received_at, payload_hash
                ) VALUES (?, 'FUTURES', 123, '15minute', ?, 100, 103, 98, 101, 1, 'test', ?, 'x')
                """,
                (
                    "wrong-role",
                    "2026-12-15T04:00:00.000000Z",
                    "2026-12-15T04:15:00.000000Z",
                ),
            )


def test_trade_schema_allows_reversal_but_keeps_open_trade_and_lot_constraints(db):
    with db.connection(read_only=True) as connection:
        indexes = connection.execute("PRAGMA index_list(paper_trades)").fetchall()
        unique_columns = []
        for index in indexes:
            if index["unique"]:
                columns = connection.execute(
                    f"PRAGMA index_info({index['name']})"
                ).fetchall()
                unique_columns.append(tuple(item["name"] for item in columns))
        assert ("trading_date",) in unique_columns
        assert ("signal_id",) in unique_columns
        assert ("session_id",) not in unique_columns

        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'paper_trades'"
        ).fetchone()["sql"]
        assert "quantity IN (lot_size, 2 * lot_size)" in table_sql
        assert "lot_size INTEGER NOT NULL CHECK (lot_size > 0)" in table_sql


def test_wal_read_only_reader_and_writer_snapshot_behavior(db):
    assert sqlite3.sqlite_version_info >= (3, 22, 0)
    writer_context = db.connection()
    writer = writer_context.__enter__()
    reader_context = None
    try:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """
            INSERT INTO system_events (
                event_id, session_id, idempotency_key, event_type, severity,
                occurred_at, payload_json
            ) VALUES ('wal-event', NULL, 'wal-key', 'TEST', 'INFO', ?, '{}')
            """,
            ("2026-12-15T04:00:00.000000Z",),
        )
        assert Path(str(db.path) + "-wal").exists()
        assert Path(str(db.path) + "-shm").exists()

        reader_context = db.connection(read_only=True)
        reader = reader_context.__enter__()
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 0

        with pytest.raises(sqlite3.OperationalError):
            reader.execute(
                """
                INSERT INTO system_events (
                    event_id, session_id, idempotency_key, event_type, severity,
                    occurred_at, payload_json
                ) VALUES ('blocked', NULL, 'blocked', 'TEST', 'INFO', ?, '{}')
                """,
                ("2026-12-15T04:00:01.000000Z",),
            )

        writer.commit()
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 0
        reader.commit()
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 1
    finally:
        if reader_context is not None:
            reader_context.__exit__(None, None, None)
        writer_context.__exit__(None, None, None)

    with db.connection(read_only=True) as reader:
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 1
    db.integrity_check()


def test_read_only_reader_sees_committed_state_while_writer_is_uncommitted(db, repo):
    repo.create_session(make_session())
    writer_context = db.connection()
    writer = writer_context.__enter__()
    reader_context = None
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """
            INSERT INTO system_events (
                event_id, session_id, idempotency_key, event_type, severity,
                occurred_at, payload_json
            ) VALUES ('pending-event', NULL, 'pending-key', 'TEST', 'INFO', ?, '{}')
            """,
            ("2026-12-15T04:00:00.000000Z",),
        )
        reader_context = db.connection(read_only=True)
        reader = reader_context.__enter__()
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM trading_sessions").fetchone()[0] == 1
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 0
        writer.commit()
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 0
        reader.commit()
        assert reader.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 1
    finally:
        if reader_context is not None:
            reader_context.__exit__(None, None, None)
        writer_context.__exit__(None, None, None)


def test_abrupt_process_termination_reopens_wal_database_and_passes_integrity(tmp_path):
    path = tmp_path / "crash-recovery.sqlite3"
    root = Path(__file__).resolve().parents[2]
    script = """
import os
import sys
from app.mission04.database import Mission04Database
path = sys.argv[1]
db = Mission04Database(path)
with db.transaction() as connection:
    connection.execute(
        "INSERT INTO system_events (event_id, session_id, idempotency_key, event_type, severity, occurred_at, payload_json) "
        "VALUES ('committed-before-exit', NULL, 'committed-before-exit', 'TEST', 'INFO', '2026-12-15T04:00:00.000000Z', '{}')"
    )
os._exit(0)
"""
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(root)
    result = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    reopened = Mission04Database(path)
    reopened.integrity_check()
    with reopened.connection(read_only=True) as connection:
        row = connection.execute(
            "SELECT idempotency_key FROM system_events WHERE event_id = ?",
            ("committed-before-exit",),
        ).fetchone()
    assert row["idempotency_key"] == "committed-before-exit"


def test_serialized_models_exclude_credentials_and_reject_secret_payloads():
    session = make_session()
    serialized = model_to_dict(session)
    assert "auth_baseline_at" in serialized
    assert not any("secret" in key.lower() or "access_token" in key.lower() for key in serialized)
    assert safe_json_dumps({"instrument_token": 123}) == '{"instrument_token":123}'
    with pytest.raises(ValueError):
        safe_json_dumps({"nested": {"kite_access_token": "must-not-persist"}})


@pytest.mark.parametrize("value", [
    {"float": float("nan")},
    {"api_secret": "not-allowed"},
])
def test_json_payload_rejects_nonfinite_or_sensitive_values(value):
    with pytest.raises((TypeError, ValueError)):
        safe_json_dumps(value)


def test_timestamp_models_reject_naive_datetimes():
    with pytest.raises(ValueError):
        make_session().__class__(
            session_id="bad",
            trading_date=TRADING_DATE,
            state=SessionState.CALENDAR_CHECK,
            calendar_version=None,
            auth_epoch=None,
            auth_baseline_at=None,
            last_entry_candle_close_at=None,
            strategy_version="dwma10-v1",
            started_at=None,
            finished_at=None,
            reason=None,
            version=0,
            created_at=BASE.replace(tzinfo=None),
            updated_at=BASE,
        )
