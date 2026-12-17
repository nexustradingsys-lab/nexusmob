from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Mapping, Protocol, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.mission04.calendar import CalendarStatus, TradingCalendar
from app.mission04.candle_engine import (
    CandleSelectionResult,
    TradingSessionWindow,
    normalize_batch,
    select_completed_candles,
)
from app.mission04.dwma_strategy import prepare_strategy_input
from app.mission04.entry_engine import evaluate_latest_pair, persist_strategy_evaluation
from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    SelectedContract,
    resolve_instrument_registry,
)
from app.mission04.market_data import HistoricalCandleBatch, SpotMarketDataProvider
from app.mission04.models import (
    Mission04LifecycleState,
    SessionState,
    TradeState,
    TradingSession,
    WorkerLease,
    require_aware,
)
from app.mission04.paper_execution import (
    FuturesMarketDataProvider,
    PaperExecutionPolicy,
    execute_paper_entry,
)
from app.mission04.repository import Mission04Repository
from app.mission04.scheduler import Mission04Scheduler
from app.mission04.trade_monitor import MonitorStatus, monitor_open_trade
from app.mission04.reminder import Mission04Reminder
from app.mission04.repository import StaleWorkerLeaseError


_IST = ZoneInfo("Asia/Kolkata")
STRATEGY_VERSION = "dwma10-v1"


@dataclass(frozen=True)
class AuthenticationStatus:
    authenticated: bool
    verified_at: datetime | None
    session_epoch: str | None

    def __post_init__(self) -> None:
        if self.authenticated:
            if self.verified_at is None:
                raise ValueError("Authenticated status requires verified_at.")
            require_aware(self.verified_at, "verified_at")
            if not isinstance(self.session_epoch, str) or not self.session_epoch.strip():
                raise ValueError("Authenticated status requires session_epoch.")
        elif self.verified_at is not None or self.session_epoch is not None:
            raise ValueError("Unauthenticated status cannot carry a verified session.")


class AuthenticationReadiness(Protocol):
    def verify(self, reference_at: datetime) -> AuthenticationStatus: ...


class FakeAuthenticationReadiness:
    def __init__(self, status: AuthenticationStatus) -> None:
        self.status = status

    def verify(self, reference_at: datetime) -> AuthenticationStatus:
        require_aware(reference_at, "reference_at")
        return self.status


@dataclass(frozen=True)
class Mission04StatusReadModel:
    trading_date: date
    lifecycle_state: Mission04LifecycleState
    session_id: str | None
    authentication_ready: bool
    authentication_baseline: datetime | None
    latest_evaluation: object | None
    current_signal: object | None
    open_trade: object | None
    recovery_state: bool
    worker_owner: str | None
    worker_fencing_token: int | None
    worker_lease_active: bool


@dataclass(frozen=True)
class InstrumentMasterSnapshot:
    records: tuple[Mapping[str, object], ...]
    fetched_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.fetched_at, "fetched_at")
        if not isinstance(self.records, tuple):
            raise TypeError("Instrument master records must be supplied as a tuple.")


class InstrumentMasterProvider(Protocol):
    def fetch_master(self, reference_at: datetime) -> InstrumentMasterSnapshot: ...


class WorkerRunError(RuntimeError):
    def __init__(self, message: str, *, error_category: str, retries: int) -> None:
        super().__init__(message)
        self.error_category = error_category
        self.retries = retries


class Mission04Worker:
    def __init__(
        self,
        repository: Mission04Repository,
        *,
        clock,
        calendar: TradingCalendar,
        authentication: AuthenticationReadiness,
        spot_provider: SpotMarketDataProvider,
        futures_provider: FuturesMarketDataProvider,
        instrument_master: InstrumentMasterProvider,
        execution_policy: PaperExecutionPolicy,
        master_freshness: MasterFreshnessPolicy,
        scheduler: Mission04Scheduler | None = None,
        reminder: Mission04Reminder | None = None,
        owner_id: str = "mission04-worker",
        lease_duration: timedelta = timedelta(minutes=5),
    ) -> None:
        self.repository = repository
        self.clock = clock
        self.calendar = calendar
        self.authentication = authentication
        self.spot_provider = spot_provider
        self.futures_provider = futures_provider
        self.instrument_master = instrument_master
        self.execution_policy = execution_policy
        self.master_freshness = master_freshness
        self.scheduler = scheduler or Mission04Scheduler()
        self.reminder = reminder
        self.owner_id = owner_id
        self.lease_duration = lease_duration
        self._lease: WorkerLease | None = None

    def start(self) -> WorkerLease:
        if self._lease is not None:
            try:
                self._lease = self.repository.heartbeat_worker_lease(
                    self._lease,
                    lease_duration=self.lease_duration,
                )
                return self._lease
            except StaleWorkerLeaseError:
                self._lease = None
        self._lease = self.repository.acquire_worker_lease(
            self.owner_id,
            lease_duration=self.lease_duration,
        )
        return self._lease

    def stop(self) -> None:
        self._lease = None

    def run_forever(
        self,
        *,
        stop_requested,
        wait,
        max_consecutive_failures: int = 5,
    ) -> None:
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be positive.")
        failures = 0
        while not stop_requested():
            try:
                self.run_cycle()
                failures = 0
            except StaleWorkerLeaseError:
                self._lease = None
                raise
            except Exception as exc:
                failures += 1
                if failures >= max_consecutive_failures:
                    raise WorkerRunError(
                        "Mission 04 worker stopped after repeated cycle failures.",
                        error_category=type(exc).__name__,
                        retries=failures,
                    ) from exc
                wait(min(30 * (2 ** (failures - 1)), 300))
                continue
            trading_date = self.trading_date()
            trade = self.repository.get_trade_by_date(trading_date)
            if trade is not None and trade.state in (
                TradeState.OPEN,
                TradeState.RECOVERY_REQUIRED,
            ):
                wait(30)
            else:
                wait(15 * 60)
        self.stop()

    def status(self) -> Mission04StatusReadModel:
        now = self.clock()
        require_aware(now, "clock")
        trading_date = now.astimezone(_IST).date()
        session = self.repository.get_session_by_date(trading_date)
        trade = self.repository.get_trade_by_date(trading_date)
        auth = self.authentication.verify(now)
        lease_active = self._lease is not None
        return Mission04StatusReadModel(
            trading_date=trading_date,
            lifecycle_state=(
                session.lifecycle_state
                if session is not None
                else Mission04LifecycleState.WAITING_FOR_SESSION
            ),
            session_id=session.session_id if session is not None else None,
            authentication_ready=auth.authenticated,
            authentication_baseline=session.auth_baseline_at if session is not None else None,
            latest_evaluation=None,
            current_signal=self.repository.get_signal(trade.signal_id) if trade is not None else None,
            open_trade=trade,
            recovery_state=(
                session is not None
                and session.lifecycle_state is Mission04LifecycleState.RECOVERY_REQUIRED
            ),
            worker_owner=self._lease.owner_id if self._lease is not None else None,
            worker_fencing_token=self._lease.fencing_token if self._lease is not None else None,
            worker_lease_active=lease_active,
        )

    def trading_date(self) -> date:
        now = self.clock()
        require_aware(now, "clock")
        return now.astimezone(_IST).date()

    def ensure_session(self) -> TradingSession:
        lease = self.start()
        now = self.clock()
        trading_date = now.astimezone(_IST).date()
        existing = self.repository.get_session_by_date(trading_date)
        if existing is not None:
            return existing
        session = TradingSession(
            session_id=str(uuid4()),
            trading_date=trading_date,
            state=SessionState.CALENDAR_CHECK,
            calendar_version=None,
            auth_epoch=None,
            auth_baseline_at=None,
            last_entry_candle_close_at=None,
            strategy_version=STRATEGY_VERSION,
            started_at=now,
            finished_at=None,
            reason=None,
            version=0,
            created_at=now,
            updated_at=now,
            lifecycle_state=Mission04LifecycleState.WAITING_FOR_SESSION,
        )
        return self.repository.create_session(session)

    def run_cycle(self) -> TradingSession | None:
        lease = self.start()
        now = self.clock()
        require_aware(now, "clock")
        trading_date = now.astimezone(_IST).date()
        if now.astimezone(_IST).timetz().replace(tzinfo=None) < time(9, 10):
            return None
        if self.reminder is not None and now.astimezone(_IST).timetz().replace(
            tzinfo=None
        ) >= time(9, 10):
            try:
                auth_status = self.authentication.verify(now)
                authenticated = auth_status.authenticated
            except Exception:
                authenticated = False
            self.reminder.emit_once(
                trading_date,
                checked_at=now,
                lease=lease,
                authenticated=authenticated,
            )
        session = self.ensure_session()
        if session.trading_date != trading_date:
            return session
        if session.lifecycle_state in (
            Mission04LifecycleState.DAY_COMPLETE,
            Mission04LifecycleState.DAY_LOCKED,
        ):
            return session

        calendar_result = self.calendar.evaluate(trading_date, checked_at=now)
        calendar_reason = calendar_result.reason
        if calendar_result.provisional:
            calendar_reason = (
                "Provisional operator-provided calendar is not trusted for trading."
            )
        if (
            calendar_result.status is not CalendarStatus.OPEN
            or calendar_result.provisional
        ):
            trade = self.repository.get_trade_by_date(trading_date)
            if trade is not None and trade.state in (
                TradeState.OPEN,
                TradeState.RECOVERY_REQUIRED,
            ):
                if trade.state is TradeState.OPEN:
                    self.repository.mark_trade_recovery_required(
                        trade.trade_id,
                        event_id=f"calendar-recovery:{trade.trade_id}:{now.isoformat()}",
                        idempotency_key=f"calendar-recovery:{trade.trade_id}:{now.isoformat()}",
                        occurred_at=now,
                        reason="Trading calendar cannot be verified for open-position monitoring.",
                        lease=lease,
                    )
                    session = self.repository.get_session(session.session_id)
                    if session is None:
                        raise WorkerRunError("Trading session disappeared during recovery.")
                return self._update_lifecycle(
                    session,
                    Mission04LifecycleState.RECOVERY_REQUIRED,
                    now,
                    reason=calendar_reason,
                )
            return self._update_lifecycle(
                session,
                Mission04LifecycleState.DAY_LOCKED
                if calendar_result.status is CalendarStatus.CLOSED
                else Mission04LifecycleState.ERROR,
                now,
                reason=calendar_reason,
            )

        session = self._update_lifecycle(
            session,
            Mission04LifecycleState.CALENDAR_VALIDATION,
            now,
            reason="Verified trading calendar.",
        )
        window = TradingSessionWindow(
            trading_date=trading_date,
            open_at=datetime.combine(trading_date, time(9, 45), _IST),
            close_at=datetime.combine(trading_date, time(15, 0), _IST),
            calendar_version=calendar_result.calendar_version or "unverified",
            source_reference=calendar_result.reason,
        )

        existing_trade = self.repository.get_trade_by_date(trading_date)
        local_time = now.astimezone(_IST).timetz().replace(tzinfo=None)
        if existing_trade is None and local_time >= time(14, 30):
            if session.state is SessionState.CALENDAR_CHECK:
                session = self.repository.update_session_state(
                    session.session_id,
                    expected_version=session.version,
                    new_state=SessionState.WAITING_AUTH,
                    updated_at=now,
                    calendar_version=calendar_result.calendar_version,
                    lease=lease,
                )
            if session.state in (
                SessionState.ARMED,
                SessionState.SCANNING,
                SessionState.WAITING_AUTH,
            ):
                session = self.repository.update_session_state(
                    session.session_id,
                    expected_version=session.version,
                    new_state=SessionState.NO_TRADE,
                    updated_at=now,
                    reason="Entry cutoff 14:30 reached.",
                    lease=lease,
                )
            session = self._update_lifecycle(
                session,
                Mission04LifecycleState.NO_TRADE,
                now,
                reason="Entry cutoff 14:30 reached.",
            )
            return self._update_lifecycle(
                session,
                Mission04LifecycleState.DAY_LOCKED,
                now,
                reason="No re-entry after the 14:30 cutoff.",
            )

        auth = self.authentication.verify(now)
        if not auth.authenticated:
            if existing_trade is not None and existing_trade.state in (
                TradeState.OPEN,
                TradeState.RECOVERY_REQUIRED,
            ):
                if existing_trade.state is TradeState.OPEN:
                    self.repository.mark_trade_recovery_required(
                        existing_trade.trade_id,
                        event_id=f"auth-recovery:{existing_trade.trade_id}:{now.isoformat()}",
                        idempotency_key=f"auth-recovery:{existing_trade.trade_id}:{now.isoformat()}",
                        occurred_at=now,
                        reason="Authentication expired while a paper position was open.",
                        lease=lease,
                    )
                    session = self.repository.get_session(session.session_id)
                    if session is None:
                        raise WorkerRunError("Trading session disappeared during recovery.")
                return self._update_lifecycle(
                    session,
                    Mission04LifecycleState.RECOVERY_REQUIRED,
                    now,
                    reason="Authentication must be re-established before monitoring resumes.",
                )
            return self._update_lifecycle(
                session,
                Mission04LifecycleState.WAITING_FOR_AUTH,
                now,
                reason="Verified Kite authentication is unavailable.",
            )
        if existing_trade is not None:
            if (
                session.auth_baseline_at is None
                or session.auth_epoch != auth.session_epoch
            ):
                session = self.repository.refresh_authentication_baseline(
                    session.session_id,
                    auth_epoch=auth.session_epoch,
                    auth_baseline_at=auth.verified_at,
                    updated_at=now,
                    lease=lease,
                )
        elif session.auth_baseline_at is None or (
            session.auth_epoch != auth.session_epoch
        ):
            if session.state is SessionState.CALENDAR_CHECK:
                session = self.repository.update_session_state(
                    session.session_id,
                    expected_version=session.version,
                    new_state=SessionState.WAITING_AUTH,
                    updated_at=now,
                    calendar_version=calendar_result.calendar_version,
                    lease=lease,
                )
            session = self.repository.update_session_state(
                session.session_id,
                expected_version=session.version,
                new_state=SessionState.ARMED,
                updated_at=now,
                calendar_version=calendar_result.calendar_version,
                auth_epoch=auth.session_epoch,
                auth_baseline_at=auth.verified_at,
                lease=lease,
            )
        if existing_trade is None:
            session = self._update_lifecycle(
                session,
                Mission04LifecycleState.SESSION_ARMED,
                now,
                reason="Authentication verified.",
            )

        return self._evaluate_and_enter(
            session,
            window,
            now,
            lease,
        )

    def _evaluate_and_enter(
        self,
        session: TradingSession,
        window: TradingSessionWindow,
        now: datetime,
        lease: WorkerLease,
    ) -> TradingSession:
        trading_date = session.trading_date
        trade = self.repository.get_trade_by_date(trading_date)
        if trade is not None:
            registry = self._selected_registry(trading_date, now)
            if now.astimezone(_IST).timetz().replace(tzinfo=None) >= time(15, 0):
                spot_selection = CandleSelectionResult((), (), ())
            else:
                spot_selection = self._completed_spot_selection(
                    trading_date,
                    window,
                    now,
                )
            result = monitor_open_trade(
                self.repository,
                trade.trade_id,
                registry.futures,
                self.futures_provider,
                spot_instrument=registry.spot,
                spot_candles=spot_selection,
                session_window=window,
                decision_at=now,
                lease=lease,
                policy=self.execution_policy,
            )
            session = self.repository.get_session(session.session_id)
            if session is None:
                raise WorkerRunError("Trading session disappeared during position monitoring.")
            if result.status is MonitorStatus.NO_EXIT:
                return self._update_lifecycle(
                    session,
                    Mission04LifecycleState.POSITION_OPEN,
                    now,
                    reason="Open position monitoring is active.",
                )
            if result.status is MonitorStatus.RECOVERY_REQUIRED:
                return self._update_lifecycle(
                    session,
                    Mission04LifecycleState.RECOVERY_REQUIRED,
                    now,
                    reason=result.recovery_reason or "Recovery required.",
                )
            return self._update_lifecycle(
                session,
                Mission04LifecycleState.DAY_COMPLETE,
                now,
                reason="Paper trade exited.",
            )

        local_time = now.astimezone(_IST).timetz().replace(tzinfo=None)
        if local_time < time(9, 45) or local_time >= time(14, 30):
            return session
        master = self.instrument_master.fetch_master(now)
        registry = resolve_instrument_registry(
            master.records,
            trading_at=now,
            master_fetched_at=master.fetched_at,
            reference_at=now,
            freshness_policy=self.master_freshness,
        )
        spot_batch = self.spot_provider.fetch_historical_spot_candles(
            registry.spot,
            start_at=datetime.combine(trading_date, time(9, 45), _IST),
            end_at=now,
            interval="15minute",
        )
        normalized = normalize_batch(spot_batch)
        completed = select_completed_candles(
            normalized,
            reference_at=now,
            session_windows=window,
        )
        prepared = prepare_strategy_input(
            completed.accepted,
            reference_at=now,
        )
        evaluation = evaluate_latest_pair(
            prepared,
            auth_baseline_at=session.auth_baseline_at,
            evaluated_at=now,
            trading_cutoff_at=datetime.combine(trading_date, time(14, 30), _IST),
            session_window=window,
            strategy_version=STRATEGY_VERSION,
        )
        persistence = persist_strategy_evaluation(self.repository, session, evaluation)
        if evaluation.direction is None:
            session = self._update_lifecycle(
                session,
                Mission04LifecycleState.SCANNING,
                now,
                reason=evaluation.rejection_reason.value
                if evaluation.rejection_reason is not None
                else "No setup.",
            )
            return session
        signal = (
            self.repository.get_signal(persistence.signal_id)
            if persistence.signal_id is not None
            else None
        )
        if signal is None:
            return session
        execute_paper_entry(
            self.repository,
            session,
            signal,
            registry.futures,
            self.futures_provider,
            session_window=window,
            decision_at=now,
            lease=lease,
            policy=self.execution_policy,
        )
        current_trade = self.repository.get_trade_by_date(trading_date)
        if current_trade is not None:
            return self._update_lifecycle(
                session,
                Mission04LifecycleState.POSITION_OPEN,
                now,
                reason="Paper position opened.",
            )
        return session

    def _selected_registry(self, trading_date: date, now: datetime):
        master = self.instrument_master.fetch_master(now)
        return resolve_instrument_registry(
            master.records,
            trading_at=now,
            master_fetched_at=master.fetched_at,
            reference_at=now,
            freshness_policy=self.master_freshness,
        )

    def _selected_contract(self, trading_date: date, now: datetime) -> SelectedContract:
        return self._selected_registry(trading_date, now).futures

    def _completed_spot_selection(self, trading_date: date, window, now):
        registry = self._selected_registry(trading_date, now)
        batch = self.spot_provider.fetch_historical_spot_candles(
            registry.spot,
            start_at=window.open_at,
            end_at=now,
            interval="15minute",
        )
        normalized = normalize_batch(batch)
        return select_completed_candles(
            normalized,
            reference_at=now,
            session_windows=window,
        )

    def _update_lifecycle(
        self,
        session: TradingSession,
        lifecycle_state: Mission04LifecycleState,
        now: datetime,
        *,
        reason: str,
    ) -> TradingSession:
        lease = self.start()
        if session.lifecycle_state is lifecycle_state:
            return session
        return self.repository.update_lifecycle_state(
            session.session_id,
            expected_version=session.version,
            lifecycle_state=lifecycle_state,
            updated_at=now,
            reason=reason,
            lease=lease,
        )
