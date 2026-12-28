from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import math
import sqlite3
from typing import Any, Callable, Mapping
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from app.mission04.database import Mission04Database, Mission04DatabaseError
from app.mission04.models import (
    DashboardReadModel,
    Direction,
    EventSeverity,
    ExitReason,
    MarketRole,
    MarketSnapshot,
    Mission04LifecycleState,
    SchedulerTask,
    SchedulerTaskStatus,
    PaperExitCommand,
    PaperTrade,
    PersistenceAttempt,
    PersistenceAttemptOutcome,
    PersistenceAttemptType,
    PersistenceAuditSummary,
    PersistenceEntityType,
    PersistenceErrorClass,
    PersistenceFailureDiagnostic,
    ScanEvaluation,
    SelectedFuturesContract,
    SessionState,
    Signal,
    SpotCandle,
    SystemEvent,
    TradeEvent,
    TradeEventType,
    TradeHistoryPage,
    TradeState,
    TradingSession,
    WorkerLease,
    require_aware,
    json_load_object,
    parse_utc,
    safe_json_dumps,
    utc_iso,
)


class RepositoryError(RuntimeError):
    pass


class DuplicateTradingDateError(RepositoryError):
    pass


class DuplicateTradeError(RepositoryError):
    pass


class IdempotencyConflictError(RepositoryError):
    pass


class CandleConflictError(RepositoryError):
    pass


class ConcurrentUpdateError(RepositoryError):
    pass


class InvalidStateTransitionError(RepositoryError):
    pass


class LeaseUnavailableError(RepositoryError):
    pass


class StaleWorkerLeaseError(RepositoryError):
    pass


class TradeNotOpenError(RepositoryError):
    pass


class PersistenceAttemptError(RepositoryError):
    def __init__(
        self,
        message: str,
        diagnostic: PersistenceFailureDiagnostic,
        *,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic
        self.cause = cause


@dataclass(frozen=True)
class ReversalEntry:
    trade: PaperTrade
    event: TradeEvent
    snapshot: MarketSnapshot


@dataclass(frozen=True)
class LotExit:
    lot_number: int
    quantity: int
    exit_price: float
    exit_at: datetime
    reason: str
    spot_price: float | None


@dataclass(frozen=True)
class TrailingPeak:
    spot_price: float
    observed_at: datetime


_SESSION_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    SessionState.CALENDAR_CHECK: frozenset(
        {SessionState.WAITING_AUTH, SessionState.BLOCKED, SessionState.RECOVERY_REQUIRED}
    ),
    SessionState.WAITING_AUTH: frozenset(
        {SessionState.ARMED, SessionState.NO_TRADE, SessionState.BLOCKED, SessionState.RECOVERY_REQUIRED}
    ),
    SessionState.ARMED: frozenset(
        {SessionState.SCANNING, SessionState.NO_TRADE, SessionState.BLOCKED, SessionState.RECOVERY_REQUIRED}
    ),
    SessionState.SCANNING: frozenset(
        {
            SessionState.ARMED,
            SessionState.POSITION_OPEN,
            SessionState.NO_TRADE,
            SessionState.BLOCKED,
            SessionState.RECOVERY_REQUIRED,
        }
    ),
    SessionState.POSITION_OPEN: frozenset(
        {SessionState.DAY_COMPLETE, SessionState.RECOVERY_REQUIRED}
    ),
    SessionState.RECOVERY_REQUIRED: frozenset(
        {SessionState.POSITION_OPEN, SessionState.DAY_COMPLETE, SessionState.BLOCKED}
    ),
    SessionState.NO_TRADE: frozenset({SessionState.DAY_COMPLETE}),
    SessionState.BLOCKED: frozenset(),
    SessionState.DAY_COMPLETE: frozenset(),
}

_EXIT_PRIORITY = {
    ExitReason.SQUARE_OFF: 0,
    ExitReason.STOP_LOSS: 1,
    ExitReason.TARGET: 2,
}
_EXIT_STATE = {
    ExitReason.SQUARE_OFF: TradeState.CLOSED_SQUARE_OFF,
    ExitReason.STOP_LOSS: TradeState.CLOSED_STOP_LOSS,
    ExitReason.TARGET: TradeState.CLOSED_TARGET,
}


class Mission04Repository:
    worker_lease_name = "mission04"

    def __init__(
        self,
        database: Mission04Database,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self.database = database
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def create_session(self, session: TradingSession) -> TradingSession:
        if session.state is not SessionState.CALENDAR_CHECK:
            raise InvalidStateTransitionError("A new session must start in CALENDAR_CHECK.")
        values = (
            session.session_id,
            session.trading_date.isoformat(),
            session.state.value,
            session.calendar_version,
            session.auth_epoch,
            _optional_timestamp(session.auth_baseline_at),
            _optional_timestamp(session.last_entry_candle_close_at),
            session.strategy_version,
            _optional_timestamp(session.started_at),
            _optional_timestamp(session.finished_at),
            session.reason,
            session.version,
            utc_iso(session.created_at),
            utc_iso(session.updated_at),
            session.lifecycle_state.value,
        )
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO trading_sessions (
                        session_id, trading_date, state, calendar_version, auth_epoch,
                        auth_baseline_at, last_entry_candle_close_at, strategy_version,
                        started_at, finished_at, reason, version, created_at, updated_at,
                        lifecycle_state
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
        except sqlite3.IntegrityError as exc:
            if self.get_session_by_date(session.trading_date) is not None:
                raise DuplicateTradingDateError(
                    f"A Mission 04 session already exists for {session.trading_date}."
                ) from exc
            raise
        return session

    def get_session(self, session_id: str) -> TradingSession | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _session_from_row(row) if row is not None else None

    def get_session_by_date(self, trading_date: date) -> TradingSession | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM trading_sessions WHERE trading_date = ?",
                (trading_date.isoformat(),),
            ).fetchone()
        return _session_from_row(row) if row is not None else None

    def update_session_state(
        self,
        session_id: str,
        *,
        expected_version: int,
        new_state: SessionState,
        updated_at: datetime,
        reason: str | None = None,
        calendar_version: str | None = None,
        auth_epoch: str | None = None,
        auth_baseline_at: datetime | None = None,
        last_entry_candle_close_at: datetime | None = None,
        finished_at: datetime | None = None,
        lease: WorkerLease | None = None,
    ) -> TradingSession:
        if not isinstance(new_state, SessionState):
            raise TypeError("new_state must be a SessionState.")
        if expected_version < 0:
            raise ValueError("expected_version cannot be negative.")
        now_text = utc_iso(updated_at)
        with self.database.transaction() as connection:
            if lease is not None:
                self._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown Mission 04 session: {session_id}")
            old_state = SessionState(row["state"])
            if new_state not in _SESSION_TRANSITIONS[old_state]:
                raise InvalidStateTransitionError(
                    f"Session transition {old_state.value} -> {new_state.value} is not allowed."
                )
            if int(row["version"]) != expected_version:
                raise ConcurrentUpdateError("Trading session version has changed.")
            if auth_baseline_at is not None:
                baseline_text = utc_iso(auth_baseline_at)
            else:
                baseline_text = row["auth_baseline_at"]
            if last_entry_candle_close_at is not None:
                cursor_text = utc_iso(last_entry_candle_close_at)
            else:
                cursor_text = row["last_entry_candle_close_at"]
            started_at = row["started_at"] or (
                now_text if new_state is not SessionState.CALENDAR_CHECK else None
            )
            finished_text = utc_iso(finished_at) if finished_at is not None else row["finished_at"]
            cursor = connection.execute(
                """
                UPDATE trading_sessions
                SET state = ?, reason = ?, calendar_version = COALESCE(?, calendar_version),
                    auth_epoch = COALESCE(?, auth_epoch), auth_baseline_at = ?,
                    last_entry_candle_close_at = ?, started_at = ?, finished_at = ?,
                    version = version + 1, updated_at = ?
                WHERE session_id = ? AND version = ?
                """,
                (
                    new_state.value,
                    reason,
                    calendar_version,
                    auth_epoch,
                    baseline_text,
                    cursor_text,
                    started_at,
                    finished_text,
                    now_text,
                    session_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError("Trading session compare-and-set failed.")
            updated = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _session_from_row(updated)

    def update_lifecycle_state(
        self,
        session_id: str,
        *,
        expected_version: int,
        lifecycle_state: Mission04LifecycleState,
        updated_at: datetime,
        reason: str | None = None,
        lease: WorkerLease,
    ) -> TradingSession:
        if not isinstance(lifecycle_state, Mission04LifecycleState):
            raise TypeError("lifecycle_state must be a Mission04LifecycleState.")
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown Mission 04 session: {session_id}")
            if int(row["version"]) != expected_version:
                raise ConcurrentUpdateError("Trading session version has changed.")
            updated = connection.execute(
                """
                UPDATE trading_sessions
                SET lifecycle_state = ?, reason = ?, version = version + 1, updated_at = ?
                WHERE session_id = ? AND version = ?
                """,
                (
                    lifecycle_state.value,
                    reason,
                    utc_iso(updated_at),
                    session_id,
                    expected_version,
                ),
            )
            if updated.rowcount != 1:
                raise ConcurrentUpdateError("Lifecycle compare-and-set failed.")
            current = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _session_from_row(current)

    def refresh_authentication_baseline(
        self,
        session_id: str,
        *,
        auth_epoch: str,
        auth_baseline_at: datetime,
        updated_at: datetime,
        lease: WorkerLease,
    ) -> TradingSession:
        if not auth_epoch.strip():
            raise ValueError("auth_epoch is required.")
        baseline_text = utc_iso(auth_baseline_at)
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown Mission 04 session: {session_id}")
            if SessionState(row["state"]) not in (
                SessionState.POSITION_OPEN,
                SessionState.RECOVERY_REQUIRED,
            ):
                raise InvalidStateTransitionError(
                    "Authentication revalidation for an open trade requires a position session."
                )
            updated = connection.execute(
                """
                UPDATE trading_sessions
                SET auth_epoch = ?, auth_baseline_at = ?, version = version + 1,
                    updated_at = ?
                WHERE session_id = ? AND version = ?
                """,
                (
                    auth_epoch,
                    baseline_text,
                    utc_iso(updated_at),
                    session_id,
                    int(row["version"]),
                ),
            )
            if updated.rowcount != 1:
                raise ConcurrentUpdateError("Authentication baseline update lost its version.")
            current = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _session_from_row(current)

    def claim_scheduler_task(
        self,
        *,
        trading_date: date,
        task_name: str,
        scheduled_at: datetime,
        payload: Mapping[str, Any] | None = None,
        max_attempts: int = 5,
        retry_base_delay: timedelta = timedelta(seconds=30),
        retry_max_delay: timedelta = timedelta(minutes=5),
        lease: WorkerLease,
    ) -> tuple[SchedulerTask, bool]:
        if not task_name.strip():
            raise ValueError("task_name is required.")
        require_aware(scheduled_at, "scheduled_at")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive.")
        if retry_base_delay <= timedelta(0) or retry_max_delay < retry_base_delay:
            raise ValueError("Retry delays must be positive and retry_max_delay >= retry_base_delay.")
        payload = payload or {}
        task_key = str(uuid5(NAMESPACE_URL, f"mission04:scheduler:{trading_date}:{task_name}"))
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            if lease.expires_at <= scheduled_at:
                raise StaleWorkerLeaseError(
                    "Worker lease expires before the scheduled task attempt."
                )
            row = connection.execute(
                "SELECT * FROM mission04_scheduler_tasks WHERE trading_date = ? AND task_name = ?",
                (trading_date.isoformat(), task_name),
            ).fetchone()
            if row is not None:
                if row["status"] in ("SUCCEEDED", "SKIPPED"):
                    return _scheduler_task_from_row(row), False
                if row["status"] == "FAILED":
                    attempts = int(row["attempt_count"])
                    if attempts >= max_attempts:
                        return _scheduler_task_from_row(row), False
                    delay = min(
                        retry_base_delay * (2 ** max(0, attempts - 1)),
                        retry_max_delay,
                    )
                    last_attempt = _parse_optional(row["last_attempt_at"])
                    if (
                        last_attempt is not None
                        and scheduled_at.astimezone(timezone.utc)
                        < last_attempt.astimezone(timezone.utc) + delay
                    ):
                        return _scheduler_task_from_row(row), False
                if row["status"] == "RUNNING":
                    if (
                        row["claim_expires_at"] is not None
                        and row["claim_expires_at"] > utc_iso(scheduled_at)
                    ):
                        return _scheduler_task_from_row(row), False
                connection.execute(
                    """
                    UPDATE mission04_scheduler_tasks
                    SET status = 'RUNNING', scheduled_at = ?, last_attempt_at = ?,
                        attempt_count = attempt_count + 1, payload_json = ?,
                        lease_name = ?, owner_id = ?, fencing_token = ?, claim_expires_at = ?
                    WHERE trading_date = ? AND task_name = ?
                    """,
                    (
                        utc_iso(scheduled_at),
                        utc_iso(scheduled_at),
                        safe_json_dumps(payload),
                        lease.lease_name,
                        lease.owner_id,
                        lease.fencing_token,
                        utc_iso(lease.expires_at),
                        trading_date.isoformat(),
                        task_name,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM mission04_scheduler_tasks WHERE trading_date = ? AND task_name = ?",
                    (trading_date.isoformat(), task_name),
                ).fetchone()
                return _scheduler_task_from_row(row), True
            connection.execute(
                """
                INSERT INTO mission04_scheduler_tasks (
                    task_key, trading_date, task_name, status, scheduled_at,
                    last_attempt_at, completed_at, attempt_count, payload_json,
                    lease_name, owner_id, fencing_token, claim_expires_at
                ) VALUES (?, ?, ?, 'RUNNING', ?, ?, NULL, 1, ?, ?, ?, ?, ?)
                """,
                (
                    task_key,
                    trading_date.isoformat(),
                    task_name,
                    utc_iso(scheduled_at),
                    utc_iso(scheduled_at),
                    safe_json_dumps(payload),
                    lease.lease_name,
                    lease.owner_id,
                    lease.fencing_token,
                    utc_iso(lease.expires_at),
                ),
            )
            row = connection.execute(
                "SELECT * FROM mission04_scheduler_tasks WHERE task_key = ?",
                (task_key,),
            ).fetchone()
        return _scheduler_task_from_row(row), True

    def complete_scheduler_task(
        self,
        *,
        trading_date: date,
        task_name: str,
        completed_at: datetime,
        status: SchedulerTaskStatus,
        expected_attempt_count: int,
        payload: Mapping[str, Any] | None = None,
        lease: WorkerLease,
    ) -> SchedulerTask:
        if status not in (
            SchedulerTaskStatus.SUCCEEDED,
            SchedulerTaskStatus.FAILED,
            SchedulerTaskStatus.SKIPPED,
        ):
            raise ValueError("Completion status must be SUCCEEDED, FAILED or SKIPPED.")
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            result = connection.execute(
                """
                UPDATE mission04_scheduler_tasks
                SET status = ?, completed_at = ?, payload_json = ?, claim_expires_at = NULL
                WHERE trading_date = ? AND task_name = ? AND status = 'RUNNING'
                    AND lease_name = ? AND owner_id = ? AND fencing_token = ?
                    AND attempt_count = ?
                """,
                (
                    status.value,
                    utc_iso(completed_at),
                    safe_json_dumps(payload or {}),
                    trading_date.isoformat(),
                    task_name,
                    lease.lease_name,
                    lease.owner_id,
                    lease.fencing_token,
                    expected_attempt_count,
                ),
            )
            if result.rowcount != 1:
                row = connection.execute(
                    "SELECT * FROM mission04_scheduler_tasks WHERE trading_date = ? AND task_name = ?",
                    (trading_date.isoformat(), task_name),
                ).fetchone()
                if row is not None:
                    return _scheduler_task_from_row(row)
                raise KeyError(f"Unknown scheduler task: {task_name}")
            row = connection.execute(
                "SELECT * FROM mission04_scheduler_tasks WHERE trading_date = ? AND task_name = ?",
                (trading_date.isoformat(), task_name),
            ).fetchone()
        return _scheduler_task_from_row(row)

    def persist_candle(self, candle: SpotCandle) -> bool:
        payload_hash = _candle_hash(candle)
        identity = (candle.instrument_token, candle.interval, utc_iso(candle.candle_open_at))
        with self.database.transaction() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO market_candles (
                        candle_id, instrument_role, instrument_token, interval,
                        candle_open_at, open, high, low, close, volume, source,
                        received_at, payload_hash, api_timestamp
                    ) VALUES (?, 'SPOT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        candle.candle_id,
                        *identity[:2],
                        identity[2],
                        candle.open,
                        candle.high,
                        candle.low,
                        candle.close,
                        candle.volume,
                        candle.source,
                        utc_iso(candle.received_at),
                        payload_hash,
                        (
                            candle.api_timestamp.isoformat()
                            if candle.api_timestamp is not None
                            else None
                        ),
                    ),
                )
                return True
            except sqlite3.IntegrityError as exc:
                existing = connection.execute(
                    """
                    SELECT payload_hash FROM market_candles
                    WHERE instrument_token = ? AND interval = ? AND candle_open_at = ?
                    """,
                    identity,
                ).fetchone()
                if existing is None:
                    raise
                if existing["payload_hash"] != payload_hash:
                    raise CandleConflictError(
                        "A conflicting spot candle already exists for this instrument and timestamp."
                    ) from exc
                return False

    def persist_evaluation(
        self,
        evaluation: ScanEvaluation,
        *,
        attempted_at: datetime | None = None,
    ) -> bool:
        try:
            return self._persist_evaluation_inner(
                evaluation,
                attempted_at=attempted_at,
            )
        except sqlite3.IntegrityError:
            raise
        except sqlite3.Error as exc:
            attempt_at = attempted_at or self._clock()
            durable = self._record_external_failure_audit(
                PersistenceEntityType.EVALUATION,
                evaluation.evaluation_id,
                evaluation.created_at,
                attempt_at,
                PersistenceErrorClass.DATABASE_ERROR,
            )
            diagnostic = PersistenceFailureDiagnostic(
                entity_type=PersistenceEntityType.EVALUATION,
                entity_id=evaluation.evaluation_id,
                original_event_at=evaluation.created_at,
                attempted_at=attempt_at,
                proposed_retry_number=durable[0],
                error_classification=PersistenceErrorClass.DATABASE_ERROR,
                durable_audit_recorded=durable[1],
                database_error_type=type(exc).__name__,
            )
            raise PersistenceAttemptError(
                "Evaluation persistence failed.",
                diagnostic,
                cause=exc,
            ) from exc

    def _persist_evaluation_inner(
        self,
        evaluation: ScanEvaluation,
        *,
        attempted_at: datetime | None = None,
    ) -> bool:
        attempt_at = attempted_at or self._clock()
        attempt_at_text = utc_iso(attempt_at)
        values = (
            evaluation.evaluation_id,
            evaluation.session_id,
            utc_iso(evaluation.candle_b_close_at),
            evaluation.strategy_version,
            evaluation.result.value,
            safe_json_dumps(evaluation.evaluation_data),
            utc_iso(evaluation.created_at),
        )
        failure: BaseException | None = None
        with self.database.transaction() as connection:
            row = self._evaluation_identity(connection, values)
            original_event_at = _persistence_original_time(
                connection,
                PersistenceEntityType.EVALUATION,
                evaluation.evaluation_id,
                row,
                evaluation.created_at,
            )
            retry_number = _next_persistence_attempt_number(
                connection,
                PersistenceEntityType.EVALUATION,
                evaluation.evaluation_id,
                entity_exists=(
                    row is not None and row["evaluation_id"] == evaluation.evaluation_id
                ),
            )
            values = values[:-1] + (utc_iso(original_event_at),)
            if row is not None:
                if _evaluation_row_matches(row, values):
                    _insert_persistence_attempt(
                        connection,
                        PersistenceEntityType.EVALUATION,
                        evaluation.evaluation_id,
                        original_event_at,
                        attempt_at_text,
                        retry_number,
                        PersistenceAttemptOutcome.DUPLICATE,
                        None,
                    )
                    return False
                _insert_persistence_attempt(
                    connection,
                    PersistenceEntityType.EVALUATION,
                    evaluation.evaluation_id,
                    original_event_at,
                    attempt_at_text,
                    retry_number,
                    PersistenceAttemptOutcome.FAILURE,
                    PersistenceErrorClass.IDEMPOTENCY_CONFLICT,
                )
                failure = IdempotencyConflictError(
                    "Evaluation identity was reused with different content."
                )
            else:
                try:
                    connection.execute(
                        """
                        INSERT INTO scan_evaluations (
                            evaluation_id, session_id, candle_b_close_at, strategy_version,
                            result, evaluation_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        values,
                    )
                except sqlite3.IntegrityError as exc:
                    row = self._evaluation_identity(connection, values)
                    if row is not None and _evaluation_row_matches(row, values):
                        _insert_persistence_attempt(
                            connection,
                            PersistenceEntityType.EVALUATION,
                            evaluation.evaluation_id,
                            original_event_at,
                            attempt_at_text,
                            retry_number,
                            PersistenceAttemptOutcome.DUPLICATE,
                            None,
                        )
                        return False
                    classification = (
                        PersistenceErrorClass.IDEMPOTENCY_CONFLICT
                        if row is not None
                        else PersistenceErrorClass.DATABASE_INTEGRITY
                    )
                    _insert_persistence_attempt(
                        connection,
                        PersistenceEntityType.EVALUATION,
                        evaluation.evaluation_id,
                        original_event_at,
                        attempt_at_text,
                        retry_number,
                        PersistenceAttemptOutcome.FAILURE,
                        classification,
                    )
                    failure = (
                        IdempotencyConflictError(
                            "Evaluation identity was reused with different content."
                        )
                        if row is not None
                        else exc
                    )
                else:
                    _insert_persistence_attempt(
                        connection,
                        PersistenceEntityType.EVALUATION,
                        evaluation.evaluation_id,
                        original_event_at,
                        attempt_at_text,
                        retry_number,
                        PersistenceAttemptOutcome.SUCCESS,
                        None,
                    )
                    return True
        if failure is not None:
            raise failure
        raise RepositoryError("Evaluation persistence ended without a result.")

    def persist_signal(
        self,
        signal: Signal,
        *,
        attempted_at: datetime | None = None,
    ) -> bool:
        try:
            return self._persist_signal_inner(
                signal,
                attempted_at=attempted_at,
            )
        except sqlite3.IntegrityError:
            raise
        except sqlite3.Error as exc:
            attempt_at = attempted_at or self._clock()
            durable = self._record_external_failure_audit(
                PersistenceEntityType.SIGNAL,
                signal.signal_id,
                signal.created_at,
                attempt_at,
                PersistenceErrorClass.DATABASE_ERROR,
            )
            diagnostic = PersistenceFailureDiagnostic(
                entity_type=PersistenceEntityType.SIGNAL,
                entity_id=signal.signal_id,
                original_event_at=signal.created_at,
                attempted_at=attempt_at,
                proposed_retry_number=durable[0],
                error_classification=PersistenceErrorClass.DATABASE_ERROR,
                durable_audit_recorded=durable[1],
                database_error_type=type(exc).__name__,
            )
            raise PersistenceAttemptError(
                "Signal persistence failed.",
                diagnostic,
                cause=exc,
            ) from exc

    def _persist_signal_inner(
        self,
        signal: Signal,
        *,
        attempted_at: datetime | None = None,
    ) -> bool:
        attempt_at = attempted_at or self._clock()
        attempt_at_text = utc_iso(attempt_at)
        values = (
            signal.signal_id,
            signal.evaluation_id,
            signal.session_id,
            signal.direction.value,
            utc_iso(signal.candle_a_open_at),
            utc_iso(signal.candle_b_open_at),
            utc_iso(signal.opportunity_at),
            signal.strategy_version,
            safe_json_dumps(signal.values),
            utc_iso(signal.created_at),
        )
        failure: BaseException | None = None
        with self.database.transaction() as connection:
            row = _signal_identity_row(connection, values)
            original_event_at = _persistence_original_time(
                connection,
                PersistenceEntityType.SIGNAL,
                signal.signal_id,
                row,
                signal.created_at,
            )
            retry_number = _next_persistence_attempt_number(
                connection,
                PersistenceEntityType.SIGNAL,
                signal.signal_id,
                entity_exists=row is not None and row["signal_id"] == signal.signal_id,
            )
            values = values[:-1] + (utc_iso(original_event_at),)
            try:
                evaluation = connection.execute(
                    "SELECT * FROM scan_evaluations WHERE evaluation_id = ?",
                    (signal.evaluation_id,),
                ).fetchone()
                if evaluation is None:
                    raise RepositoryError("Signal requires a persisted scan evaluation.")
                if not self._evaluation_matches_signal(evaluation, signal):
                    raise RepositoryError("Signal does not match its scan evaluation.")
            except RepositoryError as exc:
                classification = (
                    PersistenceErrorClass.MISSING_PARENT
                    if "requires a persisted" in str(exc)
                    else PersistenceErrorClass.VALIDATION_ERROR
                )
                _insert_persistence_attempt(
                    connection,
                    PersistenceEntityType.SIGNAL,
                    signal.signal_id,
                    original_event_at,
                    attempt_at_text,
                    retry_number,
                    PersistenceAttemptOutcome.FAILURE,
                    classification,
                )
                failure = exc
            if failure is None and row is not None:
                if _signal_row_matches(row, values):
                    _insert_persistence_attempt(
                        connection,
                        PersistenceEntityType.SIGNAL,
                        signal.signal_id,
                        original_event_at,
                        attempt_at_text,
                        retry_number,
                        PersistenceAttemptOutcome.DUPLICATE,
                        None,
                    )
                    return False
                _insert_persistence_attempt(
                    connection,
                    PersistenceEntityType.SIGNAL,
                    signal.signal_id,
                    original_event_at,
                    attempt_at_text,
                    retry_number,
                    PersistenceAttemptOutcome.FAILURE,
                    PersistenceErrorClass.IDEMPOTENCY_CONFLICT,
                )
                failure = IdempotencyConflictError(
                    "Signal identity was reused with different content."
                )
            if failure is None:
                try:
                    connection.execute(
                        """
                        INSERT INTO signals (
                            signal_id, evaluation_id, session_id, direction, candle_a_open_at,
                            candle_b_open_at, opportunity_at, strategy_version, values_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        values,
                    )
                except sqlite3.IntegrityError as exc:
                    row = _signal_identity_row(connection, values)
                    if row is not None and _signal_row_matches(row, values):
                        _insert_persistence_attempt(
                            connection,
                            PersistenceEntityType.SIGNAL,
                            signal.signal_id,
                            original_event_at,
                            attempt_at_text,
                            retry_number,
                            PersistenceAttemptOutcome.DUPLICATE,
                            None,
                        )
                        return False
                    classification = (
                        PersistenceErrorClass.IDEMPOTENCY_CONFLICT
                        if row is not None
                        else PersistenceErrorClass.DATABASE_INTEGRITY
                    )
                    _insert_persistence_attempt(
                        connection,
                        PersistenceEntityType.SIGNAL,
                        signal.signal_id,
                        original_event_at,
                        attempt_at_text,
                        retry_number,
                        PersistenceAttemptOutcome.FAILURE,
                        classification,
                    )
                    failure = (
                        IdempotencyConflictError(
                            "Signal identity was reused with different content."
                        )
                        if row is not None
                        else exc
                    )
                else:
                    _insert_persistence_attempt(
                        connection,
                        PersistenceEntityType.SIGNAL,
                        signal.signal_id,
                        original_event_at,
                        attempt_at_text,
                        retry_number,
                        PersistenceAttemptOutcome.SUCCESS,
                        None,
                    )
                    return True
        if failure is not None:
            raise failure
        raise RepositoryError("Signal persistence ended without a result.")

    def _evaluation_identity(
        self, connection: sqlite3.Connection, values: tuple[Any, ...]
    ) -> sqlite3.Row | None:
        return _evaluation_identity_row(connection, values)

    def _evaluation_matches_signal(self, evaluation: sqlite3.Row, signal: Signal) -> bool:
        return (
            evaluation["session_id"] == signal.session_id
            and evaluation["strategy_version"] == signal.strategy_version
            and evaluation["candle_b_close_at"] == utc_iso(signal.opportunity_at)
            and evaluation["result"] == signal.direction.value
        )

    def _record_external_failure_audit(
        self,
        entity_type: PersistenceEntityType,
        entity_id: str,
        original_event_at: datetime,
        attempted_at: datetime,
        classification: PersistenceErrorClass,
    ) -> tuple[int, bool]:
        retry_number = 0
        try:
            with self.database.transaction() as connection:
                row = connection.execute(
                    """
                    SELECT MAX(retry_number) AS retry_number
                    FROM persistence_attempts
                    WHERE entity_type = ? AND entity_id = ?
                    """,
                    (entity_type.value, entity_id),
                ).fetchone()
                retry_number = 0 if row["retry_number"] is None else int(row["retry_number"]) + 1
                _insert_persistence_attempt(
                    connection,
                    entity_type,
                    entity_id,
                    original_event_at,
                    utc_iso(attempted_at),
                    retry_number,
                    PersistenceAttemptOutcome.FAILURE,
                    classification,
                )
            return retry_number, True
        except (sqlite3.Error, Mission04DatabaseError, OSError):
            return retry_number, False

    def persistence_attempts(
        self,
        entity_type: PersistenceEntityType,
        entity_id: str,
    ) -> tuple[PersistenceAttempt, ...]:
        if not isinstance(entity_type, PersistenceEntityType):
            raise TypeError("entity_type must be a PersistenceEntityType.")
        if not entity_id.strip():
            raise ValueError("entity_id is required.")
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM persistence_attempts
                WHERE entity_type = ? AND entity_id = ?
                ORDER BY retry_number
                """,
                (entity_type.value, entity_id),
            ).fetchall()
        return tuple(_persistence_attempt_from_row(row) for row in rows)

    def persistence_audit(
        self,
        entity_type: PersistenceEntityType,
        entity_id: str,
    ) -> PersistenceAuditSummary:
        attempts = self.persistence_attempts(entity_type, entity_id)
        table, id_column = (
            ("scan_evaluations", "evaluation_id")
            if entity_type is PersistenceEntityType.EVALUATION
            else ("signals", "signal_id")
        )
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                f"SELECT created_at FROM {table} WHERE {id_column} = ?",
                (entity_id,),
            ).fetchone()
        original_event_at = (
            attempts[0].original_event_at
            if attempts
            else (_parse_required(row["created_at"]) if row is not None else None)
        )
        successful = tuple(
            attempt
            for attempt in attempts
            if attempt.outcome is PersistenceAttemptOutcome.SUCCESS
        )
        retries = tuple(
            attempt
            for attempt in attempts
            if attempt.attempt_type is PersistenceAttemptType.RETRY
        )
        return PersistenceAuditSummary(
            entity_type=entity_type,
            entity_id=entity_id,
            original_event_at=original_event_at,
            first_persisted_at=successful[0].attempted_at if successful else None,
            last_retry_at=retries[-1].attempted_at if retries else None,
            retry_count=len(retries),
            attempts=attempts,
        )

    def get_trade(self, trade_id: str) -> PaperTrade | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ?",
                (trade_id,),
            ).fetchone()
        return _trade_from_row(row) if row is not None else None

    def get_signal(self, signal_id: str) -> Signal | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM signals WHERE signal_id = ?",
                (signal_id,),
            ).fetchone()
        return _signal_from_row(row) if row is not None else None

    def recent_signals(self, *, limit: int = 20) -> tuple[Signal, ...]:
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500.")
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM signals
                ORDER BY opportunity_at DESC, created_at DESC, signal_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return tuple(_signal_from_row(row) for row in rows)

    def evaluation_summary_for_date(
        self, trading_date: date
    ) -> tuple[datetime | None, int | None]:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                """
                SELECT MAX(e.created_at) AS latest_evaluation_at,
                       COUNT(DISTINCT e.evaluation_id) AS evaluation_count,
                       COUNT(DISTINCT s.signal_id) AS signal_count
                FROM scan_evaluations AS e
                JOIN trading_sessions AS ts ON ts.session_id = e.session_id
                LEFT JOIN signals AS s ON s.evaluation_id = e.evaluation_id
                WHERE ts.trading_date = ?
                """,
                (trading_date.isoformat(),),
            ).fetchone()
        if int(row["evaluation_count"]) == 0:
            return None, None
        return _parse_optional(row["latest_evaluation_at"]), int(row["signal_count"])

    def latest_setup_for_date(self, trading_date: date) -> datetime | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                """
                SELECT MAX(e.occurred_at) AS latest FROM system_events AS e
                JOIN trading_sessions AS s ON s.session_id = e.session_id
                WHERE s.trading_date = ? AND e.event_type = 'INTRABAR_SETUP'
                """,
                (trading_date.isoformat(),),
            ).fetchone()
        return _parse_optional(row["latest"])

    def get_trade_by_date(self, trading_date: date) -> PaperTrade | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM paper_trades WHERE trading_date = ? "
                "ORDER BY entry_at DESC, created_at DESC, trade_id DESC LIMIT 1",
                (trading_date.isoformat(),),
            ).fetchone()
        return _trade_from_row(row) if row is not None else None

    def trade_count_for_date(self, trading_date: date) -> int:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM paper_trades WHERE trading_date = ?",
                (trading_date.isoformat(),),
            ).fetchone()
        return int(row[0])

    def unresolved_trades(self) -> tuple[PaperTrade, ...]:
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM paper_trades
                WHERE status IN ('OPEN', 'RECOVERY_REQUIRED')
                ORDER BY trading_date, created_at, trade_id
                """
            ).fetchall()
        return tuple(_trade_from_row(row) for row in rows)

    def latest_trade_snapshot(
        self,
        trade_id: str,
        *,
        role: MarketRole,
    ) -> MarketSnapshot | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                """
                SELECT * FROM market_snapshots
                WHERE trade_id = ? AND role = ?
                ORDER BY sampled_at DESC, snapshot_id DESC
                LIMIT 1
                """,
                (trade_id, role.value),
            ).fetchone()
        return _market_snapshot_from_row(row) if row is not None else None

    def trade_has_unverified_monitoring_gap(self, trade_id: str) -> bool:
        with self.database.connection(read_only=True) as connection:
            recovery_rows = connection.execute(
                """
                SELECT payload_json FROM trade_events
                WHERE trade_id = ? AND event_type = 'RECOVERY_REQUIRED'
                """,
                (trade_id,),
            ).fetchall()
            rows = connection.execute(
                """
                SELECT events.event_type, events.payload_json
                FROM system_events AS events
                JOIN paper_trades AS trades ON trades.session_id = events.session_id
                WHERE trades.trade_id = ?
                    AND events.event_type IN (
                        'RECOVERY_REQUIRED', 'RECOVERY_VERIFIED',
                        'FUTURES_MONITORING_GAP_UNVERIFIED'
                    )
                """,
                (trade_id,),
            ).fetchall()
        if any(
            json_load_object(row["payload_json"]).get("reason") == "FUTURES_MONITORING_GAP"
            for row in recovery_rows
        ):
            return True
        for row in rows:
            payload = json_load_object(row["payload_json"])
            if payload.get("trade_id") != trade_id:
                continue
            if (
                row["event_type"] == "RECOVERY_REQUIRED"
                and payload.get("reason") == "FUTURES_MONITORING_GAP"
            ) or payload.get("monitoring_gap_unverified") is True:
                return True
        return False

    def scheduler_task(
        self,
        trading_date: date,
        task_name: str,
    ) -> SchedulerTask | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                """
                SELECT * FROM mission04_scheduler_tasks
                WHERE trading_date = ? AND task_name = ?
                """,
                (trading_date.isoformat(), task_name),
            ).fetchone()
        return _scheduler_task_from_row(row) if row is not None else None

    def trade_history(self, *, limit: int = 20, offset: int = 0) -> TradeHistoryPage:
        _validate_page(limit, offset)
        with self.database.connection(read_only=True) as connection:
            total = int(connection.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0])
            rows = connection.execute(
                """
                SELECT * FROM paper_trades
                ORDER BY trading_date DESC, created_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return TradeHistoryPage(
            total=total,
            limit=limit,
            offset=offset,
            trades=tuple(_trade_from_row(row) for row in rows),
        )

    def trade_events(self, trade_id: str) -> tuple[TradeEvent, ...]:
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                "SELECT * FROM trade_events WHERE trade_id = ? ORDER BY sequence",
                (trade_id,),
            ).fetchall()
        return tuple(_trade_event_from_row(row) for row in rows)

    def activity_dates(self, *, limit: int, offset: int) -> tuple[date, ...]:
        _validate_page(limit, offset)
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT activity_date FROM (
                    SELECT date(substr(occurred_at, 1, 19), '+05:30') AS activity_date
                    FROM trade_events
                    UNION
                    SELECT date(substr(occurred_at, 1, 19), '+05:30') AS activity_date
                    FROM system_events
                    WHERE event_type NOT IN ('PAPER_LOT_ENTRY', 'PAPER_LOT_EXIT')
                    UNION
                    SELECT trading_date AS activity_date FROM paper_trades
                )
                ORDER BY activity_date DESC LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return tuple(date.fromisoformat(row["activity_date"]) for row in rows)

    def activity_for_day(
        self, activity_date: date, *, limit: int, offset: int, include_payload: bool = False
    ) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
        _validate_page(limit, offset)
        start = datetime.combine(activity_date, time.min, tzinfo=ZoneInfo("Asia/Kolkata"))
        start_utc, end_utc = utc_iso(start), utc_iso(start + timedelta(days=1))
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM (
                    SELECT e.occurred_at AS timestamp, e.event_type AS type,
                           t.direction AS direction, NULL AS severity,
                           e.event_id AS event_id, 'trade' AS source, e.payload_json AS payload_json
                    FROM trade_events AS e
                    JOIN paper_trades AS t ON t.trade_id = e.trade_id
                    WHERE e.occurred_at >= ? AND e.occurred_at < ?
                    UNION ALL
                    SELECT occurred_at, event_type, NULL, severity, event_id, 'system', payload_json
                    FROM system_events
                    WHERE occurred_at >= ? AND occurred_at < ?
                      AND event_type NOT IN ('PAPER_LOT_ENTRY', 'PAPER_LOT_EXIT')
                )
                ORDER BY timestamp DESC, event_id DESC, source DESC
                LIMIT ? OFFSET ?
                """,
                (start_utc, end_utc, start_utc, end_utc, limit, offset),
            ).fetchall()
            trade_rows = connection.execute(
                """
                SELECT trade_id FROM paper_trades WHERE trading_date = ?
                UNION
                SELECT trade_id FROM trade_events
                WHERE occurred_at >= ? AND occurred_at < ?
                UNION
                SELECT t.trade_id FROM system_events AS e
                JOIN paper_trades AS t ON t.session_id = e.session_id
                WHERE e.occurred_at >= ? AND e.occurred_at < ?
                  AND e.event_type NOT IN ('PAPER_LOT_ENTRY', 'PAPER_LOT_EXIT')
                ORDER BY trade_id
                """,
                (activity_date.isoformat(), start_utc, end_utc, start_utc, end_utc),
            ).fetchall()
        events = tuple(
            {
                **{key: row[key] for key in ("timestamp", "type", "direction", "severity")},
                **({"payload": json_load_object(row["payload_json"])} if include_payload else {}),
            }
            for row in rows
        )
        return events, tuple(row["trade_id"] for row in trade_rows)

    def spot_candles_between(
        self,
        instrument_token: int,
        *,
        start_at: datetime,
        end_at: datetime,
        limit: int = 2_000,
    ) -> tuple[SpotCandle, ...]:
        if instrument_token <= 0:
            raise ValueError("instrument_token must be positive.")
        if utc_iso(end_at) < utc_iso(start_at):
            raise ValueError("end_at must not precede start_at.")
        if limit < 1 or limit > 10_000:
            raise ValueError("limit must be between 1 and 10000.")
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM market_candles
                WHERE instrument_token = ? AND instrument_role = 'SPOT'
                    AND candle_open_at >= ? AND candle_open_at <= ?
                ORDER BY candle_open_at
                LIMIT ?
                """,
                (instrument_token, utc_iso(start_at), utc_iso(end_at), limit),
            ).fetchall()
        return tuple(_candle_from_row(row) for row in rows)

    def persist_market_snapshot(self, snapshot: MarketSnapshot) -> bool:
        values = (
            snapshot.snapshot_id,
            snapshot.session_id,
            snapshot.trade_id,
            snapshot.role.value,
            snapshot.instrument_token,
            utc_iso(snapshot.sampled_at),
            _optional_timestamp(snapshot.source_at),
            snapshot.last_price,
            snapshot.freshness,
            snapshot.source,
            snapshot.idempotency_key,
        )
        with self.database.transaction() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO market_snapshots (
                        snapshot_id, session_id, trade_id, role, instrument_token,
                        sampled_at, source_at, last_price, freshness, source, idempotency_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
                return True
            except sqlite3.IntegrityError as exc:
                row = connection.execute(
                    "SELECT * FROM market_snapshots WHERE idempotency_key = ? OR snapshot_id = ?",
                    (snapshot.idempotency_key, snapshot.snapshot_id),
                ).fetchone()
                if row is not None and tuple(row[key] for key in (
                    "snapshot_id", "session_id", "trade_id", "role", "instrument_token",
                    "sampled_at", "source_at", "last_price", "freshness", "source", "idempotency_key",
                )) == values:
                    return False
                if row is not None:
                    raise IdempotencyConflictError(
                        "Market snapshot idempotency key was reused with different content."
                    ) from exc
                raise

    def persist_system_event(self, event: SystemEvent) -> bool:
        values = (
            event.event_id,
            event.session_id,
            event.idempotency_key,
            event.event_type,
            event.severity.value,
            utc_iso(event.occurred_at),
            safe_json_dumps(event.payload),
        )
        with self.database.transaction() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO system_events (
                        event_id, session_id, idempotency_key, event_type, severity,
                        occurred_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
                return True
            except sqlite3.IntegrityError as exc:
                row = connection.execute(
                    "SELECT * FROM system_events WHERE idempotency_key = ? OR event_id = ?",
                    (event.idempotency_key, event.event_id),
                ).fetchone()
                if row is not None and tuple(row[key] for key in (
                    "event_id", "session_id", "idempotency_key", "event_type",
                    "severity", "occurred_at", "payload_json",
                )) == values:
                    return False
                if row is not None:
                    raise IdempotencyConflictError(
                        "System event idempotency key was reused with different content."
                    ) from exc
                raise

    def system_events(
        self,
        *,
        after_event_id: str | None = None,
        limit: int = 100,
    ) -> tuple[SystemEvent, ...]:
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500.")
        with self.database.connection(read_only=True) as connection:
            if after_event_id is None:
                rows = connection.execute(
                    "SELECT * FROM system_events ORDER BY occurred_at, event_id LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                cursor = connection.execute(
                    "SELECT occurred_at, event_id FROM system_events WHERE event_id = ?",
                    (after_event_id,),
                ).fetchone()
                if cursor is None:
                    return ()
                rows = connection.execute(
                    """
                    SELECT * FROM system_events
                    WHERE (occurred_at, event_id) > (?, ?)
                    ORDER BY occurred_at, event_id LIMIT ?
                    """,
                    (cursor["occurred_at"], cursor["event_id"], limit),
                ).fetchall()
        return tuple(_system_event_from_row(row) for row in rows)

    def pending_recovery_alerts(self, *, limit: int = 100) -> tuple[SystemEvent, ...]:
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500.")
        now = utc_iso(self._clock())
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM system_events
                WHERE event_type = 'RECOVERY_REQUIRED'
                    AND severity IN ('ERROR', 'CRITICAL')
                    AND (
                        notification_state = 'PENDING'
                        OR (
                            notification_state = 'FAILED'
                            AND (
                                notification_next_attempt_at IS NULL
                                OR notification_next_attempt_at <= ?
                            )
                        )
                    )
                ORDER BY occurred_at, event_id
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        return tuple(_system_event_from_row(row) for row in rows)

    def update_recovery_alert_state(
        self,
        event_id: str,
        *,
        state: str,
        attempted_at: datetime,
        lease: WorkerLease,
    ) -> bool:
        return self._update_alert_state(
            event_id, state=state, attempted_at=attempted_at, lease=lease,
            allowed_types=("RECOVERY_REQUIRED",),
        )

    def pending_lot_alerts(self, *, limit: int = 100) -> tuple[SystemEvent, ...]:
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500.")
        now = utc_iso(self._clock())
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM system_events
                WHERE event_type IN ('PAPER_LOT_ENTRY', 'PAPER_LOT_EXIT')
                  AND (notification_state = 'PENDING' OR
                       (notification_state = 'FAILED' AND
                        (notification_next_attempt_at IS NULL OR notification_next_attempt_at <= ?)))
                ORDER BY occurred_at, rowid LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        return tuple(_system_event_from_row(row) for row in rows)

    def update_lot_alert_state(
        self, event_id: str, *, state: str, attempted_at: datetime, lease: WorkerLease,
    ) -> bool:
        return self._update_alert_state(
            event_id, state=state, attempted_at=attempted_at, lease=lease,
            allowed_types=("PAPER_LOT_ENTRY", "PAPER_LOT_EXIT"),
        )

    def _update_alert_state(
        self, event_id: str, *, state: str, attempted_at: datetime, lease: WorkerLease,
        allowed_types: tuple[str, ...],
    ) -> bool:
        if state not in {"SENT", "FAILED"}:
            raise ValueError("Alert state must be SENT or FAILED.")
        attempted_at_value = utc_iso(attempted_at)
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            row = connection.execute(
                """
                SELECT event_type, notification_state, notification_attempt_count
                FROM system_events WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown recovery alert event: {event_id}")
            if row["event_type"] not in allowed_types:
                raise RepositoryError("Event type is not eligible for this alert delivery.")
            if row["notification_state"] == "SENT":
                if state == "SENT":
                    return False
                raise ConcurrentUpdateError("Recovery alert state changed concurrently.")
            if row["notification_state"] not in {"PENDING", "FAILED"}:
                raise ConcurrentUpdateError("Recovery alert state changed concurrently.")

            attempt_count = int(row["notification_attempt_count"]) + 1
            if state == "FAILED":
                retry_delay = min(
                    timedelta(seconds=30) * (2 ** min(attempt_count - 1, 6)),
                    timedelta(minutes=30),
                )
                next_attempt_at = utc_iso(attempted_at + retry_delay)
            else:
                next_attempt_at = None
            updated = connection.execute(
                """
                UPDATE system_events
                SET notification_state = ?,
                    notification_attempt_count = ?,
                    notification_last_attempt_at = ?,
                    notification_next_attempt_at = ?
                WHERE event_id = ? AND event_type = ?
                    AND notification_state IN ('PENDING', 'FAILED')
                """,
                (state, attempt_count, attempted_at_value, next_attempt_at, event_id, row["event_type"]),
            )
            if updated.rowcount == 1:
                return True
            raise ConcurrentUpdateError("Recovery alert state changed concurrently.")

    def dashboard(self, trading_date: date) -> DashboardReadModel:
        with self.database.connection(read_only=True) as connection:
            session_row = connection.execute(
                "SELECT * FROM trading_sessions WHERE trading_date = ?",
                (trading_date.isoformat(),),
            ).fetchone()
            if session_row is None:
                return DashboardReadModel(None, None, None)
            candle_row = connection.execute(
                "SELECT * FROM market_candles ORDER BY candle_open_at DESC LIMIT 1"
            ).fetchone()
            trade_row = connection.execute(
                """
                SELECT * FROM paper_trades
                WHERE trading_date = ? AND status IN ('OPEN', 'RECOVERY_REQUIRED')
                """,
                (trading_date.isoformat(),),
            ).fetchone()
        return DashboardReadModel(
            session=_session_from_row(session_row),
            latest_spot_candle=_candle_from_row(candle_row) if candle_row is not None else None,
            active_trade=_trade_from_row(trade_row) if trade_row is not None else None,
        )

    def status(self, trading_date: date) -> DashboardReadModel:
        return self.dashboard(trading_date)

    def worker_lease_is_active(self) -> bool:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT heartbeat_at, expires_at, released_at FROM worker_leases "
                "WHERE lease_name = ?",
                (self.worker_lease_name,),
            ).fetchone()
        if row is None or row["released_at"] is not None:
            return False
        now = self._clock()
        require_aware(now, "clock")
        heartbeat_at = parse_utc(row["heartbeat_at"])
        expires_at = parse_utc(row["expires_at"])
        if heartbeat_at > now or expires_at <= heartbeat_at:
            raise RepositoryError("Worker lease timestamps are invalid.")
        return expires_at > now

    def acquire_worker_lease(
        self,
        owner_id: str,
        *,
        lease_duration: timedelta,
        lease_name: str = "mission04",
    ) -> WorkerLease:
        if not owner_id.strip() or not lease_name.strip():
            raise ValueError("owner_id and lease_name are required.")
        if lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be positive.")
        now = self._clock()
        now_text = utc_iso(now)
        expires_at = now + lease_duration
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM worker_leases WHERE lease_name = ?",
                (lease_name,),
            ).fetchone()
            if (
                row is not None
                and row["released_at"] is None
                and row["expires_at"] > now_text
            ):
                raise LeaseUnavailableError(
                    f"Worker lease {lease_name!r} is held by another active owner."
                )
            if row is None:
                token = 1
                connection.execute(
                    """
                    INSERT INTO worker_leases (
                        lease_name, owner_id, fencing_token, acquired_at, heartbeat_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (lease_name, owner_id, token, now_text, now_text, utc_iso(expires_at)),
                )
            else:
                token = int(row["fencing_token"]) + 1
                connection.execute(
                    """
                    UPDATE worker_leases
                    SET owner_id = ?, fencing_token = ?, acquired_at = ?,
                        heartbeat_at = ?, expires_at = ?, released_at = NULL
                    WHERE lease_name = ?
                    """,
                    (owner_id, token, now_text, now_text, utc_iso(expires_at), lease_name),
                )
        return WorkerLease(lease_name, owner_id, token, now, now, expires_at)

    def release_worker_lease(self, lease: WorkerLease) -> bool:
        now_text = utc_iso(self._clock())
        with self.database.transaction() as connection:
            released = connection.execute(
                """
                UPDATE worker_leases
                SET released_at = ?
                WHERE lease_name = ? AND owner_id = ? AND fencing_token = ?
                    AND released_at IS NULL
                """,
                (
                    now_text,
                    lease.lease_name,
                    lease.owner_id,
                    lease.fencing_token,
                ),
            )
            return released.rowcount == 1

    def heartbeat_worker_lease(
        self,
        lease: WorkerLease,
        *,
        lease_duration: timedelta,
    ) -> WorkerLease:
        if lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be positive.")
        now = self._clock()
        now_text = utc_iso(now)
        new_expiry = now + lease_duration
        with self.database.transaction() as connection:
            updated = connection.execute(
                """
                UPDATE worker_leases
                SET heartbeat_at = ?, expires_at = ?
                WHERE lease_name = ? AND owner_id = ? AND fencing_token = ?
                    AND expires_at > ? AND released_at IS NULL
                """,
                (
                    now_text,
                    utc_iso(new_expiry),
                    lease.lease_name,
                    lease.owner_id,
                    lease.fencing_token,
                    now_text,
                ),
            )
            if updated.rowcount != 1:
                raise StaleWorkerLeaseError("Worker lease is expired or has been superseded.")
        return WorkerLease(
            lease.lease_name,
            lease.owner_id,
            lease.fencing_token,
            lease.acquired_at,
            now,
            new_expiry,
        )

    def record_paper_entry(
        self,
        trade: PaperTrade,
        *,
        entry_event: TradeEvent,
        entry_snapshot: MarketSnapshot,
        lease: WorkerLease,
    ) -> bool:
        if trade.state is not TradeState.OPEN:
            raise ValueError("Paper entry must create an OPEN trade.")
        if entry_event.event_type is not TradeEventType.PAPER_ENTRY:
            raise ValueError("Entry event type must be PAPER_ENTRY.")
        if entry_event.trade_id != trade.trade_id or entry_event.sequence != 1:
            raise ValueError("Entry event must be sequence 1 for the new trade.")
        if utc_iso(entry_event.occurred_at) != utc_iso(trade.entry_at):
            raise ValueError("Entry event time must match paper entry time.")
        if (
            entry_snapshot.session_id != trade.session_id
            or entry_snapshot.trade_id != trade.trade_id
            or entry_snapshot.role is not MarketRole.FUTURES
            or entry_snapshot.instrument_token != trade.contract.instrument_token
            or not math.isclose(entry_snapshot.last_price, trade.entry_price, rel_tol=0, abs_tol=1e-9)
            or utc_iso(entry_snapshot.sampled_at) != utc_iso(trade.entry_at)
        ):
            raise ValueError("Entry snapshot must match the selected futures entry.")

        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            prior_trade = connection.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ? OR trading_date = ?",
                (trade.trade_id, trade.trading_date.isoformat()),
            ).fetchone()
            prior_event = connection.execute(
                "SELECT * FROM trade_events WHERE idempotency_key = ? OR event_id = ?",
                (entry_event.idempotency_key, entry_event.event_id),
            ).fetchone()
            prior_snapshot = connection.execute(
                "SELECT * FROM market_snapshots WHERE idempotency_key = ? OR snapshot_id = ?",
                (entry_snapshot.idempotency_key, entry_snapshot.snapshot_id),
            ).fetchone()
            if prior_trade is not None or prior_event is not None or prior_snapshot is not None:
                if (
                    prior_trade is not None
                    and prior_event is not None
                    and prior_snapshot is not None
                    and _paper_entry_rows_match(
                        prior_trade,
                        prior_event,
                        prior_snapshot,
                        trade,
                        entry_event,
                        entry_snapshot,
                    )
                ):
                    return False
                raise DuplicateTradeError("Paper entry identity or trading date already exists.")
            session_row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (trade.session_id,),
            ).fetchone()
            if session_row is None:
                raise RepositoryError("Paper entry requires an existing session.")
            session_state = SessionState(session_row["state"])
            if session_state not in (SessionState.ARMED, SessionState.SCANNING):
                raise InvalidStateTransitionError("Session is not eligible for paper entry.")
            if session_row["trading_date"] != trade.trading_date.isoformat():
                raise RepositoryError("Trade date does not match its trading session.")
            if session_row["auth_baseline_at"] is None:
                raise RepositoryError("Paper entry requires a persisted authentication baseline.")
            signal_row = connection.execute(
                "SELECT * FROM signals WHERE signal_id = ?",
                (trade.signal_id,),
            ).fetchone()
            if signal_row is None:
                raise RepositoryError("Paper entry requires a persisted signal.")
            if (
                signal_row["session_id"] != trade.session_id
                or signal_row["direction"] != trade.direction.value
                or signal_row["opportunity_at"] <= session_row["auth_baseline_at"]
                or signal_row["strategy_version"] != session_row["strategy_version"]
                or utc_iso(trade.entry_at) < signal_row["opportunity_at"]
            ):
                raise RepositoryError("Signal is not eligible for this session or auth baseline.")
            if connection.execute(
                "SELECT 1 FROM paper_trades WHERE trading_date = ?",
                (trade.trading_date.isoformat(),),
            ).fetchone():
                raise DuplicateTradeError(
                    f"A paper trade already exists for {trade.trading_date}."
                )
            self._insert_trade(connection, trade)
            self._insert_snapshot(connection, entry_snapshot)
            self._insert_trade_event(connection, entry_event)
            self._queue_lot_alerts(connection, trade, entry_event.occurred_at)
            update = connection.execute(
                """
                UPDATE trading_sessions
                SET state = 'POSITION_OPEN', version = version + 1, updated_at = ?
                WHERE session_id = ? AND version = ? AND state IN ('ARMED', 'SCANNING')
                """,
                (
                    utc_iso(trade.updated_at),
                    trade.session_id,
                    int(session_row["version"]),
                ),
            )
            if update.rowcount != 1:
                raise ConcurrentUpdateError("Session changed while recording paper entry.")
        return True

    def record_paper_exit(
        self,
        command: PaperExitCommand,
        *,
        lease: WorkerLease,
        reversal: ReversalEntry | None = None,
    ) -> bool:
        highest_priority = min(
            (observation.reason for observation in command.observed_conditions),
            key=_EXIT_PRIORITY.__getitem__,
        )
        if highest_priority is not command.reason:
            raise ValueError("Selected exit reason violates the required priority.")
        state = _EXIT_STATE[command.reason]
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            prior = connection.execute(
                "SELECT * FROM trade_events WHERE idempotency_key = ?",
                (command.idempotency_key,),
            ).fetchone()
            if prior is not None:
                expected_payload = safe_json_dumps(
                    {
                        **dict(command.payload),
                        "selected_reason": command.reason.value,
                        "selected_exit_price": command.exit_price,
                    }
                )
                if (
                    prior["trade_id"] == command.trade_id
                    and prior["event_id"] == command.event_id
                    and prior["event_type"] == TradeEventType.PAPER_EXIT.value
                    and prior["occurred_at"] == utc_iso(command.exit_at)
                    and prior["payload_json"] == expected_payload
                ):
                    if reversal is not None:
                        trade_row = connection.execute(
                            "SELECT * FROM paper_trades WHERE trade_id = ?",
                            (reversal.trade.trade_id,),
                        ).fetchone()
                        event_row = connection.execute(
                            "SELECT * FROM trade_events WHERE event_id = ?",
                            (reversal.event.event_id,),
                        ).fetchone()
                        snapshot_row = connection.execute(
                            "SELECT * FROM market_snapshots WHERE snapshot_id = ?",
                            (reversal.snapshot.snapshot_id,),
                        ).fetchone()
                        if not (
                            trade_row is not None and event_row is not None
                            and snapshot_row is not None
                            and _paper_entry_rows_match(
                                trade_row, event_row, snapshot_row, reversal.trade,
                                reversal.event, reversal.snapshot,
                            )
                        ):
                            raise IdempotencyConflictError(
                                "Paper reversal does not match the recorded exit."
                            )
                    return False
                raise IdempotencyConflictError(
                    "Paper-exit idempotency key was reused with different content."
                )
            trade_row = connection.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ?",
                (command.trade_id,),
            ).fetchone()
            if trade_row is None:
                raise KeyError(f"Unknown paper trade: {command.trade_id}")
            if TradeState(trade_row["status"]) is not TradeState.OPEN:
                raise TradeNotOpenError("Paper trade is not open.")
            session_row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (trade_row["session_id"],),
            ).fetchone()
            if session_row is None or SessionState(session_row["state"]) is not SessionState.POSITION_OPEN:
                raise InvalidStateTransitionError("Trade session is not in POSITION_OPEN.")
            if reversal is not None:
                new_trade = reversal.trade
                signal_row = connection.execute(
                    "SELECT * FROM signals WHERE signal_id = ?", (new_trade.signal_id,)
                ).fetchone()
                count = connection.execute(
                    "SELECT COUNT(*) FROM paper_trades WHERE trading_date = ?",
                    (trade_row["trading_date"],),
                ).fetchone()[0]
                signal_values = (
                    json_load_object(signal_row["values_json"])
                    if signal_row is not None else {}
                )
                expected_target = None
                if new_trade.spot_entry_price is not None:
                    expected_target = Decimal(str(new_trade.spot_entry_price)) + (
                        Decimal("100") if new_trade.direction is Direction.LONG else Decimal("-100")
                    )
                if (
                    command.reason is not ExitReason.STOP_LOSS
                    or not any(
                        observation.reason is ExitReason.STOP_LOSS
                        and observation.details.get("signal_id") == new_trade.signal_id
                        for observation in command.observed_conditions
                    )
                    or session_row["strategy_version"] != "mission04-intrabar-v1"
                    or count != 1
                    or new_trade.state is not TradeState.OPEN
                    or new_trade.session_id != trade_row["session_id"]
                    or new_trade.trading_date.isoformat() != trade_row["trading_date"]
                    or new_trade.direction.value == trade_row["direction"]
                    or new_trade.contract != _trade_from_row(trade_row).contract
                    or new_trade.quantity != trade_row["quantity"]
                    or new_trade.entry_price != command.exit_price
                    or utc_iso(new_trade.entry_at) != utc_iso(command.exit_at)
                    or new_trade.target_basis != "SPOT"
                    or new_trade.spot_entry_price != signal_values.get("spot_price")
                    or Decimal(str(new_trade.target_price)) != expected_target
                    or signal_row is None
                    or signal_row["session_id"] != new_trade.session_id
                    or signal_row["direction"] != new_trade.direction.value
                    or signal_row["strategy_version"] != session_row["strategy_version"]
                    or session_row["auth_baseline_at"] is None
                    or signal_row["opportunity_at"] <= session_row["auth_baseline_at"]
                    or signal_row["opportunity_at"] <= trade_row["entry_at"]
                    or signal_row["opportunity_at"] > utc_iso(command.exit_at)
                    or parse_utc(signal_row["opportunity_at"]).astimezone(
                        ZoneInfo("Asia/Kolkata")
                    ).time() > time(12, 45)
                    or reversal.event.trade_id != new_trade.trade_id
                    or reversal.event.event_type is not TradeEventType.PAPER_ENTRY
                    or reversal.event.sequence != 1
                    or utc_iso(reversal.event.occurred_at) != utc_iso(new_trade.entry_at)
                    or reversal.event.payload.get("quote_source_timestamp")
                    != command.payload.get("quote_source_timestamp")
                    or reversal.snapshot.trade_id != new_trade.trade_id
                    or reversal.snapshot.session_id != new_trade.session_id
                    or reversal.snapshot.role is not MarketRole.FUTURES
                    or reversal.snapshot.instrument_token != new_trade.contract.instrument_token
                    or reversal.snapshot.last_price != command.exit_price
                    or utc_iso(reversal.snapshot.sampled_at) != utc_iso(command.exit_at)
                    or reversal.snapshot.source_at is None
                    or utc_iso(reversal.snapshot.source_at)
                    != command.payload.get("quote_source_timestamp")
                ):
                    raise RepositoryError("Invalid or ineligible atomic paper reversal.")
            existing_events = int(
                connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) FROM trade_events WHERE trade_id = ?",
                    (command.trade_id,),
                ).fetchone()[0]
            )
            sequence = existing_events
            for observation in command.observed_conditions:
                sequence += 1
                event_id = str(uuid5(NAMESPACE_URL, f"mission04:{observation.idempotency_key}"))
                payload = {
                    "condition": observation.reason.value,
                    "details": dict(observation.details),
                }
                self._insert_trade_event(
                    connection,
                    TradeEvent(
                        event_id=event_id,
                        trade_id=command.trade_id,
                        sequence=sequence,
                        idempotency_key=observation.idempotency_key,
                        event_type=TradeEventType.EXIT_CONDITION_OBSERVED,
                        occurred_at=observation.occurred_at,
                        payload=payload,
                    ),
                )
            sequence += 1
            exit_event = TradeEvent(
                event_id=command.event_id,
                trade_id=command.trade_id,
                sequence=sequence,
                idempotency_key=command.idempotency_key,
                event_type=TradeEventType.PAPER_EXIT,
                occurred_at=command.exit_at,
                payload={
                    **dict(command.payload),
                    "selected_reason": command.reason.value,
                    "selected_exit_price": command.exit_price,
                },
            )
            self._insert_trade_event(connection, exit_event)
            update_trade = connection.execute(
                """
                UPDATE paper_trades
                SET status = ?, exit_price = ?, exit_at = ?, exit_reason = ?,
                    version = version + 1, updated_at = ?
                WHERE trade_id = ? AND status = 'OPEN' AND version = ?
                """,
                (
                    state.value,
                    command.exit_price,
                    utc_iso(command.exit_at),
                    command.reason.value,
                    utc_iso(command.exit_at),
                    command.trade_id,
                    int(trade_row["version"]),
                ),
            )
            if update_trade.rowcount != 1:
                raise ConcurrentUpdateError("Paper trade changed while recording exit.")
            if int(trade_row["quantity"]) == 2 * int(trade_row["lot_size"]):
                lot_rows = connection.execute(
                    "SELECT lot_number, quantity, reason FROM mission04_lot_exits "
                    "WHERE trade_id = ?", (command.trade_id,),
                ).fetchall()
                existing_lots = {int(row["lot_number"]) for row in lot_rows}
                if existing_lots not in (set(), {1}):
                    raise RepositoryError("Invalid persisted Mission 04 lot exits.")
                if lot_rows and (
                    lot_rows[0]["reason"] != "TARGET_50"
                    or lot_rows[0]["quantity"] != trade_row["lot_size"]
                ):
                    raise RepositoryError("Invalid first-lot exit.")
                for lot_number in (1, 2):
                    if lot_number in existing_lots:
                        continue
                    if command.reason is ExitReason.TARGET:
                        reason = (
                            "TRAILING_30" if command.payload.get("trailing_floor")
                            else ("TARGET_50" if lot_number == 1 else "TARGET_100")
                        )
                    else:
                        reason = command.reason.value
                    connection.execute(
                        "INSERT INTO mission04_lot_exits "
                        "(trade_id, lot_number, quantity, exit_price, exit_at, reason, spot_price) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (command.trade_id, lot_number, int(trade_row["lot_size"]),
                         command.exit_price, utc_iso(command.exit_at), reason,
                         command.payload.get("spot_cmp")),
                    )
                    self._queue_lot_alerts(
                        connection, _trade_from_row(trade_row), command.exit_at,
                        lot_numbers=(lot_number,), exit_price=command.exit_price,
                        exit_spot=command.payload.get("spot_cmp"), exit_reason=reason,
                    )
            else:
                self._queue_lot_alerts(
                    connection, _trade_from_row(trade_row), command.exit_at,
                    lot_numbers=(1,), exit_price=command.exit_price,
                    exit_spot=command.payload.get("spot_cmp"), exit_reason=command.reason.value,
                )
            if reversal is not None:
                self._insert_trade(connection, reversal.trade)
                self._insert_snapshot(connection, reversal.snapshot)
                self._insert_trade_event(connection, reversal.event)
                self._queue_lot_alerts(connection, reversal.trade, reversal.event.occurred_at)
            update_session = connection.execute(
                """
                UPDATE trading_sessions
                SET state = ?, version = version + 1, updated_at = ?, finished_at = ?
                WHERE session_id = ? AND version = ? AND state = 'POSITION_OPEN'
                """,
                (
                    "POSITION_OPEN" if reversal is not None else "DAY_COMPLETE",
                    utc_iso(command.exit_at),
                    None if reversal is not None else utc_iso(command.exit_at),
                    trade_row["session_id"],
                    int(session_row["version"]),
                ),
            )
            if update_session.rowcount != 1:
                raise ConcurrentUpdateError("Trading session changed while recording exit.")
        return True

    def lot_exits(self, trade_id: str) -> tuple[LotExit, ...]:
        with self.database.connection(read_only=True) as connection:
            rows = connection.execute(
                "SELECT exits.*, trade.lot_size, trade.entry_at FROM mission04_lot_exits exits "
                "JOIN paper_trades trade ON trade.trade_id = exits.trade_id "
                "WHERE exits.trade_id = ? ORDER BY exits.lot_number",
                (trade_id,),
            ).fetchall()
        if (
            tuple(int(row["lot_number"]) for row in rows) not in ((), (1,), (1, 2))
            or any(
                row["quantity"] != row["lot_size"] or row["exit_at"] < row["entry_at"]
                for row in rows
            )
            or (len(rows) == 1 and rows[0]["reason"] != "TARGET_50")
        ):
            raise RepositoryError("Persisted Mission 04 lot exits are inconsistent.")
        return tuple(
            LotExit(
                lot_number=int(row["lot_number"]), quantity=int(row["quantity"]),
                exit_price=float(row["exit_price"]), exit_at=parse_utc(row["exit_at"]),
                reason=row["reason"],
                spot_price=float(row["spot_price"]) if row["spot_price"] is not None else None,
            )
            for row in rows
        )

    def record_first_lot_target(
        self, trade: PaperTrade, *, exit_price: float, spot_price: float,
        exit_at: datetime, observed_at: datetime, lease: WorkerLease,
    ) -> bool:
        require_aware(exit_at, "exit_at")
        require_aware(observed_at, "observed_at")
        if trade.quantity != 2 * trade.contract.lot_size or trade.spot_entry_price is None:
            raise ValueError("A two-lot spot-target trade is required.")
        profit = Decimal(str(spot_price)) - Decimal(str(trade.spot_entry_price))
        if trade.direction is Direction.SHORT:
            profit = -profit
        if profit < 50 or not math.isfinite(exit_price) or exit_price <= 0:
            raise ValueError("First-lot target or futures exit quote is invalid.")
        if not trade.entry_at < observed_at <= exit_at or exit_at.astimezone(ZoneInfo("Asia/Kolkata")).time() >= time(15):
            raise ValueError("First-lot exit is outside the eligible position window.")
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ?", (trade.trade_id,)
            ).fetchone()
            if row is None or row["status"] != "OPEN" or _trade_from_row(row) != trade:
                raise ConcurrentUpdateError("Trade changed while closing the first lot.")
            prior = connection.execute(
                "SELECT * FROM mission04_lot_exits WHERE trade_id = ?",
                (trade.trade_id,),
            ).fetchall()
            if prior:
                raise ConcurrentUpdateError("A lot exit is already recorded.")
            connection.execute(
                "INSERT INTO mission04_lot_exits "
                "(trade_id, lot_number, quantity, exit_price, exit_at, reason, spot_price) "
                "VALUES (?, 1, ?, ?, ?, 'TARGET_50', ?)",
                (trade.trade_id, trade.contract.lot_size, exit_price, utc_iso(exit_at), spot_price),
            )
            connection.execute(
                "INSERT INTO mission04_trailing_peaks (trade_id, spot_price, observed_at) "
                "VALUES (?, ?, ?)",
                (trade.trade_id, spot_price, utc_iso(observed_at)),
            )
            self._queue_lot_alerts(
                connection, trade, exit_at, lot_numbers=(1,), exit_price=exit_price,
                exit_spot=spot_price, exit_reason="TARGET_50",
            )
            sequence = int(connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM trade_events WHERE trade_id = ?",
                (trade.trade_id,),
            ).fetchone()[0])
            key = f"mission04:first-lot-target:{trade.trade_id}"
            self._insert_trade_event(connection, TradeEvent(
                event_id=str(uuid5(NAMESPACE_URL, key)), trade_id=trade.trade_id,
                sequence=sequence, idempotency_key=key,
                event_type=TradeEventType.EXIT_CONDITION_OBSERVED, occurred_at=exit_at,
                payload={"condition": "TARGET_50", "lot_number": 1,
                         "quantity": trade.contract.lot_size, "exit_price": exit_price,
                         "spot_price": spot_price},
            ))
            self._insert_system_event(connection, SystemEvent(
                event_id=str(uuid5(NAMESPACE_URL, f"mission04:execution-event:{key}")),
                session_id=trade.session_id, idempotency_key=key,
                event_type="FIRST_LOT_TARGET_REACHED", severity=EventSeverity.INFO,
                occurred_at=exit_at,
                payload={"trade_id": trade.trade_id, "lot_number": 1,
                         "quantity": trade.contract.lot_size,
                         "spot_cmp": spot_price, "exit_price": exit_price},
            ))
        return True

    def _queue_lot_alerts(
        self, connection: sqlite3.Connection, trade: PaperTrade, occurred_at: datetime, *,
        lot_numbers: tuple[int, ...] | None = None, exit_price: float | None = None,
        exit_spot: float | None = None, exit_reason: str | None = None,
    ) -> None:
        lot_count = trade.quantity // trade.contract.lot_size
        if lot_numbers is None:
            lot_numbers = tuple(range(1, lot_count + 1))
        strategy = connection.execute(
            "SELECT strategy_version FROM trading_sessions WHERE session_id = ?",
            (trade.session_id,),
        ).fetchone()
        if strategy is None:
            raise RepositoryError("Cannot queue a lot alert without its session.")
        is_intrabar_stop = strategy["strategy_version"] == "mission04-intrabar-v1"
        for number in lot_numbers:
            target = trade.target_price
            if lot_count == 2 and number == 1 and trade.spot_entry_price is not None:
                target = float(Decimal(str(trade.spot_entry_price)) + (
                    Decimal("50") if trade.direction is Direction.LONG else Decimal("-50")
                ))
            action = "EXIT" if exit_price is not None else "ENTRY"
            key = f"{self.worker_lease_name}:lot-alert:{trade.trade_id}:{number}:{action}"
            stop_loss = (
                "Opposite HA/DWMA breakout" if is_intrabar_stop
                else "Two consecutive opposite regular spot candles"
            )
            if is_intrabar_stop and lot_count == 2 and number == 2:
                stop_loss += "; 30-point spot trail after +50"
            payload = {
                "trade_id": trade.trade_id, "lot_number": number,
                "contract": trade.contract.tradingsymbol, "direction": trade.direction.value,
                "quantity": trade.contract.lot_size, "entry_at": utc_iso(trade.entry_at),
                "entry_spot": trade.spot_entry_price, "entry_price": trade.entry_price,
                "target": target, "target_basis": trade.target_basis,
                "stop_loss": stop_loss,
            }
            if exit_price is not None:
                points = Decimal(str(exit_price)) - Decimal(str(trade.entry_price))
                if trade.direction is Direction.SHORT:
                    points = -points
                payload.update({
                    "exit_at": utc_iso(occurred_at), "exit_spot": exit_spot,
                    "exit_price": exit_price, "exit_reason": exit_reason,
                    "gross_pnl": str(points * trade.contract.lot_size),
                })
            self._insert_system_event(connection, SystemEvent(
                event_id=str(uuid5(NAMESPACE_URL, key)), session_id=trade.session_id,
                idempotency_key=key, event_type=f"PAPER_LOT_{action}",
                severity=EventSeverity.INFO, occurred_at=occurred_at, payload=payload,
            ))

    def trailing_peak(self, trade_id: str) -> TrailingPeak | None:
        with self.database.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT spot_price, observed_at FROM mission04_trailing_peaks WHERE trade_id = ?",
                (trade_id,),
            ).fetchone()
        if row is None:
            return None
        return TrailingPeak(float(row["spot_price"]), parse_utc(row["observed_at"]))

    def record_trailing_peak(
        self, trade: PaperTrade, *, spot_price: float, observed_at: datetime,
        lease: WorkerLease,
    ) -> None:
        require_aware(observed_at, "observed_at")
        if not math.isfinite(spot_price) or spot_price <= 0:
            raise ValueError("Trailing peak must be finite and positive.")
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            row = connection.execute(
                "SELECT p.spot_price, p.observed_at, t.status, t.direction "
                "FROM mission04_trailing_peaks p JOIN paper_trades t ON t.trade_id = p.trade_id "
                "WHERE p.trade_id = ?",
                (trade.trade_id,),
            ).fetchone()
            if row is None or row["status"] != "OPEN" or row["direction"] != trade.direction.value:
                raise RepositoryError("An open trade with a verified trailing peak is required.")
            previous = Decimal(str(row["spot_price"]))
            current = Decimal(str(spot_price))
            better = current > previous if trade.direction is Direction.LONG else current < previous
            if better:
                if utc_iso(observed_at) < row["observed_at"]:
                    raise RepositoryError("A trailing peak cannot precede the previous peak.")
                connection.execute(
                    "UPDATE mission04_trailing_peaks SET spot_price = ?, observed_at = ? "
                    "WHERE trade_id = ?",
                    (spot_price, utc_iso(observed_at), trade.trade_id),
                )

    def mark_trade_recovery_required(
        self,
        trade_id: str,
        *,
        event_id: str,
        idempotency_key: str,
        occurred_at: datetime,
        reason: str,
        lease: WorkerLease,
    ) -> bool:
        if not event_id.strip() or not idempotency_key.strip() or not reason.strip():
            raise ValueError("Recovery event identity and reason are required.")
        event_time = utc_iso(occurred_at)
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            prior = connection.execute(
                "SELECT * FROM trade_events WHERE idempotency_key = ? OR event_id = ?",
                (idempotency_key, event_id),
            ).fetchone()
            if prior is not None:
                if (
                    prior["trade_id"] == trade_id
                    and prior["event_id"] == event_id
                    and prior["idempotency_key"] == idempotency_key
                    and prior["event_type"] == TradeEventType.RECOVERY_REQUIRED.value
                    and prior["payload_json"] == safe_json_dumps({"reason": reason})
                    and prior["occurred_at"] == event_time
                ):
                    return False
                raise IdempotencyConflictError("Recovery event identity was reused.")
            trade_row = connection.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ?",
                (trade_id,),
            ).fetchone()
            if trade_row is None:
                raise KeyError(f"Unknown paper trade: {trade_id}")
            if TradeState(trade_row["status"]) is not TradeState.OPEN:
                raise TradeNotOpenError("Only an open trade can enter recovery-required state.")
            session_row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (trade_row["session_id"],),
            ).fetchone()
            if session_row is None or SessionState(session_row["state"]) is not SessionState.POSITION_OPEN:
                raise InvalidStateTransitionError("Trade session is not in POSITION_OPEN.")
            sequence = int(
                connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM trade_events WHERE trade_id = ?",
                    (trade_id,),
                ).fetchone()[0]
            )
            self._insert_trade_event(
                connection,
                TradeEvent(
                    event_id=event_id,
                    trade_id=trade_id,
                    sequence=sequence,
                    idempotency_key=idempotency_key,
                    event_type=TradeEventType.RECOVERY_REQUIRED,
                    occurred_at=occurred_at,
                    payload={"reason": reason},
                ),
            )
            update_trade = connection.execute(
                """
                UPDATE paper_trades
                SET status = 'RECOVERY_REQUIRED', version = version + 1, updated_at = ?
                WHERE trade_id = ? AND status = 'OPEN' AND version = ?
                """,
                (event_time, trade_id, int(trade_row["version"])),
            )
            update_session = connection.execute(
                """
                UPDATE trading_sessions
                SET state = 'RECOVERY_REQUIRED', version = version + 1, updated_at = ?
                WHERE session_id = ? AND state = 'POSITION_OPEN' AND version = ?
                """,
                (
                    event_time,
                    trade_row["session_id"],
                    int(session_row["version"]),
                ),
            )
            if update_trade.rowcount != 1 or update_session.rowcount != 1:
                raise ConcurrentUpdateError("Recovery-required transition compare-and-set failed.")
        return True

    def restore_trade_after_recovery(
        self,
        trade_id: str,
        *,
        verification_event: SystemEvent,
        lease: WorkerLease,
    ) -> bool:
        if verification_event.event_type != "RECOVERY_VERIFIED":
            raise ValueError("Recovery verification requires a RECOVERY_VERIFIED event.")
        event_time = utc_iso(verification_event.occurred_at)
        with self.database.transaction() as connection:
            self._assert_current_lease(connection, lease)
            trade_row = connection.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ?",
                (trade_id,),
            ).fetchone()
            if trade_row is None:
                raise KeyError(f"Unknown paper trade: {trade_id}")
            if verification_event.session_id != trade_row["session_id"]:
                raise RepositoryError("Recovery event does not match the trade session.")
            session_row = connection.execute(
                "SELECT * FROM trading_sessions WHERE session_id = ?",
                (trade_row["session_id"],),
            ).fetchone()
            if session_row is None:
                raise RepositoryError("Recovery requires an existing trading session.")
            prior_event = connection.execute(
                "SELECT * FROM system_events WHERE idempotency_key = ? OR event_id = ?",
                (verification_event.idempotency_key, verification_event.event_id),
            ).fetchone()
            if prior_event is not None:
                if (
                    prior_event["event_id"] == verification_event.event_id
                    and prior_event["idempotency_key"] == verification_event.idempotency_key
                    and prior_event["session_id"] == verification_event.session_id
                    and prior_event["event_type"] == verification_event.event_type
                    and prior_event["severity"] == verification_event.severity.value
                    and prior_event["occurred_at"] == event_time
                    and prior_event["payload_json"] == safe_json_dumps(verification_event.payload)
                    and TradeState(trade_row["status"]) is TradeState.OPEN
                    and SessionState(session_row["state"]) is SessionState.POSITION_OPEN
                ):
                    return False
                raise IdempotencyConflictError("Recovery verification event identity was reused.")
            if TradeState(trade_row["status"]) is not TradeState.RECOVERY_REQUIRED:
                raise TradeNotOpenError("Trade is not awaiting recovery verification.")
            if SessionState(session_row["state"]) is not SessionState.RECOVERY_REQUIRED:
                raise InvalidStateTransitionError(
                    "Trading session is not awaiting recovery verification."
                )
            self._insert_system_event(connection, verification_event)
            update_trade = connection.execute(
                """
                UPDATE paper_trades
                SET status = 'OPEN', version = version + 1, updated_at = ?
                WHERE trade_id = ? AND status = 'RECOVERY_REQUIRED' AND version = ?
                """,
                (event_time, trade_id, int(trade_row["version"])),
            )
            update_session = connection.execute(
                """
                UPDATE trading_sessions
                SET state = 'POSITION_OPEN', reason = NULL, version = version + 1,
                    updated_at = ?
                WHERE session_id = ? AND state = 'RECOVERY_REQUIRED' AND version = ?
                """,
                (
                    event_time,
                    trade_row["session_id"],
                    int(session_row["version"]),
                ),
            )
            if update_trade.rowcount != 1 or update_session.rowcount != 1:
                raise ConcurrentUpdateError("Recovery verification compare-and-set failed.")
        return True

    def _assert_current_lease(
        self,
        connection: sqlite3.Connection,
        lease: WorkerLease,
    ) -> None:
        row = connection.execute(
            "SELECT owner_id, fencing_token, expires_at, released_at "
            "FROM worker_leases WHERE lease_name = ?",
            (lease.lease_name,),
        ).fetchone()
        at_text = utc_iso(self._clock())
        if (
            row is None
            or row["owner_id"] != lease.owner_id
            or int(row["fencing_token"]) != lease.fencing_token
            or row["released_at"] is not None
            or row["expires_at"] <= at_text
        ):
            raise StaleWorkerLeaseError("Worker lease is expired or has been superseded.")

    @staticmethod
    def _insert_trade(connection: sqlite3.Connection, trade: PaperTrade) -> None:
        contract = trade.contract
        connection.execute(
            """
            INSERT INTO paper_trades (
                trade_id, session_id, trading_date, signal_id, direction, status,
                futures_exchange, futures_segment, futures_instrument_type,
                futures_underlying, futures_symbol, futures_token, futures_expiry,
                lot_size, quantity, master_fetched_at, master_fingerprint,
                entry_price, entry_at, target_price, exit_price, exit_at, exit_reason,
                version, created_at, updated_at, target_basis, spot_entry_price
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?)
            """,
            (
                trade.trade_id,
                trade.session_id,
                trade.trading_date.isoformat(),
                trade.signal_id,
                trade.direction.value,
                trade.state.value,
                contract.exchange,
                contract.segment,
                contract.instrument_type,
                contract.underlying,
                contract.tradingsymbol,
                contract.instrument_token,
                contract.expiry.isoformat(),
                contract.lot_size,
                trade.quantity,
                utc_iso(contract.master_fetched_at),
                contract.master_fingerprint,
                trade.entry_price,
                utc_iso(trade.entry_at),
                trade.target_price,
                trade.version,
                utc_iso(trade.created_at),
                utc_iso(trade.updated_at),
                trade.target_basis,
                trade.spot_entry_price,
            ),
        )

    @staticmethod
    def _insert_snapshot(connection: sqlite3.Connection, snapshot: MarketSnapshot) -> None:
        connection.execute(
            """
            INSERT INTO market_snapshots (
                snapshot_id, session_id, trade_id, role, instrument_token, sampled_at,
                source_at, last_price, freshness, source, idempotency_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.snapshot_id,
                snapshot.session_id,
                snapshot.trade_id,
                snapshot.role.value,
                snapshot.instrument_token,
                utc_iso(snapshot.sampled_at),
                _optional_timestamp(snapshot.source_at),
                snapshot.last_price,
                snapshot.freshness,
                snapshot.source,
                snapshot.idempotency_key,
            ),
        )

    @staticmethod
    def _insert_trade_event(connection: sqlite3.Connection, event: TradeEvent) -> None:
        connection.execute(
            """
            INSERT INTO trade_events (
                event_id, trade_id, sequence, idempotency_key, event_type, occurred_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.trade_id,
                event.sequence,
                event.idempotency_key,
                event.event_type.value,
                utc_iso(event.occurred_at),
                safe_json_dumps(event.payload),
            ),
        )

    @staticmethod
    def _insert_system_event(connection: sqlite3.Connection, event: SystemEvent) -> None:
        connection.execute(
            """
            INSERT INTO system_events (
                event_id, session_id, idempotency_key, event_type, severity,
                occurred_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.session_id,
                event.idempotency_key,
                event.event_type,
                event.severity.value,
                utc_iso(event.occurred_at),
                safe_json_dumps(event.payload),
            ),
        )


def _validate_page(limit: int, offset: int) -> None:
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100.")
    if offset < 0:
        raise ValueError("offset cannot be negative.")


def _optional_timestamp(value: datetime | None) -> str | None:
    return utc_iso(value) if value is not None else None


def _candle_hash(candle: SpotCandle) -> str:
    content = json.dumps(
        {
            "instrument_token": candle.instrument_token,
            "interval": candle.interval,
            "candle_open_at": utc_iso(candle.candle_open_at),
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "volume": candle.volume,
            "api_timestamp": (
                candle.api_timestamp.isoformat()
                if candle.api_timestamp is not None
                else None
            ),
        },
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(content).hexdigest()


def _evaluation_row_matches(row: sqlite3.Row, values: tuple[Any, ...]) -> bool:
    # Keep the first creation timestamp; retries can arrive on a later clock tick.
    return tuple(row[key] for key in (
        "evaluation_id", "session_id", "candle_b_close_at", "strategy_version",
        "result", "evaluation_json",
    )) == values[:-1]


def _signal_from_row(row: sqlite3.Row, signal_type: type[Signal] = Signal) -> Signal:
    if signal_type is Signal and row["strategy_version"] == "mission04-intrabar-v1":
        from app.mission04.models import IntrabarSignal
        signal_type = IntrabarSignal
    return signal_type(
        signal_id=row["signal_id"],
        evaluation_id=row["evaluation_id"],
        session_id=row["session_id"],
        direction=Direction(row["direction"]),
        candle_a_open_at=_parse_required(row["candle_a_open_at"]),
        candle_b_open_at=_parse_required(row["candle_b_open_at"]),
        opportunity_at=_parse_required(row["opportunity_at"]),
        strategy_version=row["strategy_version"],
        values=json_load_object(row["values_json"]),
        created_at=_parse_required(row["created_at"]),
    )


def _evaluation_identity_row(
    connection: sqlite3.Connection,
    values: tuple[Any, ...],
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT * FROM scan_evaluations
        WHERE evaluation_id = ? OR
            (session_id = ? AND candle_b_close_at = ? AND strategy_version = ?)
        """,
        values[:1] + values[1:4],
    ).fetchone()


def _signal_row_matches(row: sqlite3.Row, values: tuple[Any, ...]) -> bool:
    return tuple(row[key] for key in (
        "signal_id", "evaluation_id", "session_id", "direction", "candle_a_open_at",
        "candle_b_open_at", "opportunity_at", "strategy_version", "values_json",
    )) == values[:-1]


def _signal_identity_row(
    connection: sqlite3.Connection,
    values: tuple[Any, ...],
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT * FROM signals
        WHERE signal_id = ? OR evaluation_id = ? OR
            (session_id = ? AND opportunity_at = ? AND strategy_version = ?)
        """,
        (values[0], values[1], values[2], values[6], values[7]),
    ).fetchone()


def _paper_entry_rows_match(
    trade_row: sqlite3.Row,
    event_row: sqlite3.Row,
    snapshot_row: sqlite3.Row,
    trade: PaperTrade,
    event: TradeEvent,
    snapshot: MarketSnapshot,
) -> bool:
    contract = trade.contract
    expected_trade = (
        trade.trade_id,
        trade.session_id,
        trade.trading_date.isoformat(),
        trade.signal_id,
        trade.direction.value,
        trade.state.value,
        contract.exchange,
        contract.segment,
        contract.instrument_type,
        contract.underlying,
        contract.tradingsymbol,
        contract.instrument_token,
        contract.expiry.isoformat(),
        contract.lot_size,
        trade.quantity,
        utc_iso(contract.master_fetched_at),
        contract.master_fingerprint,
        trade.entry_price,
        utc_iso(trade.entry_at),
        trade.target_price,
        None,
        None,
        None,
        trade.version,
        utc_iso(trade.created_at),
        utc_iso(trade.updated_at),
    )
    expected_event = (
        event.event_id,
        event.trade_id,
        event.sequence,
        event.idempotency_key,
        event.event_type.value,
        utc_iso(event.occurred_at),
        safe_json_dumps(event.payload),
    )
    expected_snapshot = (
        snapshot.snapshot_id,
        snapshot.session_id,
        snapshot.trade_id,
        snapshot.role.value,
        snapshot.instrument_token,
        utc_iso(snapshot.sampled_at),
        _optional_timestamp(snapshot.source_at),
        snapshot.last_price,
        snapshot.freshness,
        snapshot.source,
        snapshot.idempotency_key,
    )
    return (
        tuple(trade_row[key] for key in (
            "trade_id", "session_id", "trading_date", "signal_id", "direction", "status",
            "futures_exchange", "futures_segment", "futures_instrument_type",
            "futures_underlying", "futures_symbol", "futures_token", "futures_expiry",
            "lot_size", "quantity", "master_fetched_at", "master_fingerprint",
            "entry_price", "entry_at", "target_price", "exit_price", "exit_at",
            "exit_reason", "version", "created_at", "updated_at",
        )) == expected_trade
        and tuple(event_row[key] for key in (
            "event_id", "trade_id", "sequence", "idempotency_key", "event_type",
            "occurred_at", "payload_json",
        )) == expected_event
        and tuple(snapshot_row[key] for key in (
            "snapshot_id", "session_id", "trade_id", "role", "instrument_token",
            "sampled_at", "source_at", "last_price", "freshness", "source",
            "idempotency_key",
        )) == expected_snapshot
    )


def _persistence_original_time(
    connection: sqlite3.Connection,
    entity_type: PersistenceEntityType,
    entity_id: str,
    existing_row: sqlite3.Row | None,
    input_time: datetime,
) -> datetime:
    entity_column = (
        "evaluation_id"
        if entity_type is PersistenceEntityType.EVALUATION
        else "signal_id"
    )
    prior = connection.execute(
        """
        SELECT original_event_at FROM persistence_attempts
        WHERE entity_type = ? AND entity_id = ?
        ORDER BY retry_number LIMIT 1
        """,
        (entity_type.value, entity_id),
    ).fetchone()
    if prior is not None:
        return _parse_required(prior["original_event_at"])
    if existing_row is not None and existing_row[entity_column] == entity_id:
        return _parse_required(existing_row["created_at"])
    return input_time


def _next_persistence_attempt_number(
    connection: sqlite3.Connection,
    entity_type: PersistenceEntityType,
    entity_id: str,
    *,
    entity_exists: bool,
) -> int:
    row = connection.execute(
        """
        SELECT MAX(retry_number) AS retry_number FROM persistence_attempts
        WHERE entity_type = ? AND entity_id = ?
        """,
        (entity_type.value, entity_id),
    ).fetchone()
    if row["retry_number"] is None:
        return 1 if entity_exists else 0
    return int(row["retry_number"]) + 1


def _insert_persistence_attempt(
    connection: sqlite3.Connection,
    entity_type: PersistenceEntityType,
    entity_id: str,
    original_event_at: datetime,
    attempted_at: str,
    retry_number: int,
    outcome: PersistenceAttemptOutcome,
    error_classification: PersistenceErrorClass | None,
) -> None:
    event_id = str(
        uuid5(
            NAMESPACE_URL,
            f"mission04:persistence:{entity_type.value}:{entity_id}:{retry_number}",
        )
    )
    connection.execute(
        """
        INSERT INTO persistence_attempts (
            event_id, entity_type, entity_id, original_event_at, attempted_at,
            attempt_type, outcome, retry_number, error_classification
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            entity_type.value,
            entity_id,
            utc_iso(original_event_at),
            attempted_at,
            PersistenceAttemptType.INITIAL.value
            if retry_number == 0
            else PersistenceAttemptType.RETRY.value,
            outcome.value,
            retry_number,
            error_classification.value if error_classification is not None else None,
        ),
    )


def _persistence_attempt_from_row(row: sqlite3.Row) -> PersistenceAttempt:
    return PersistenceAttempt(
        event_id=row["event_id"],
        entity_type=PersistenceEntityType(row["entity_type"]),
        entity_id=row["entity_id"],
        original_event_at=_parse_required(row["original_event_at"]),
        attempted_at=_parse_required(row["attempted_at"]),
        attempt_type=PersistenceAttemptType(row["attempt_type"]),
        outcome=PersistenceAttemptOutcome(row["outcome"]),
        retry_number=int(row["retry_number"]),
        error_classification=(
            PersistenceErrorClass(row["error_classification"])
            if row["error_classification"] is not None
            else None
        ),
    )


def _session_from_row(row: sqlite3.Row) -> TradingSession:
    lifecycle = (
        Mission04LifecycleState(row["lifecycle_state"])
        if "lifecycle_state" in row.keys()
        else Mission04LifecycleState.WAITING_FOR_SESSION
    )
    return TradingSession(
        session_id=row["session_id"],
        trading_date=date.fromisoformat(row["trading_date"]),
        state=SessionState(row["state"]),
        calendar_version=row["calendar_version"],
        auth_epoch=row["auth_epoch"],
        auth_baseline_at=_parse_optional(row["auth_baseline_at"]),
        last_entry_candle_close_at=_parse_optional(row["last_entry_candle_close_at"]),
        strategy_version=row["strategy_version"],
        started_at=_parse_optional(row["started_at"]),
        finished_at=_parse_optional(row["finished_at"]),
        reason=row["reason"],
        version=int(row["version"]),
        created_at=_parse_required(row["created_at"]),
        updated_at=_parse_required(row["updated_at"]),
        lifecycle_state=lifecycle,
    )


def _contract_from_row(row: sqlite3.Row) -> SelectedFuturesContract:
    return SelectedFuturesContract(
        exchange=row["futures_exchange"],
        segment=row["futures_segment"],
        instrument_type=row["futures_instrument_type"],
        underlying=row["futures_underlying"],
        tradingsymbol=row["futures_symbol"],
        instrument_token=int(row["futures_token"]),
        expiry=date.fromisoformat(row["futures_expiry"]),
        lot_size=int(row["lot_size"]),
        master_fetched_at=_parse_required(row["master_fetched_at"]),
        master_fingerprint=row["master_fingerprint"],
    )


def _trade_from_row(row: sqlite3.Row) -> PaperTrade:
    reason = ExitReason(row["exit_reason"]) if row["exit_reason"] is not None else None
    return PaperTrade(
        trade_id=row["trade_id"],
        session_id=row["session_id"],
        trading_date=date.fromisoformat(row["trading_date"]),
        signal_id=row["signal_id"],
        direction=Direction(row["direction"]),
        state=TradeState(row["status"]),
        contract=_contract_from_row(row),
        quantity=int(row["quantity"]),
        entry_price=float(row["entry_price"]),
        entry_at=_parse_required(row["entry_at"]),
        target_price=float(row["target_price"]),
        exit_price=float(row["exit_price"]) if row["exit_price"] is not None else None,
        exit_at=_parse_optional(row["exit_at"]),
        exit_reason=reason,
        version=int(row["version"]),
        created_at=_parse_required(row["created_at"]),
        updated_at=_parse_required(row["updated_at"]),
        target_basis=row["target_basis"],
        spot_entry_price=(
            float(row["spot_entry_price"])
            if row["spot_entry_price"] is not None
            else None
        ),
    )


def _candle_from_row(row: sqlite3.Row) -> SpotCandle:
    return SpotCandle(
        candle_id=row["candle_id"],
        instrument_token=int(row["instrument_token"]),
        interval=row["interval"],
        candle_open_at=_parse_required(row["candle_open_at"]),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row["volume"]) if row["volume"] is not None else None,
        source=row["source"],
        received_at=_parse_required(row["received_at"]),
        api_timestamp=_parse_api_timestamp(row["api_timestamp"]),
    )


def _market_snapshot_from_row(row: sqlite3.Row) -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id=row["snapshot_id"],
        session_id=row["session_id"],
        trade_id=row["trade_id"],
        role=MarketRole(row["role"]),
        instrument_token=int(row["instrument_token"]),
        sampled_at=_parse_required(row["sampled_at"]),
        source_at=_parse_optional(row["source_at"]),
        last_price=float(row["last_price"]),
        freshness=row["freshness"],
        source=row["source"],
        idempotency_key=row["idempotency_key"],
    )


def _trade_event_from_row(row: sqlite3.Row) -> TradeEvent:
    return TradeEvent(
        event_id=row["event_id"],
        trade_id=row["trade_id"],
        sequence=int(row["sequence"]),
        idempotency_key=row["idempotency_key"],
        event_type=TradeEventType(row["event_type"]),
        occurred_at=_parse_required(row["occurred_at"]),
        payload=json_load_object(row["payload_json"]),
    )


def _system_event_from_row(row: sqlite3.Row) -> SystemEvent:
    return SystemEvent(
        event_id=row["event_id"],
        session_id=row["session_id"],
        idempotency_key=row["idempotency_key"],
        event_type=row["event_type"],
        severity=EventSeverity(row["severity"]),
        occurred_at=_parse_required(row["occurred_at"]),
        payload=json_load_object(row["payload_json"]),
    )


def _parse_required(value: str) -> datetime:
    from app.mission04.models import parse_utc

    return parse_utc(value)


def _parse_optional(value: str | None) -> datetime | None:
    return _parse_required(value) if value is not None else None


def _parse_api_timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith("Z") else value
        )
        require_aware(parsed, "api_timestamp")
    except (TypeError, ValueError) as exc:
        raise RepositoryError("Persisted API candle timestamp is invalid.") from exc
    return parsed


def _scheduler_task_from_row(row: sqlite3.Row) -> SchedulerTask:
    return SchedulerTask(
        task_key=row["task_key"],
        trading_date=date.fromisoformat(row["trading_date"]),
        task_name=row["task_name"],
        status=SchedulerTaskStatus(row["status"]),
        scheduled_at=_parse_required(row["scheduled_at"]),
        last_attempt_at=_parse_optional(row["last_attempt_at"]),
        completed_at=_parse_optional(row["completed_at"]),
        attempt_count=int(row["attempt_count"]),
        payload=json_load_object(row["payload_json"]),
    )
