from __future__ import annotations

from collections import deque
from datetime import datetime, time, timedelta
import logging
from threading import Event, Lock
from typing import Callable, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import CandleEngineError, TradingSessionWindow
from app.mission04.calendar import TradingCalendar
from app.mission04.instrument_registry import MasterFreshnessPolicy, SpotInstrument
from app.mission04.market_data import MarketDataError, SpotMarketDataProvider
from app.mission04.models import (
    EvaluationResult,
    EventSeverity,
    Mission04LifecycleState,
    ScanEvaluation,
    TradeState,
    TradingSession,
    WorkerLease,
    require_aware,
)
from app.mission04.paper_execution import (
    FuturesMarketDataProvider,
    PaperEntryStatus,
    PaperExecutionPolicy,
    execute_paper_entry,
)
from app.mission04.repository import StaleWorkerLeaseError
from app.mission04.strategy_history import load_strategy_history
from app.mission04.trade_events import persist_execution_event
from app.mission04.worker import (
    AuthenticationReadiness,
    InstrumentMetadataProvider,
    Mission04Worker,
    WorkerRunError,
)
from app.mission05.entry_engine import (
    STRATEGY_VERSION,
    EntryDataError,
    IntrabarSetup,
    current_setup,
    evaluate_spot_tick,
)
from app.mission05.models import IntrabarSignal
from app.mission05.repository import Mission05Repository
from app.mission05.stream import IntrabarTickLatch, KiteSpotStream


_IST = ZoneInfo("Asia/Kolkata")
_LOGGER = logging.getLogger(__name__)


class SpotStream(Protocol):
    def start(self, api_key: str, access_token: str) -> None: ...
    def stop(self) -> None: ...


class SpotStreamFactory(Protocol):
    def __call__(
        self, instrument: SpotInstrument, latch: IntrabarTickLatch, *,
        clock: Callable[[], datetime], report: Callable[[str], None],
    ) -> SpotStream: ...


class Mission05Worker(Mission04Worker):
    session_strategy_version = STRATEGY_VERSION
    worker_lease_name = "mission05"
    repository_type = Mission05Repository
    stream_cutoff = time(14, 30)

    def __init__(
        self,
        repository: Mission05Repository,
        *,
        clock: Callable[[], datetime],
        calendar: TradingCalendar,
        previous_calendar: TradingCalendar | None = None,
        authentication: AuthenticationReadiness,
        spot_provider: SpotMarketDataProvider,
        futures_provider: FuturesMarketDataProvider,
        instrument_metadata: InstrumentMetadataProvider,
        execution_policy: PaperExecutionPolicy,
        master_freshness: MasterFreshnessPolicy,
        credentials: Callable[[], tuple[str, str]],
        stream_factory: SpotStreamFactory = KiteSpotStream,
        owner_id: str = "mission05-worker",
        lease_duration: timedelta = timedelta(minutes=5),
    ) -> None:
        if not isinstance(repository, self.repository_type):
            raise TypeError("Mission 05 requires its own repository.")
        super().__init__(
            repository, clock=clock, calendar=calendar, previous_calendar=previous_calendar,
            authentication=authentication, spot_provider=spot_provider,
            futures_provider=futures_provider, instrument_metadata=instrument_metadata,
            execution_policy=execution_policy, master_freshness=master_freshness,
            owner_id=owner_id, lease_duration=lease_duration,
        )
        self._credentials = credentials
        self._stream_factory = stream_factory
        self._wake = Event()
        self._reports: deque[str] = deque(maxlen=256)
        self._reports_lock = Lock()
        self._latch = IntrabarTickLatch(
            max_age=self.execution_policy.quote_max_age,
            clock_skew=self.execution_policy.quote_clock_skew,
            wake=self._wake.set,
            cutoff=self.stream_cutoff,
        )
        self._stream: SpotStream | None = None
        self._stream_credentials: tuple[str, str] | None = None
        self._setup: IntrabarSetup | None = None
        self._setup_bucket: datetime | None = None
        self._setup_epoch: str | None = None
        self._reported_gaps = 0
        self._stream_started_at: datetime | None = None
        self._stream_stale = False

    def run_forever(
        self,
        *,
        stop_requested: Callable[[], bool],
        wait: Callable[[float], object],
        max_consecutive_failures: int = 5,
    ) -> None:
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be positive.")
        failures = 0
        try:
            self.start()
            while not stop_requested():
                started = self.clock()
                try:
                    session = self.run_cycle()
                    failures = 0
                except StaleWorkerLeaseError:
                    self._lease = None
                    raise
                except Exception as exc:
                    failures += 1
                    _LOGGER.error(
                        "Mission 05 worker cycle failed category=%s consecutive_failures=%d",
                        type(exc).__name__, failures,
                    )
                    if failures >= max_consecutive_failures:
                        raise WorkerRunError(
                            "Mission 05 worker stopped after repeated cycle failures.",
                            error_category=type(exc).__name__,
                            retries=failures,
                        ) from exc
                    delay = min(30 * (2 ** (failures - 1)), 300)
                else:
                    trade = self.repository.get_trade_by_date(self.trading_date())
                    local_time = self.clock().astimezone(_IST).time().replace(tzinfo=None)
                    if trade is not None and trade.state in (
                        TradeState.OPEN, TradeState.RECOVERY_REQUIRED,
                    ):
                        interval = 30
                    elif (
                        time(9, 10) <= local_time < time(14, 30)
                        and (session is None or session.lifecycle_state not in (
                            Mission04LifecycleState.DAY_COMPLETE,
                            Mission04LifecycleState.DAY_LOCKED,
                        ))
                    ):
                        interval = min(30, self._seconds_until_next_cycle(self.clock()))
                    else:
                        interval = min(
                            self.lease_duration.total_seconds() / 2,
                            self._seconds_until_next_cycle(self.clock()),
                        )
                    delay = max(0.001, interval - (self.clock() - started).total_seconds())
                self._wait_for_work(delay, stop_requested, wait)
        finally:
            self._stop_stream()
            self.stop()

    def _wait_for_work(
        self, seconds: float, stop_requested: Callable[[], bool],
        wait: Callable[[float], object],
    ) -> None:
        deadline = self.clock() + timedelta(seconds=seconds)
        while not stop_requested():
            remaining = (deadline - self.clock()).total_seconds()
            if remaining <= 0:
                return
            if self._wake.wait(min(remaining, 1)):
                self._wake.clear()
                return
            if wait(0) is True:
                return

    def run_cycle(self) -> TradingSession | None:
        if self.worker_lease_name != "mission04":
            raise WorkerRunError(
                "The legacy Mission 05 futures worker is disabled; use the options worker.",
                error_category="legacy-futures-disabled", retries=0,
            )
        session = super().run_cycle()
        if session is None or session.lifecycle_state in (
            Mission04LifecycleState.WAITING_FOR_AUTH,
            Mission04LifecycleState.DAY_COMPLETE,
            Mission04LifecycleState.DAY_LOCKED,
            Mission04LifecycleState.ERROR,
        ):
            self._stop_stream()
        if session is not None:
            self._flush_stream_events(session, self.clock())
        return session

    def _evaluate_and_enter(
        self,
        session: TradingSession,
        window: TradingSessionWindow,
        now: datetime,
        lease: WorkerLease,
    ) -> TradingSession:
        trade = self.repository.get_trade_by_date(session.trading_date)
        if trade is not None:
            self._stop_stream()
            return super()._evaluate_and_enter(session, window, now, lease)
        local = now.astimezone(_IST)
        if not time(9, 45) <= local.time().replace(tzinfo=None) < time(14, 30):
            return session
        if session.strategy_version != STRATEGY_VERSION or session.auth_baseline_at is None:
            return self._update_lifecycle(
                session, Mission04LifecycleState.ERROR, now,
                reason="Mission 05 strategy or authentication baseline is invalid.",
            )

        registry = self._selected_registry(session.trading_date, now)
        self._ensure_stream(registry.spot)
        pending = self._latch.take()
        if pending is not None and self._setup is not None:
            session = self._handle_breach(session, window, lease, registry, self._setup, pending)
            if self.repository.get_trade_by_date(session.trading_date) is not None:
                self._stop_stream()
                return session

        now = self.clock()
        local = now.astimezone(_IST)
        bucket = local.replace(minute=(local.minute // 15) * 15, second=0, microsecond=0)
        if self._setup_bucket != bucket or self._setup_epoch != session.auth_epoch:
            try:
                history = load_strategy_history(
                    self.spot_provider, registry.spot, self.calendar,
                    session_window=window, requested_at=now, clock=self.clock,
                    previous_calendar=self.previous_calendar,
                )
                now = history.evaluated_at
                setup = current_setup(history.prepared, session_window=window, evaluated_at=now)
            except (CandleEngineError, EntryDataError, MarketDataError) as exc:
                self._setup = None
                self._setup_bucket = None
                self._latch.arm(None, session.auth_baseline_at, now=self.clock())
                self._record_event(
                    session, "SETUP_DATA_UNVERIFIED", self.clock(),
                    {"category": type(exc).__name__}, EventSeverity.WARNING,
                )
                return self._update_lifecycle(
                    session, Mission04LifecycleState.ERROR, self.clock(),
                    reason=f"Mission 05 setup data is unverified ({type(exc).__name__}).",
                )
            self._setup = setup
            self._setup_bucket = bucket
            self._setup_epoch = session.auth_epoch
            self._latch.arm(setup, session.auth_baseline_at, now=now)
            self._record_setup(session, setup, history.prepared, now, bucket)
        return self._update_lifecycle(
            session, Mission04LifecycleState.SCANNING, self.clock(),
            reason="Waiting for a fresh intrabar NIFTY spot breach."
            if self._setup is not None else "No qualifying DWMA crossover.",
        )

    def _handle_breach(self, session, window, lease, registry, setup, quote):
        if self.worker_lease_name != "mission04":
            raise WorkerRunError(
                "Legacy Mission 05 futures entries are disabled.",
                error_category="legacy-futures-disabled", retries=0,
            )
        now = self.clock()
        if session.auth_baseline_at is None:
            raise WorkerRunError("Authentication baseline is missing.", error_category="auth", retries=0)
        if quote.source_timestamp is None:
            raise WorkerRunError("Spot tick timestamp is missing.", error_category="market-data", retries=0)
        try:
            eligible = evaluate_spot_tick(
                setup, quote, auth_baseline_at=session.auth_baseline_at,
                evaluated_at=now, max_age=self.execution_policy.quote_max_age,
                clock_skew=self.execution_policy.quote_clock_skew,
            )
        except (EntryDataError, MarketDataError):
            eligible = False
        if not eligible:
            self._record_event(
                session, "MISSED_STALE_BREACH", now,
                {"reason": "The observed tick was no longer eligible for a paper entry."},
                EventSeverity.WARNING,
            )
            self._latch.arm(setup, session.auth_baseline_at, now=now)
            return session
        evaluation_id = str(uuid4())
        signal_id = str(uuid4())
        values = {
            "direction": setup.direction.value,
            "candle_a": {
                "open_at": setup.candle.candle_open_at.isoformat(),
                "open": setup.candle.open,
                "high": setup.candle.high,
                "low": setup.candle.low,
                "close": setup.candle.close,
                "dwma": setup.dwma,
            },
            "confirmation_open_at": setup.confirmation_open_at.isoformat(),
            "confirmation_close_at": setup.confirmation_close_at.isoformat(),
            "breakout_level": float(setup.breakout_level),
            "spot_price": quote.last_price,
            "tick_source_at": quote.source_timestamp.isoformat(),
            "tick_received_at": quote.received_at.isoformat(),
        }
        evaluation = ScanEvaluation(
            evaluation_id=evaluation_id, session_id=session.session_id,
            candle_b_close_at=setup.confirmation_close_at, strategy_version=self.session_strategy_version,
            result=EvaluationResult(setup.direction.value), evaluation_data=values, created_at=now,
        )
        signal = IntrabarSignal(
            signal_id=signal_id, evaluation_id=evaluation_id, session_id=session.session_id,
            direction=setup.direction, candle_a_open_at=setup.candle.candle_open_at,
            candle_b_open_at=setup.confirmation_open_at, opportunity_at=quote.received_at,
            strategy_version=self.session_strategy_version, values=values, created_at=now,
        )
        self.repository.persist_evaluation(evaluation)
        self.repository.persist_signal(signal)
        result = execute_paper_entry(
            self.repository, session, signal, registry.futures, self.futures_provider,
            spot_instrument=registry.spot, spot_provider=self.spot_provider,
            session_window=window, decision_at=now, lease=lease,
            policy=self.execution_policy, clock=self.clock,
            signal_expires_at=min(
                setup.confirmation_close_at,
                quote.source_timestamp + self.execution_policy.quote_max_age,
            ),
        )
        if result.status in (PaperEntryStatus.ENTRY_RECORDED, PaperEntryStatus.ALREADY_RECORDED):
            current = self.repository.get_session(session.session_id)
            if current is None:
                raise WorkerRunError("Trading session disappeared.", error_category="persistence", retries=0)
            return self._update_lifecycle(
                current, Mission04LifecycleState.POSITION_OPEN, self.clock(),
                reason="Mission 05 paper position opened.",
            )
        self._latch.arm(setup, session.auth_baseline_at, now=self.clock())
        return session

    def _ensure_stream(self, instrument) -> None:
        credentials = self._credentials()
        if self._stream is not None and credentials == self._stream_credentials:
            return
        self._stop_stream()
        self._stream = self._stream_factory(
            instrument, self._latch, clock=self.clock, report=self._report_stream,
        )
        self._stream_started_at = self.clock()
        self._stream.start(*credentials)
        self._stream_credentials = credentials
        self._setup_bucket = None

    def _stop_stream(self) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream = None
        self._stream_credentials = None
        self._stream_started_at = None
        self._stream_stale = False
        self._setup = None
        self._setup_bucket = None
        self._setup_epoch = None

    def _report_stream(self, report: str) -> None:
        with self._reports_lock:
            self._reports.append(report)
        self._wake.set()

    def _flush_stream_events(self, session: TradingSession, now: datetime) -> None:
        with self._reports_lock:
            reports = tuple(self._reports)
            self._reports.clear()
        for report in reports:
            self._record_event(
                session, "SPOT_STREAM", now, {"state": report},
                EventSeverity.INFO if report == "CONNECTED" else EventSeverity.WARNING,
            )
        connected, gaps = self._latch.state()
        if gaps > self._reported_gaps:
            self._record_event(
                session, "SPOT_STREAM_GAP", now,
                {"new_gaps": gaps - self._reported_gaps, "total_gaps": gaps},
                EventSeverity.WARNING,
            )
            self._reported_gaps = gaps
        if connected and self._stream_started_at is not None:
            last_tick = self._latch.last_received_at() or self._stream_started_at
            stale = now - last_tick > self.execution_policy.quote_max_age
            if stale != self._stream_stale:
                self._record_event(
                    session, "SPOT_STREAM_STALE" if stale else "SPOT_STREAM_RESUMED",
                    now, {"last_tick_at": last_tick.isoformat()},
                    EventSeverity.WARNING if stale else EventSeverity.INFO,
                )
                self._stream_stale = stale

    def _record_setup(self, session, setup, prepared, now, bucket) -> None:
        candle = prepared.heikin_ashi_candles[-1]
        dwma = prepared.dwma_values[-1]
        payload = {
            "confirmation_open_at": bucket.isoformat(),
            "qualified": setup is not None,
            "setup_open_at": candle.candle_open_at.isoformat(),
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "dwma": dwma,
            "long_crossover": dwma is not None and candle.open < dwma < candle.close,
            "short_crossover": dwma is not None and candle.open > dwma > candle.close,
        }
        if setup is not None:
            payload.update({
                "direction": setup.direction.value,
                "breakout_level": float(setup.breakout_level),
            })
        self._record_event(session, "INTRABAR_SETUP", now, payload)

    def _record_event(self, session, event_type, now, payload, severity=EventSeverity.INFO) -> None:
        require_aware(now, "now")
        persist_execution_event(
            self.repository, session_id=session.session_id, event_type=event_type,
            idempotency_key=f"{self.worker_lease_name}:{event_type}:{uuid4().hex}",
            occurred_at=now, payload=payload, severity=severity,
        )
