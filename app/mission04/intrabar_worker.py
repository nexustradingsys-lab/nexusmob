from __future__ import annotations

from datetime import time
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.auth.zerodha import KiteAuthenticationError
from app.mission04.candle_engine import CandleEngineError
from app.mission04.dwma_strategy import StrategyDataError
from app.mission04.instrument_registry import RegistryResolutionError
from app.mission04.market_data import MarketDataError
from app.mission04.models import (
    EvaluationResult, EventSeverity, Mission04LifecycleState,
    ScanEvaluation, TradeState,
)
from app.mission04.intrabar_repository import Mission04IntrabarRepository, STRATEGY_VERSION
from app.mission04.paper_execution import _stable_id
from app.mission04.repository import RepositoryError
from app.mission04.strategy_history import load_strategy_history
from app.mission04.trade_events import persist_execution_event
from app.mission04.trade_monitor import (
    MonitorResult, MonitorStatus, monitor_open_trade,
)
from app.mission04.worker import Mission04Worker, WorkerRunError
from app.mission05.entry_engine import EntryDataError, current_setup, evaluate_spot_tick
from app.mission05.models import IntrabarSignal
from app.mission05.worker import Mission05Worker


_IST = ZoneInfo("Asia/Kolkata")


class Mission04IntrabarWorker(Mission05Worker):
    session_strategy_version = STRATEGY_VERSION
    worker_lease_name = "mission04"
    repository_type = Mission04IntrabarRepository
    stream_cutoff = time(15, 0)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._position_stream_gaps = None
        self._position_auth_epoch = None
        self._pending_stop = None
        self._pending_target = None

    def _watch_trade_targets(self, trade, lease):
        if (
            trade is None or trade.state is not TradeState.OPEN
            or trade.quantity != 2 * trade.contract.lot_size
        ):
            self._latch.watch_targets(None)
            return
        lots = self.repository.lot_exits(trade.trade_id)
        if lots and (len(lots) != 1 or lots[0].lot_number != 1):
            raise RepositoryError("Open two-lot trade has invalid lot exit records.")
        stored_peak = self.repository.trailing_peak(trade.trade_id) if lots else None
        if lots and stored_peak is None:
            raise RepositoryError("An open trailing position has no verified peak.")
        self._latch.watch_targets(
            trade.direction, trade.spot_entry_price,
            after=trade.entry_at,
            first_lot_exited=bool(lots),
            initial_peak=(
                (stored_peak.spot_price, stored_peak.observed_at)
                if stored_peak is not None else None
            ),
        )
        peak = self._latch.target_peak()
        if lots and peak is not None and (
            float(peak[0]) != stored_peak.spot_price or peak[1] != stored_peak.observed_at
        ):
            self.repository.record_trailing_peak(
                trade, spot_price=float(peak[0]), observed_at=peak[1], lease=lease,
            )

    def _monitor_position(self, *args, **kwargs):
        pending = self._pending_stop
        target = self._pending_target
        try:
            result = monitor_open_trade(
                *args, intrabar_stop=pending,
                target_trigger=target.quote if target is not None else None,
                trailing_peak=(
                    (float(target.peak[0]), target.peak[1])
                    if target is not None and target.peak is not None else None
                ),
                square_off_spot=self._latch.latest_quote(),
                capture_square_off_spot=True, **kwargs
            )
        except (RepositoryError, sqlite3.Error, MarketDataError, ValueError):
            if pending is None and target is None:
                raise
            trade = self.repository.get_trade(args[1])
            if trade is None or trade.state not in (TradeState.OPEN, TradeState.RECOVERY_REQUIRED):
                raise
            session = self.repository.get_session(trade.session_id)
            if session is None:
                raise
            self._lock_stream_recovery(session, trade, self.clock(), kwargs["lease"])
            return MonitorResult(
                MonitorStatus.RECOVERY_REQUIRED, trade.trade_id,
                recovery_reason="INTRABAR_STREAM_GAP",
            )
        finally:
            self._pending_stop = None
            self._pending_target = None
        if (pending is not None or target is not None) and result.status is MonitorStatus.RECOVERY_REQUIRED:
            trade = self.repository.get_trade(args[1])
            if trade is None:
                raise WorkerRunError(
                    "Open trade disappeared.", error_category="persistence", retries=0
                )
            session = self.repository.get_session(trade.session_id)
            if session is None:
                raise WorkerRunError(
                    "Trading session disappeared.", error_category="persistence", retries=0
                )
            self._lock_stream_recovery(session, trade, self.clock(), kwargs["lease"])
        return result

    def _evaluate_and_enter(self, session, window, now, lease):
        if session.strategy_version != STRATEGY_VERSION:
            if self.repository.get_trade_by_date(session.trading_date) is None:
                return self._update_lifecycle(
                    session, Mission04LifecycleState.ERROR, now,
                    reason="Legacy session blocks new intrabar strategy entries.",
                )
            return Mission04Worker._evaluate_and_enter(self, session, window, now, lease)
        trade = self.repository.get_trade_by_date(session.trading_date)
        if trade is not None and trade.state not in (TradeState.OPEN, TradeState.RECOVERY_REQUIRED):
            return Mission04Worker._evaluate_and_enter(self, session, window, now, lease)
        if trade is not None:
            if now.astimezone(_IST).time() >= time(15, 0):
                return Mission04Worker._evaluate_and_enter(self, session, window, now, lease)
            if self.repository.has_stream_recovery_lock(trade.trade_id):
                return self._lock_stream_recovery(session, trade, now, lease)
            connected, gaps = self._latch.state()
            last_tick = self._latch.last_received_at()
            if (
                self._stream is None or not connected
                or self._position_stream_gaps is None
                or gaps != self._position_stream_gaps
                or session.auth_epoch != self._position_auth_epoch
                or last_tick is None
                or now - last_tick > self.execution_policy.quote_max_age
            ):
                return self._lock_stream_recovery(session, trade, now, lease)

        local = now.astimezone(_IST)
        cutoff = time(15, 0) if trade is not None else time(14, 30)
        if not time(9, 45) <= local.time() < cutoff:
            if trade is not None:
                return Mission04Worker._evaluate_and_enter(self, session, window, now, lease)
            return session
        if session.auth_baseline_at is None:
            raise WorkerRunError(
                "Authentication baseline is missing.", error_category="auth", retries=0
            )
        try:
            registry = self._selected_registry(session.trading_date, now)
            self._ensure_stream(registry.spot)
        except (RegistryResolutionError, MarketDataError, KiteAuthenticationError, OSError):
            if trade is None:
                raise
            return self._lock_stream_recovery(session, trade, self.clock(), lease)
        quote = self._latch.take()
        if quote is not None and self._setup is not None:
            if trade is None:
                session = self._handle_breach(session, window, lease, registry, self._setup, quote)
                trade = self.repository.get_trade_by_date(session.trading_date)
                if trade is not None and trade.state is TradeState.OPEN:
                    self._position_stream_gaps = self._latch.state()[1]
                    self._position_auth_epoch = session.auth_epoch
                    try:
                        self._watch_trade_targets(trade, lease)
                    except (RepositoryError, sqlite3.Error, ValueError):
                        return self._lock_stream_recovery(session, trade, self.clock(), lease)
                    self._setup = None
                    self._setup_bucket = None
                    return session
            elif self._setup.direction is not trade.direction:
                try:
                    self._pending_stop = (
                        self._persist_stop_signal(session, self._setup, quote), quote
                    )
                except (EntryDataError, MarketDataError, RepositoryError, sqlite3.Error, WorkerRunError):
                    return self._lock_stream_recovery(session, trade, self.clock(), lease)

        if trade is not None:
            try:
                self._watch_trade_targets(trade, lease)
                self._pending_target = self._latch.take_target()
                if self._pending_target is not None and self._pending_target.peak is not None:
                    peak = self._pending_target.peak
                    self.repository.record_trailing_peak(
                        trade, spot_price=float(peak[0]), observed_at=peak[1], lease=lease,
                    )
            except (RepositoryError, sqlite3.Error, ValueError):
                return self._lock_stream_recovery(session, trade, self.clock(), lease)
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
                setup = current_setup(
                    history.prepared, session_window=window, evaluated_at=now, cutoff=cutoff
                )
            except (CandleEngineError, StrategyDataError, EntryDataError, MarketDataError) as exc:
                if trade is not None:
                    return self._lock_stream_recovery(session, trade, self.clock(), lease)
                self._setup = None
                self._setup_bucket = None
                self._latch.arm(None, session.auth_baseline_at, now=self.clock())
                self._record_event(
                    session, "SETUP_DATA_UNVERIFIED", self.clock(),
                    {"category": type(exc).__name__}, EventSeverity.WARNING,
                )
                return self._update_lifecycle(
                    session, Mission04LifecycleState.ERROR, self.clock(),
                    reason="Intrabar setup data is unverified.",
                )
            if trade is not None and setup is not None and setup.direction is trade.direction:
                setup = None
            self._setup = setup
            self._setup_bucket = bucket
            self._setup_epoch = session.auth_epoch
            try:
                self._latch.arm(setup, session.auth_baseline_at, now=now)
                self._record_setup(session, setup, history.prepared, now, bucket)
                if trade is not None and setup is not None and self._pending_stop is None:
                    buffered = self._latch.take()
                    if buffered is not None and buffered.received_at > trade.entry_at:
                        self._pending_stop = (
                            self._persist_stop_signal(session, setup, buffered), buffered
                        )
            except (RepositoryError, sqlite3.Error, ValueError, MarketDataError, WorkerRunError):
                if trade is None:
                    raise
                self._pending_stop = None
                self._pending_target = None
                return self._lock_stream_recovery(session, trade, self.clock(), lease)
        if trade is not None:
            result = Mission04Worker._evaluate_and_enter(self, session, window, now, lease)
            if self._pending_stop is not None or self._pending_target is not None:
                self._pending_stop = None
                self._pending_target = None
                current = self.repository.get_trade(trade.trade_id)
                if current is None:
                    raise WorkerRunError(
                        "Open trade disappeared.", error_category="persistence", retries=0
                    )
                return self._lock_stream_recovery(session, current, self.clock(), lease)
            current = self.repository.get_trade_by_date(session.trading_date)
            try:
                self._watch_trade_targets(current, lease)
            except (RepositoryError, sqlite3.Error, ValueError):
                if current is None:
                    raise
                return self._lock_stream_recovery(session, current, self.clock(), lease)
            return result
        return self._update_lifecycle(
            session, Mission04LifecycleState.SCANNING, self.clock(),
            reason="Waiting for a fresh intrabar NIFTY spot breach.",
        )

    def _lock_stream_recovery(self, session, trade, now, lease):
        if not self.repository.has_stream_recovery_lock(trade.trade_id):
            persist_execution_event(
                self.repository, session_id=trade.session_id,
                event_type="RECOVERY_REQUIRED",
                idempotency_key=f"mission04:intrabar-stream-gap:{trade.trade_id}",
                occurred_at=now, severity=EventSeverity.ERROR,
                payload={"trade_id": trade.trade_id, "reason": "INTRABAR_STREAM_GAP", "paper_only": True},
            )
        if trade.state is TradeState.OPEN:
            self.repository.mark_trade_recovery_required(
                trade.trade_id,
                event_id=_stable_id("intrabar-stream-gap", trade.trade_id),
                idempotency_key=f"mission04:intrabar-stream-gap-trade:{trade.trade_id}",
                occurred_at=now, reason="INTRABAR_STREAM_GAP", lease=lease,
            )
        current = self.repository.get_session(session.session_id)
        if current is None:
            raise WorkerRunError(
                "Trading session disappeared.", error_category="persistence", retries=0
            )
        return self._update_lifecycle(
            current, Mission04LifecycleState.RECOVERY_REQUIRED, now,
            reason="An intrabar stream gap requires operator recovery.",
        )

    def _persist_stop_signal(self, session, setup, quote):
        now = self.clock()
        if session.auth_baseline_at is None or quote.source_timestamp is None:
            raise WorkerRunError(
                "Stop signal authentication or timestamp is unavailable.",
                error_category="market-data", retries=0,
            )
        if not evaluate_spot_tick(
            setup, quote, auth_baseline_at=session.auth_baseline_at, evaluated_at=quote.received_at,
            max_age=self.execution_policy.quote_max_age,
            clock_skew=self.execution_policy.quote_clock_skew,
            cutoff=time(15, 0),
        ):
            raise WorkerRunError(
                "Stop signal is no longer valid.", error_category="market-data", retries=0
            )
        evaluation_id, signal_id = str(uuid4()), str(uuid4())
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
            candle_b_close_at=setup.confirmation_close_at, strategy_version=STRATEGY_VERSION,
            result=EvaluationResult(setup.direction.value), evaluation_data=values, created_at=now,
        )
        signal = IntrabarSignal(
            signal_id=signal_id, evaluation_id=evaluation_id, session_id=session.session_id,
            direction=setup.direction, candle_a_open_at=setup.candle.candle_open_at,
            candle_b_open_at=setup.confirmation_open_at, opportunity_at=quote.received_at,
            strategy_version=STRATEGY_VERSION, values=values, created_at=now,
        )
        self.repository.persist_evaluation(evaluation)
        self.repository.persist_signal(signal)
        return signal
