from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
import json
import math
from typing import Any, Mapping, TypeAlias
from zoneinfo import ZoneInfo


JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
_IST = ZoneInfo("Asia/Kolkata")


class SessionState(str, Enum):
    CALENDAR_CHECK = "CALENDAR_CHECK"
    WAITING_AUTH = "WAITING_AUTH"
    ARMED = "ARMED"
    SCANNING = "SCANNING"
    POSITION_OPEN = "POSITION_OPEN"
    NO_TRADE = "NO_TRADE"
    DAY_COMPLETE = "DAY_COMPLETE"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    BLOCKED = "BLOCKED"


class Mission04LifecycleState(str, Enum):
    WAITING_FOR_SESSION = "WAITING_FOR_SESSION"
    CALENDAR_VALIDATION = "CALENDAR_VALIDATION"
    WAITING_FOR_AUTH = "WAITING_FOR_AUTH"
    SESSION_ARMED = "SESSION_ARMED"
    SCANNING = "SCANNING"
    POSITION_OPEN = "POSITION_OPEN"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    DAY_COMPLETE = "DAY_COMPLETE"
    NO_TRADE = "NO_TRADE"
    DAY_LOCKED = "DAY_LOCKED"
    ERROR = "ERROR"


class SchedulerTaskStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class TradeState(str, Enum):
    OPEN = "OPEN"
    CLOSED_TARGET = "CLOSED_TARGET"
    CLOSED_STOP_LOSS = "CLOSED_STOP_LOSS"
    CLOSED_SQUARE_OFF = "CLOSED_SQUARE_OFF"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class EvaluationResult(str, Enum):
    NO_SIGNAL = "NO_SIGNAL"
    LONG = "LONG"
    SHORT = "SHORT"
    DATA_INVALID = "DATA_INVALID"


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class MarketRole(str, Enum):
    SPOT = "SPOT"
    FUTURES = "FUTURES"


class EventSeverity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class PersistenceEntityType(str, Enum):
    EVALUATION = "EVALUATION"
    SIGNAL = "SIGNAL"


class PersistenceAttemptType(str, Enum):
    INITIAL = "INITIAL"
    RETRY = "RETRY"


class PersistenceAttemptOutcome(str, Enum):
    SUCCESS = "SUCCESS"
    DUPLICATE = "DUPLICATE"
    FAILURE = "FAILURE"


class PersistenceErrorClass(str, Enum):
    DATABASE_INTEGRITY = "DATABASE_INTEGRITY"
    DATABASE_ERROR = "DATABASE_ERROR"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    MISSING_PARENT = "MISSING_PARENT"
    VALIDATION_ERROR = "VALIDATION_ERROR"


class TradeEventType(str, Enum):
    PAPER_ENTRY = "PAPER_ENTRY"
    EXIT_CONDITION_OBSERVED = "EXIT_CONDITION_OBSERVED"
    PAPER_EXIT = "PAPER_EXIT"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class ExitReason(str, Enum):
    SQUARE_OFF = "SQUARE_OFF"
    STOP_LOSS = "STOP_LOSS"
    TARGET = "TARGET"


@dataclass(frozen=True)
class SelectedFuturesContract:
    exchange: str
    segment: str
    instrument_type: str
    underlying: str
    tradingsymbol: str
    instrument_token: int
    expiry: date
    lot_size: int
    master_fetched_at: datetime
    master_fingerprint: str

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, str) and value.strip()
            for value in (
                self.exchange,
                self.segment,
                self.instrument_type,
                self.underlying,
                self.tradingsymbol,
                self.master_fingerprint,
            )
        ):
            raise ValueError("Futures contract identity fields are required.")
        if self.instrument_token <= 0:
            raise ValueError("instrument_token must be positive.")
        if self.lot_size <= 0:
            raise ValueError("lot_size must be positive and supplied by the instrument master.")
        if self.exchange != "NFO" or self.segment != "NFO-FUT":
            raise ValueError("Selected futures contract must be an NFO futures instrument.")
        if self.instrument_type != "FUT" or self.underlying != "NIFTY":
            raise ValueError("Selected contract must identify the NIFTY futures underlying.")
        _require_date(self.expiry, "expiry")
        require_aware(self.master_fetched_at, "master_fetched_at")
        object.__setattr__(
            self, "master_fetched_at", self.master_fetched_at.astimezone(_IST)
        )


@dataclass(frozen=True)
class TradingSession:
    session_id: str
    trading_date: date
    state: SessionState
    calendar_version: str | None
    auth_epoch: str | None
    auth_baseline_at: datetime | None
    last_entry_candle_close_at: datetime | None
    strategy_version: str
    started_at: datetime | None
    finished_at: datetime | None
    reason: str | None
    version: int
    created_at: datetime
    updated_at: datetime
    lifecycle_state: Mission04LifecycleState = Mission04LifecycleState.WAITING_FOR_SESSION

    def __post_init__(self) -> None:
        _required_text(self.session_id, "session_id")
        _required_text(self.strategy_version, "strategy_version")
        _require_date(self.trading_date, "trading_date")
        if not isinstance(self.state, SessionState):
            raise TypeError("state must be a SessionState.")
        if not isinstance(self.lifecycle_state, Mission04LifecycleState):
            raise TypeError("lifecycle_state must be a Mission04LifecycleState.")
        for name in (
            "auth_baseline_at",
            "last_entry_candle_close_at",
            "started_at",
            "finished_at",
        ):
            value = getattr(self, name)
            if value is not None:
                require_aware(value, name)
        require_aware(self.created_at, "created_at")
        require_aware(self.updated_at, "updated_at")
        if self.version < 0:
            raise ValueError("version cannot be negative.")


@dataclass(frozen=True)
class SpotCandle:
    candle_id: str
    instrument_token: int
    interval: str
    candle_open_at: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    source: str
    received_at: datetime
    api_timestamp: datetime | None = None

    def __post_init__(self) -> None:
        _required_text(self.candle_id, "candle_id")
        _required_text(self.source, "source")
        if self.instrument_token != 256265:
            raise ValueError("Mission 04 candles require the NIFTY 50 spot token 256265.")
        if self.interval != "15minute":
            raise ValueError("Mission 04 candles must use the 15minute interval.")
        require_aware(self.candle_open_at, "candle_open_at")
        require_aware(self.received_at, "received_at")
        object.__setattr__(self, "candle_open_at", self.candle_open_at.astimezone(_IST))
        object.__setattr__(self, "received_at", self.received_at.astimezone(_IST))
        if self.api_timestamp is not None:
            require_aware(self.api_timestamp, "api_timestamp")
        _validate_ohlc(self.open, self.high, self.low, self.close)
        if self.volume is not None and (not math.isfinite(self.volume) or self.volume < 0):
            raise ValueError("volume must be finite and non-negative.")


@dataclass(frozen=True)
class ScanEvaluation:
    evaluation_id: str
    session_id: str
    candle_b_close_at: datetime
    strategy_version: str
    result: EvaluationResult
    evaluation_data: Mapping[str, Any]
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("evaluation_id", "session_id", "strategy_version"):
            _required_text(getattr(self, name), name)
        if not isinstance(self.result, EvaluationResult):
            raise TypeError("result must be an EvaluationResult.")
        require_aware(self.candle_b_close_at, "candle_b_close_at")
        require_aware(self.created_at, "created_at")
        safe_json_dumps(self.evaluation_data)


@dataclass(frozen=True)
class Signal:
    signal_id: str
    evaluation_id: str
    session_id: str
    direction: Direction
    candle_a_open_at: datetime
    candle_b_open_at: datetime
    opportunity_at: datetime
    strategy_version: str
    values: Mapping[str, Any]
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("signal_id", "evaluation_id", "session_id", "strategy_version"):
            _required_text(getattr(self, name), name)
        if not isinstance(self.direction, Direction):
            raise TypeError("direction must be a Direction.")
        for name in ("candle_a_open_at", "candle_b_open_at", "opportunity_at", "created_at"):
            require_aware(getattr(self, name), name)
            object.__setattr__(
                self, name, getattr(self, name).astimezone(_IST)
            )
        if self.candle_b_open_at - self.candle_a_open_at != timedelta(minutes=15):
            raise ValueError("Signal candles must be consecutive 15-minute bars.")
        self._validate_opportunity()
        safe_json_dumps(self.values)

    def _validate_opportunity(self) -> None:
        if self.opportunity_at - self.candle_b_open_at != timedelta(minutes=15):
            raise ValueError("Signal opportunity must be candle B's 15-minute close.")


class IntrabarSignal(Signal):
    def _validate_opportunity(self) -> None:
        elapsed = self.opportunity_at - self.candle_b_open_at
        if not timedelta(0) <= elapsed < timedelta(minutes=15):
            raise ValueError("Intrabar signal must occur within candle B.")


@dataclass(frozen=True)
class PaperTrade:
    trade_id: str
    session_id: str
    trading_date: date
    signal_id: str
    direction: Direction
    state: TradeState
    contract: SelectedFuturesContract
    quantity: int
    entry_price: float
    entry_at: datetime
    target_price: float
    exit_price: float | None
    exit_at: datetime | None
    exit_reason: ExitReason | None
    version: int
    created_at: datetime
    updated_at: datetime
    target_basis: str = "FUTURES"
    spot_entry_price: float | None = None

    def __post_init__(self) -> None:
        for name in ("trade_id", "session_id", "signal_id"):
            _required_text(getattr(self, name), name)
        _require_date(self.trading_date, "trading_date")
        if not isinstance(self.direction, Direction):
            raise TypeError("direction must be a Direction.")
        if not isinstance(self.state, TradeState):
            raise TypeError("state must be a TradeState.")
        if self.quantity not in (self.contract.lot_size, 2 * self.contract.lot_size):
            raise ValueError("Paper trade quantity must equal one or two recorded lots.")
        _finite_positive(self.entry_price, "entry_price")
        _finite_positive(self.target_price, "target_price")
        if self.target_basis not in {"FUTURES", "SPOT"}:
            raise ValueError("target_basis must identify the target's price source.")
        if self.target_basis == "SPOT":
            if self.spot_entry_price is None:
                raise ValueError("Spot-based targets require the spot entry reference price.")
            _finite_positive(self.spot_entry_price, "spot_entry_price")
            target_reference = self.spot_entry_price
        else:
            if self.spot_entry_price is not None:
                raise ValueError("Legacy futures-based targets cannot contain a spot reference.")
            target_reference = self.entry_price
        expected_target = (
            target_reference + 100
            if self.direction is Direction.LONG
            else target_reference - 100
        )
        if not math.isclose(self.target_price, expected_target, rel_tol=0, abs_tol=1e-9):
            raise ValueError("target_price must be exactly 100 points from its declared basis.")
        for name in ("entry_at", "created_at", "updated_at"):
            require_aware(getattr(self, name), name)
            object.__setattr__(self, name, getattr(self, name).astimezone(_IST))
        exit_fields = (self.exit_price, self.exit_at, self.exit_reason)
        if self.state in (TradeState.OPEN, TradeState.RECOVERY_REQUIRED):
            if any(value is not None for value in exit_fields):
                raise ValueError("Open/recovery-required trades cannot contain exit fields.")
        else:
            if any(value is None for value in exit_fields):
                raise ValueError("Closed trades require exit price, time and reason.")
            _finite_positive(self.exit_price, "exit_price")
            require_aware(self.exit_at, "exit_at")
            object.__setattr__(self, "exit_at", self.exit_at.astimezone(_IST))
            required_reason = {
                TradeState.CLOSED_TARGET: ExitReason.TARGET,
                TradeState.CLOSED_STOP_LOSS: ExitReason.STOP_LOSS,
                TradeState.CLOSED_SQUARE_OFF: ExitReason.SQUARE_OFF,
            }[self.state]
            if self.exit_reason is not required_reason:
                raise ValueError("Closed trade state does not match its exit reason.")
        if self.version < 0:
            raise ValueError("version cannot be negative.")


@dataclass(frozen=True)
class MarketSnapshot:
    snapshot_id: str
    session_id: str
    trade_id: str | None
    role: MarketRole
    instrument_token: int
    sampled_at: datetime
    source_at: datetime | None
    last_price: float
    freshness: str
    source: str
    idempotency_key: str

    def __post_init__(self) -> None:
        for name in ("snapshot_id", "session_id", "freshness", "source", "idempotency_key"):
            _required_text(getattr(self, name), name)
        if self.trade_id is not None:
            _required_text(self.trade_id, "trade_id")
        if not isinstance(self.role, MarketRole):
            raise TypeError("role must be a MarketRole.")
        if self.instrument_token <= 0:
            raise ValueError("instrument_token must be positive.")
        require_aware(self.sampled_at, "sampled_at")
        object.__setattr__(self, "sampled_at", self.sampled_at.astimezone(_IST))
        if self.source_at is not None:
            require_aware(self.source_at, "source_at")
        _finite_positive(self.last_price, "last_price")


@dataclass(frozen=True)
class TradeEvent:
    event_id: str
    trade_id: str
    sequence: int
    idempotency_key: str
    event_type: TradeEventType
    occurred_at: datetime
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        for name in ("event_id", "trade_id", "idempotency_key"):
            _required_text(getattr(self, name), name)
        if self.sequence < 1:
            raise ValueError("Trade event sequence must be positive.")
        if not isinstance(self.event_type, TradeEventType):
            raise TypeError("event_type must be a TradeEventType.")
        require_aware(self.occurred_at, "occurred_at")
        safe_json_dumps(self.payload)


@dataclass(frozen=True)
class ExitConditionObservation:
    idempotency_key: str
    reason: ExitReason
    occurred_at: datetime
    details: Mapping[str, Any]

    def __post_init__(self) -> None:
        _required_text(self.idempotency_key, "idempotency_key")
        if not isinstance(self.reason, ExitReason):
            raise TypeError("reason must be an ExitReason.")
        require_aware(self.occurred_at, "occurred_at")
        safe_json_dumps(self.details)


@dataclass(frozen=True)
class PaperExitCommand:
    trade_id: str
    event_id: str
    idempotency_key: str
    reason: ExitReason
    exit_price: float
    exit_at: datetime
    observed_conditions: tuple[ExitConditionObservation, ...]
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        for name in ("trade_id", "event_id", "idempotency_key"):
            _required_text(getattr(self, name), name)
        if not isinstance(self.reason, ExitReason):
            raise TypeError("reason must be an ExitReason.")
        _finite_positive(self.exit_price, "exit_price")
        require_aware(self.exit_at, "exit_at")
        if not self.observed_conditions:
            raise ValueError("At least one exit condition must be recorded.")
        safe_json_dumps(self.payload)


@dataclass(frozen=True)
class SystemEvent:
    event_id: str
    idempotency_key: str
    event_type: str
    severity: EventSeverity
    occurred_at: datetime
    payload: Mapping[str, Any]
    session_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("event_id", "idempotency_key", "event_type"):
            _required_text(getattr(self, name), name)
        if self.session_id is not None:
            _required_text(self.session_id, "session_id")
        if not isinstance(self.severity, EventSeverity):
            raise TypeError("severity must be an EventSeverity.")
        require_aware(self.occurred_at, "occurred_at")
        safe_json_dumps(self.payload)


@dataclass(frozen=True)
class PersistenceAttempt:
    event_id: str
    entity_type: PersistenceEntityType
    entity_id: str
    original_event_at: datetime
    attempted_at: datetime
    attempt_type: PersistenceAttemptType
    outcome: PersistenceAttemptOutcome
    retry_number: int
    error_classification: PersistenceErrorClass | None

    def __post_init__(self) -> None:
        for name in ("event_id", "entity_id"):
            _required_text(getattr(self, name), name)
        if not isinstance(self.entity_type, PersistenceEntityType):
            raise TypeError("entity_type must be a PersistenceEntityType.")
        if not isinstance(self.attempt_type, PersistenceAttemptType):
            raise TypeError("attempt_type must be a PersistenceAttemptType.")
        if not isinstance(self.outcome, PersistenceAttemptOutcome):
            raise TypeError("outcome must be a PersistenceAttemptOutcome.")
        if self.retry_number < 0:
            raise ValueError("retry_number cannot be negative.")
        if (self.retry_number == 0) != (self.attempt_type is PersistenceAttemptType.INITIAL):
            raise ValueError("attempt_type must agree with retry_number.")
        require_aware(self.original_event_at, "original_event_at")
        require_aware(self.attempted_at, "attempted_at")
        if self.outcome is PersistenceAttemptOutcome.FAILURE:
            if not isinstance(self.error_classification, PersistenceErrorClass):
                raise ValueError("Failed attempts require a safe error classification.")
        elif self.error_classification is not None:
            raise ValueError("Successful and duplicate attempts cannot carry an error.")


@dataclass(frozen=True)
class PersistenceAuditSummary:
    entity_type: PersistenceEntityType
    entity_id: str
    original_event_at: datetime | None
    first_persisted_at: datetime | None
    last_retry_at: datetime | None
    retry_count: int
    attempts: tuple[PersistenceAttempt, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.entity_type, PersistenceEntityType):
            raise TypeError("entity_type must be a PersistenceEntityType.")
        _required_text(self.entity_id, "entity_id")
        for name in ("original_event_at", "first_persisted_at", "last_retry_at"):
            value = getattr(self, name)
            if value is not None:
                require_aware(value, name)
        if self.retry_count < 0:
            raise ValueError("retry_count cannot be negative.")


@dataclass(frozen=True)
class PersistenceFailureDiagnostic:
    entity_type: PersistenceEntityType
    entity_id: str
    original_event_at: datetime
    attempted_at: datetime
    proposed_retry_number: int
    error_classification: PersistenceErrorClass
    durable_audit_recorded: bool
    database_error_type: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.entity_type, PersistenceEntityType):
            raise TypeError("entity_type must be a PersistenceEntityType.")
        _required_text(self.entity_id, "entity_id")
        require_aware(self.original_event_at, "original_event_at")
        require_aware(self.attempted_at, "attempted_at")
        if self.proposed_retry_number < 0:
            raise ValueError("proposed_retry_number cannot be negative.")
        if not isinstance(self.error_classification, PersistenceErrorClass):
            raise TypeError("error_classification must be a PersistenceErrorClass.")


@dataclass(frozen=True)
class WorkerLease:
    lease_name: str
    owner_id: str
    fencing_token: int
    acquired_at: datetime
    heartbeat_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        _required_text(self.lease_name, "lease_name")
        _required_text(self.owner_id, "owner_id")
        if self.fencing_token < 1:
            raise ValueError("fencing_token must be positive.")
        for name in ("acquired_at", "heartbeat_at", "expires_at"):
            require_aware(getattr(self, name), name)
        if self.expires_at <= self.heartbeat_at:
            raise ValueError("Lease expiry must be after its heartbeat.")


@dataclass(frozen=True)
class DashboardReadModel:
    session: TradingSession | None
    latest_spot_candle: SpotCandle | None
    active_trade: PaperTrade | None


@dataclass(frozen=True)
class TradeHistoryPage:
    total: int
    limit: int
    offset: int
    trades: tuple[PaperTrade, ...]


@dataclass(frozen=True)
class SchedulerTask:
    task_key: str
    trading_date: date
    task_name: str
    status: SchedulerTaskStatus
    scheduled_at: datetime
    last_attempt_at: datetime | None
    completed_at: datetime | None
    attempt_count: int
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        _required_text(self.task_key, "task_key")
        _required_text(self.task_name, "task_name")
        _require_date(self.trading_date, "trading_date")
        if not isinstance(self.status, SchedulerTaskStatus):
            raise TypeError("status must be a SchedulerTaskStatus.")
        require_aware(self.scheduled_at, "scheduled_at")
        for name in ("last_attempt_at", "completed_at"):
            value = getattr(self, name)
            if value is not None:
                require_aware(value, name)
        if self.attempt_count < 0:
            raise ValueError("attempt_count cannot be negative.")
        safe_json_dumps(self.payload)


def require_aware(value: datetime, field_name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware.")


def utc_iso(value: datetime) -> str:
    require_aware(value, "timestamp")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Persisted timestamps must be strings.")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    require_aware(parsed, "persisted timestamp")
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("Persisted timestamps must be UTC.")
    return parsed.astimezone(timezone.utc)


def safe_json_dumps(payload: Mapping[str, Any]) -> str:
    if not isinstance(payload, Mapping):
        raise TypeError("JSON payload must be a mapping.")
    _validate_safe_json(payload)
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


def model_to_dict(model: Any) -> dict[str, Any]:
    if not is_dataclass(model) or isinstance(model, type):
        raise TypeError("model_to_dict requires a dataclass instance.")
    result: dict[str, Any] = {}
    for field in fields(model):
        result[field.name] = _json_value(getattr(model, field.name))
    _validate_safe_json(result)
    return result


def json_load_object(payload: str) -> dict[str, Any]:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("Persisted JSON payload must be an object.")
    _validate_safe_json(value)
    return value


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return utc_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return model_to_dict(value)
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def _validate_safe_json(value: Any, path: str = "payload") -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} keys must be strings.")
            normalized = key.strip().lower().replace("-", "_")
            if _is_secret_key(normalized):
                raise ValueError(f"Sensitive credential field is not permitted: {path}.{key}")
            _validate_safe_json(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _validate_safe_json(child, f"{path}[{index}]")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite number is not valid JSON: {path}")
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise TypeError(f"Unsupported JSON value at {path}: {type(value).__name__}")


def _is_secret_key(key: str) -> bool:
    if key in {"secret", "credential", "credentials", "password", "authorization", "token"}:
        return True
    return any(
        fragment in key
        for fragment in (
            "api_key",
            "api_secret",
            "access_token",
            "request_token",
            "bot_token",
            "kite_token",
            "telegram_token",
        )
    )


def _validate_ohlc(open_: float, high: float, low: float, close: float) -> None:
    values = (open_, high, low, close)
    if any(not math.isfinite(value) for value in values):
        raise ValueError("OHLC values must be finite.")
    if high < max(open_, close, low) or low > min(open_, close, high):
        raise ValueError("OHLC values do not form a valid candle.")


def _finite_positive(value: float, field_name: str) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{field_name} must be finite and positive.")


def _required_text(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} is required.")


def _require_date(value: date, field_name: str) -> None:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a date without a time component.")
