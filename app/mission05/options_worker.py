from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.auth.zerodha import KiteAuthenticationError
from app.mission04.calendar import CalendarStatus
from app.mission04.candle_engine import CandleEngineError, TradingSessionWindow
from app.mission04.market_data import MarketDataError, require_fresh_quote
from app.mission04.models import (
    Direction, EvaluationResult, EventSeverity, Mission04LifecycleState,
    ScanEvaluation, SessionState,
)
from app.mission04.repository import RepositoryError, StaleWorkerLeaseError
from app.mission04.strategy_history import load_strategy_history
from app.mission04.trade_events import persist_execution_event
from app.mission04.worker import WorkerRunError
from app.mission05.entry_engine import EntryDataError, current_setup, evaluate_spot_tick
from app.mission05.models import IntrabarSignal
from app.mission05.option_ledger import OptionEntry, OptionLedger
from app.mission05.option_market_data import OptionMarketDataError
from app.mission05.option_selection import OptionSelectionError
from app.mission05.worker import Mission05Worker


_IST = ZoneInfo("Asia/Kolkata")
_LOGGER = logging.getLogger(__name__)
_DATA_ERRORS = (
    CandleEngineError, EntryDataError, MarketDataError, KiteAuthenticationError,
    OptionMarketDataError, OptionSelectionError, OSError, ValueError,
)


def _approved_provisional_calendar(result):
    return (
        result.provisional
        and result.calendar_version == "PROVISIONAL_OPERATOR_PROVIDED:2027"
        and date(2027, 1, 1) <= result.trading_date <= date(2027, 3, 30)
    )


class Mission05OptionsWorker(Mission05Worker):
    stream_cutoff = time(15, 0)

    def __init__(self, *args, option_provider, **kwargs):
        super().__init__(*args, **kwargs)
        self.options = option_provider
        self.ledger = OptionLedger(self.repository)
        self._option_auth_epoch = None
        self._tracked_trade = None
        self._position_gaps = None
        self._position_auth_epoch = None

    def run_forever(self, *, stop_requested, wait, max_consecutive_failures=5):
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be positive.")
        failures = 0
        try:
            self.start()
            while not stop_requested():
                started = self.clock()
                try:
                    self.run_cycle()
                    failures = 0
                except StaleWorkerLeaseError:
                    self._lease = None
                    raise
                except Exception as exc:
                    failures += 1
                    _LOGGER.error(
                        "Mission 05 options cycle failed category=%s consecutive_failures=%d",
                        type(exc).__name__, failures,
                    )
                    if failures >= max_consecutive_failures:
                        raise WorkerRunError(
                            "Mission 05 options worker stopped after repeated failures.",
                            error_category=type(exc).__name__, retries=failures,
                        ) from exc
                now = self.clock()
                local = now.astimezone(_IST)
                delay = min(30.0, self._seconds_until_next_cycle(now))
                if local.time() < time(15):
                    cutoff = datetime.combine(local.date(), time(15), _IST)
                    delay = min(delay, max(0.001, (cutoff - local).total_seconds()))
                delay = max(0.001, delay - (self.clock() - started).total_seconds())
                self._wait_for_work(delay, stop_requested, wait)
        finally:
            self._stop_stream()
            self.stop()

    def run_cycle(self):
        lease = self.start()
        now = self.clock()
        local = now.astimezone(_IST)
        if local.time() < time(9, 10):
            return None
        unresolved = self.ledger.unresolved()
        legacy = self.repository.unresolved_trades()
        if legacy:
            for trade in legacy:
                if trade.state.value == "OPEN":
                    self.repository.mark_trade_recovery_required(
                        trade.trade_id, event_id=f"mission05-legacy-recovery:{trade.trade_id}",
                        idempotency_key=f"mission05:legacy-recovery:{trade.trade_id}",
                        occurred_at=now, reason="LEGACY_FUTURES_POSITION", lease=lease,
                    )
                session = self.repository.get_session(trade.session_id)
                if session is not None:
                    persist_execution_event(
                        self.repository, session_id=session.session_id,
                        event_type="RECOVERY_REQUIRED",
                        idempotency_key=f"mission05:legacy-alert:{trade.trade_id}",
                        occurred_at=trade.entry_at, severity=EventSeverity.ERROR,
                        payload={"trade_id": trade.trade_id, "reason": "LEGACY_FUTURES_POSITION",
                                 "paper_only": True},
                    )
            self._stop_stream()
            return None
        if len(unresolved) > 1 or any(trade.trading_date != local.date() for trade in unresolved):
            for trade in unresolved:
                self.ledger.mark_recovery(
                    trade, at=now, reason="PRIOR_OR_MULTIPLE_OPTION_POSITIONS", lease=lease,
                )
            self._stop_stream()
            return None
        session = self.ensure_session()
        trades = self.ledger.for_date(local.date())
        trade = unresolved[0] if unresolved else None
        if trade is None and (trades or self.repository.get_trade_by_date(local.date()) is not None):
            self._stop_stream()
            return self._update_lifecycle(
                session, Mission04LifecycleState.DAY_COMPLETE, now,
                reason="The paper-trading day has already completed.",
            )
        if session.strategy_version != self.session_strategy_version:
            if trade is not None:
                return self._recover(session, trade, now, lease, "STRATEGY_VERSION_MISMATCH")
            return self._update_lifecycle(
                session, Mission04LifecycleState.ERROR, now,
                reason="A legacy session blocks new option entries for this trading date.",
            )
        calendar = self.calendar.evaluate(local.date(), checked_at=now)
        if calendar.status is not CalendarStatus.OPEN or (
            calendar.provisional and not _approved_provisional_calendar(calendar)
        ):
            if trade is not None:
                return self._recover(session, trade, now, lease, "CALENDAR_UNVERIFIED")
            return self._update_lifecycle(
                session, Mission04LifecycleState.ERROR, now,
                reason="A verified trading calendar is required.",
            )
        window = TradingSessionWindow(
            trading_date=local.date(),
            open_at=datetime.combine(
                local.date(),
                calendar.special_session.open_time if calendar.special_session else time(9, 15),
                _IST,
            ),
            close_at=datetime.combine(local.date(), time(15), _IST),
            calendar_version=calendar.calendar_version or "unverified",
            source_reference=calendar.reason,
        )
        if trade is None and local.time() >= time(14, 30):
            if session.state is SessionState.CALENDAR_CHECK:
                session = self.repository.update_session_state(
                    session.session_id, expected_version=session.version,
                    new_state=SessionState.WAITING_AUTH, updated_at=now, lease=lease,
                    calendar_version=calendar.calendar_version,
                )
            if session.state in (SessionState.WAITING_AUTH, SessionState.ARMED, SessionState.SCANNING):
                session = self.repository.update_session_state(
                    session.session_id, expected_version=session.version,
                    new_state=SessionState.NO_TRADE, updated_at=now, lease=lease,
                    reason="Entry cutoff 14:30 reached.",
                )
            return self._update_lifecycle(
                session, Mission04LifecycleState.DAY_LOCKED, now,
                reason="No option entry after the 14:30 cutoff.",
            )
        try:
            auth = self.authentication.verify(now)
        except (MarketDataError, KiteAuthenticationError, OSError):
            auth = None
        if auth is None or not auth.authenticated:
            if trade is not None:
                return self._recover(session, trade, now, lease, "AUTHENTICATION_UNAVAILABLE")
            self._stop_stream()
            return self._update_lifecycle(
                session, Mission04LifecycleState.WAITING_FOR_AUTH, now,
                reason="Verified Kite authentication is unavailable.",
            )
        if session.auth_baseline_at is None:
            if session.state is SessionState.CALENDAR_CHECK:
                session = self.repository.update_session_state(
                    session.session_id, expected_version=session.version,
                    new_state=SessionState.WAITING_AUTH, updated_at=now, lease=lease,
                    calendar_version=calendar.calendar_version,
                )
            session = self.repository.update_session_state(
                session.session_id, expected_version=session.version, new_state=SessionState.ARMED,
                updated_at=now, lease=lease, calendar_version=calendar.calendar_version,
                auth_epoch=auth.session_epoch, auth_baseline_at=auth.verified_at,
            )
        elif session.auth_epoch != auth.session_epoch:
            if trade is not None and local.time() < time(15):
                return self._recover(session, trade, now, lease, "AUTHENTICATION_CHANGED")
            if trade is not None:
                session = self.repository.refresh_authentication_baseline(
                    session.session_id, auth_epoch=auth.session_epoch,
                    auth_baseline_at=auth.verified_at, updated_at=now, lease=lease,
                )
            else:
                session = self.repository.refresh_entry_authentication(
                    session, auth_epoch=auth.session_epoch,
                    auth_baseline_at=auth.verified_at, updated_at=now, lease=lease,
                )
        try:
            if self._option_auth_epoch != auth.session_epoch:
                self.options.verify()
                self._option_auth_epoch = auth.session_epoch
            instrument = self.spot_provider.spot_instrument(now)
            if trade is not None and local.time() >= time(15):
                return self._square_off(session, trade, instrument, lease)
            if trade is not None and trade.status == "RECOVERY_REQUIRED":
                return self._recover(session, trade, now, lease, trade.recovery_reason or "RECOVERY_REQUIRED")
            if trade is not None:
                connected, gaps = self._latch.state()
                last_tick = self._latch.last_received_at()
                if (
                    self._tracked_trade != trade.trade_id or self._stream is None or not connected
                    or gaps != self._position_gaps or session.auth_epoch != self._position_auth_epoch
                    or last_tick is None or now - last_tick > self.execution_policy.quote_max_age
                ):
                    return self._recover(session, trade, now, lease, "INTRABAR_STREAM_GAP")
            if local.time() < time(9, 45):
                return self._update_lifecycle(
                    session, Mission04LifecycleState.SESSION_ARMED, now, reason="Authentication verified."
                )
            self._ensure_stream(instrument)
            if trade is not None:
                self._require_continuous_stream(self.clock())
            result = self._process_stream(session, trade, window, instrument, lease)
            self._flush_stream_events(result, self.clock())
            return result
        except _DATA_ERRORS as exc:
            self._record_event(
                session, "OPTION_DATA_UNVERIFIED", self.clock(),
                {"category": type(exc).__name__, "paper_only": True}, EventSeverity.WARNING,
            )
            current_open = self.ledger.unresolved()
            if current_open:
                return self._recover(session, current_open[0], self.clock(), lease, "OPTION_DATA_UNVERIFIED")
            if self._setup is not None and session.auth_baseline_at is not None:
                self._latch.arm(self._setup, session.auth_baseline_at, now=self.clock())
            return self._update_lifecycle(
                session, Mission04LifecycleState.ERROR, self.clock(),
                reason=f"Option market data is unverified ({type(exc).__name__}).",
            )
        except StaleWorkerLeaseError:
            raise
        except (RepositoryError, sqlite3.Error) as exc:
            current_open = self.ledger.unresolved()
            if current_open:
                _LOGGER.error("Option persistence failure category=%s", type(exc).__name__)
                return self._recover(
                    session, current_open[0], self.clock(), lease, "OPTION_PERSISTENCE_UNVERIFIED"
                )
            raise

    def _process_stream(self, session, trade, window, instrument, lease):
        now = self.clock()
        quote = self._latch.take()
        if quote is not None and self._setup is not None:
            if trade is None:
                session = self._enter(session, instrument, self._setup, quote, lease)
                trades = self.ledger.for_date(session.trading_date)
                trade = trades[-1] if trades and trades[-1].status == "OPEN" else None
            elif self._setup.direction is not trade.direction and quote.received_at > trade.entry_at:
                signal = self._persist_signal(session, self._setup, quote, time(15))
                if signal is not None:
                    return self._stop_or_reverse(session, trade, signal, quote, instrument, lease)

        if trade is not None:
            self._watch_targets(trade, lease)
            trigger = self._latch.take_target()
            if trigger is not None:
                return self._target_exit(session, trade, trigger, instrument, lease)

        now = self.clock()
        local = now.astimezone(_IST)
        if local.time() >= time(15) and trade is not None:
            return self._square_off(session, trade, instrument, lease)
        bucket = local.replace(minute=(local.minute // 15) * 15, second=0, microsecond=0)
        if self._setup_bucket != bucket or self._setup_epoch != session.auth_epoch:
            history = load_strategy_history(
                self.spot_provider, instrument, self.calendar,
                session_window=window, requested_at=now, clock=self.clock,
                previous_calendar=self.previous_calendar,
                allow_provisional=_approved_provisional_calendar,
            )
            now = history.evaluated_at
            setup = current_setup(
                history.prepared, session_window=window, evaluated_at=now,
                cutoff=time(15) if trade is not None else time(14, 30),
            )
            if trade is not None and setup is not None and setup.direction is trade.direction:
                setup = None
            self._setup = setup
            self._setup_bucket = bucket
            self._setup_epoch = session.auth_epoch
            self._latch.arm(setup, session.auth_baseline_at, now=now)
            self._record_setup(session, setup, history.prepared, now, bucket)
        if trade is not None:
            self._watch_targets(trade, lease)
            quote = self._option_quote(trade)
            self.ledger.record_quote(trade, quote, lease=lease)
        current = self.repository.get_session(session.session_id)
        return self._update_lifecycle(
            current, Mission04LifecycleState.POSITION_OPEN if trade else Mission04LifecycleState.SCANNING,
            self.clock(), reason="Monitoring option position." if trade else "Waiting for a fresh spot breach.",
        )

    def _persist_signal(self, session, setup, quote, cutoff):
        now = self.clock()
        if session.auth_baseline_at is None or quote.source_timestamp is None:
            raise EntryDataError("Signal authentication baseline or source time is unavailable.")
        if not evaluate_spot_tick(
            setup, quote, auth_baseline_at=session.auth_baseline_at,
            evaluated_at=now, max_age=self.execution_policy.quote_max_age,
            clock_skew=self.execution_policy.quote_clock_skew, cutoff=cutoff,
        ):
            return None
        evaluation_id, signal_id = str(uuid4()), str(uuid4())
        values = {
            "direction": setup.direction.value,
            "candle_a": {
                "open_at": setup.candle.candle_open_at.isoformat(),
                "open": setup.candle.open, "high": setup.candle.high,
                "low": setup.candle.low, "close": setup.candle.close, "dwma": setup.dwma,
            },
            "confirmation_open_at": setup.confirmation_open_at.isoformat(),
            "confirmation_close_at": setup.confirmation_close_at.isoformat(),
            "breakout_level": float(setup.breakout_level), "spot_price": quote.last_price,
            "tick_source_at": quote.source_timestamp.isoformat(),
            "tick_received_at": quote.received_at.isoformat(),
        }
        self.repository.persist_evaluation(ScanEvaluation(
            evaluation_id=evaluation_id, session_id=session.session_id,
            candle_b_close_at=setup.confirmation_close_at,
            strategy_version=self.session_strategy_version,
            result=EvaluationResult(setup.direction.value), evaluation_data=values, created_at=now,
        ))
        signal = IntrabarSignal(
            signal_id=signal_id, evaluation_id=evaluation_id, session_id=session.session_id,
            direction=setup.direction, candle_a_open_at=setup.candle.candle_open_at,
            candle_b_open_at=setup.confirmation_open_at, opportunity_at=quote.received_at,
            strategy_version=self.session_strategy_version, values=values, created_at=now,
        )
        self.repository.persist_signal(signal)
        return signal

    def _entry(self, signal, session, instrument):
        spot = self.spot_provider.fetch_latest_spot_quote(instrument)
        contract = self.options.select(spot.last_price, signal.direction)
        quote = self.options.quote(contract)
        now = self.clock()
        require_fresh_quote(
            spot, reference_at=now, max_age=self.execution_policy.quote_max_age,
            clock_skew=self.execution_policy.quote_clock_skew,
        )
        self._require_fresh_option(quote, now)
        source_at = datetime.fromisoformat(signal.values["tick_source_at"])
        if now - source_at > self.execution_policy.quote_max_age:
            raise OptionMarketDataError("Spot breakout expired before option entry.")
        if now >= signal.candle_b_open_at + timedelta(minutes=15):
            raise OptionMarketDataError("Signal expired before option entry.")
        if now.astimezone(_IST).time() >= time(14, 30):
            raise OptionMarketDataError("Option entry cutoff has passed.")
        return OptionEntry(
            signal.signal_id, session.session_id, session.trading_date, signal.direction,
            Decimal(str(spot.last_price)), quote, now,
        )

    def _enter(self, session, instrument, setup, tick, lease):
        connected, initial_gaps = self._latch.state()
        if not connected:
            raise OptionMarketDataError("Spot stream is disconnected before entry.")
        signal = self._persist_signal(session, setup, tick, time(14, 30))
        if signal is None:
            self._latch.arm(setup, session.auth_baseline_at, now=self.clock())
            return session
        entry = self._entry(signal, session, instrument)
        connected, gaps = self._latch.state()
        if not connected or gaps != initial_gaps:
            raise OptionMarketDataError("Spot stream changed during option entry.")
        trade = self.ledger.enter(entry, lease=lease)
        try:
            self._track(trade, session, lease, expected_gaps=initial_gaps)
        except OptionMarketDataError:
            self.ledger.mark_recovery(
                trade, at=self.clock(), reason="INTRABAR_STREAM_GAP", lease=lease,
            )
            raise
        current = self.repository.get_session(session.session_id)
        return self._update_lifecycle(
            current, Mission04LifecycleState.POSITION_OPEN, self.clock(),
            reason="Two paper option lots opened.",
        )

    def _track(self, trade, session, lease, *, expected_gaps=None):
        connected, gaps = self._latch.state()
        if not connected or (expected_gaps is not None and gaps != expected_gaps):
            raise OptionMarketDataError("Spot stream disconnected during option entry.")
        self._tracked_trade = trade.trade_id
        self._position_gaps = gaps
        self._position_auth_epoch = session.auth_epoch
        self._setup = None
        self._setup_bucket = None
        self._watch_targets(trade, lease)

    def _watch_targets(self, trade, lease):
        first_exited = trade.lots[0].exit_at is not None
        self._latch.watch_targets(
            trade.direction, float(trade.entry_spot), after=trade.entry_at,
            first_lot_exited=first_exited,
            initial_peak=(float(trade.peak_spot), trade.peak_at)
            if first_exited and trade.peak_spot is not None and trade.peak_at is not None else None,
        )
        peak = self._latch.target_peak()
        if first_exited and peak is not None:
            self.ledger.update_peak(trade, spot=peak[0], at=peak[1], lease=lease)

    def _option_quote(self, trade):
        contract = self.options.select(float(trade.entry_spot), trade.direction)
        if contract != trade.contract:
            raise OptionMarketDataError("Persisted option identity no longer matches the master.")
        quote = self.options.quote(trade.contract)
        self._require_fresh_option(quote, self.clock())
        return quote

    def _require_fresh_option(self, quote, now):
        age = now.astimezone(timezone.utc) - quote.source_at.astimezone(timezone.utc)
        if (
            age > self.execution_policy.quote_max_age
            or age < -self.execution_policy.quote_clock_skew
            or quote.received_at > now + self.execution_policy.quote_clock_skew
        ):
            raise OptionMarketDataError("Option quote expired before execution.")

    def _target_exit(self, session, trade, trigger, instrument, lease):
        quote = self._option_quote(trade)
        now = self.clock()
        if now.astimezone(_IST).time() >= time(15):
            return self._square_off(session, trade, instrument, lease)
        self._require_continuous_stream(now)
        require_fresh_quote(
            trigger.quote, reference_at=now, max_age=self.execution_policy.quote_max_age,
            clock_skew=self.execution_policy.quote_clock_skew,
        )
        pending = self._latch.take()
        if (
            pending is not None and pending.received_at > trade.entry_at
            and self._setup is not None and self._setup.direction is not trade.direction
        ):
            signal = self._persist_signal(session, self._setup, pending, time(15))
            if signal is not None:
                return self._stop_or_reverse(session, trade, signal, pending, instrument, lease)
        self._require_fresh_option(quote, self.clock())
        trade = self.ledger.get(trade.trade_id)
        if trade is None:
            raise RepositoryError("Option position disappeared.")
        progress = Decimal(str(trigger.quote.last_price)) - trade.entry_spot
        if trade.direction is Direction.SHORT:
            progress = -progress
        first = trade.lots[0].exit_at is None
        reason = "TARGET_50" if first else ("TARGET_100" if progress >= 100 else "TRAILING_30")
        self.ledger.exit(
            trade, lot_numbers=(1,) if first else (2,), quote=quote,
            spot=Decimal(str(trigger.quote.last_price)), at=self.clock(),
            observed_at=trigger.quote.received_at if first else None, reason=reason, lease=lease,
        )
        current = self.repository.get_session(session.session_id)
        if first:
            current_trade = self.ledger.get(trade.trade_id)
            self._watch_targets(current_trade, lease)
            return self._update_lifecycle(
                current, Mission04LifecycleState.POSITION_OPEN, self.clock(),
                reason="First option lot exited; trailing second lot.",
            )
        self._stop_stream()
        return self._update_lifecycle(
            current, Mission04LifecycleState.DAY_COMPLETE, self.clock(), reason="Option position exited.",
        )

    def _stop_or_reverse(self, session, trade, signal, tick, instrument, lease):
        outgoing = self._option_quote(trade)
        reversal = None
        if (
            self.clock().astimezone(_IST).time() <= time(12, 45)
            and len(self.ledger.for_date(trade.trading_date)) == 1
        ):
            try:
                reversal = self._entry(signal, session, instrument)
                self._require_fresh_option(outgoing, self.clock())
            except _DATA_ERRORS as exc:
                self._record_event(
                    session, "OPTION_REVERSAL_BLOCKED", self.clock(),
                    {"category": type(exc).__name__, "paper_only": True}, EventSeverity.WARNING,
                )
                reversal = None
                outgoing = self._option_quote(trade)
        if self.clock().astimezone(_IST).time() >= time(15):
            return self._square_off(session, trade, instrument, lease)
        self._require_continuous_stream(self.clock())
        require_fresh_quote(
            tick, reference_at=self.clock(), max_age=self.execution_policy.quote_max_age,
            clock_skew=self.execution_policy.quote_clock_skew,
        )
        self._require_fresh_option(outgoing, self.clock())
        if reversal is not None:
            self._require_fresh_option(reversal.quote, self.clock())
        decision_at = self.clock()
        if reversal is not None:
            if (
                decision_at.astimezone(_IST).time() > time(12, 45)
                or decision_at >= signal.candle_b_open_at + timedelta(minutes=15)
            ):
                reversal = None
            else:
                reversal = replace(reversal, at=decision_at)
        trade = self.ledger.get(trade.trade_id)
        remaining = tuple(lot.number for lot in trade.lots if lot.exit_at is None)
        new_trade = self.ledger.exit(
            trade, lot_numbers=remaining, quote=outgoing, spot=Decimal(str(tick.last_price)),
            at=decision_at, reason="STOP_LOSS", lease=lease, reversal=reversal,
        )
        current = self.repository.get_session(session.session_id)
        if new_trade is not None:
            try:
                self._track(new_trade, current, lease, expected_gaps=self._position_gaps)
            except OptionMarketDataError:
                self.ledger.mark_recovery(
                    new_trade, at=self.clock(), reason="INTRABAR_STREAM_GAP", lease=lease,
                )
                raise
            return self._update_lifecycle(
                current, Mission04LifecycleState.POSITION_OPEN, self.clock(),
                reason="Paper option position reversed on the opposite signal.",
            )
        self._stop_stream()
        return self._update_lifecycle(
            current, Mission04LifecycleState.DAY_COMPLETE, self.clock(), reason="Option stop exited.",
        )

    def _require_continuous_stream(self, now):
        connected, gaps = self._latch.state()
        last_tick = self._latch.last_received_at()
        if (
            not connected or gaps != self._position_gaps or last_tick is None
            or now - last_tick > self.execution_policy.quote_max_age
        ):
            raise OptionMarketDataError("Option exit stream continuity is unverified.")

    def _square_off(self, session, trade, instrument, lease):
        quote = self._option_quote(trade)
        try:
            spot = self.spot_provider.fetch_latest_spot_quote(instrument)
            require_fresh_quote(
                spot, reference_at=self.clock(), max_age=self.execution_policy.quote_max_age,
                clock_skew=self.execution_policy.quote_clock_skew,
            )
            spot_value = Decimal(str(spot.last_price))
        except (MarketDataError, KiteAuthenticationError, OSError, ValueError):
            spot_value = None
        self._require_fresh_option(quote, self.clock())
        trade = self.ledger.get(trade.trade_id)
        self.ledger.exit(
            trade, lot_numbers=tuple(lot.number for lot in trade.lots if lot.exit_at is None),
            quote=quote, spot=spot_value, at=self.clock(), reason="SQUARE_OFF", lease=lease,
        )
        self._stop_stream()
        current = self.repository.get_session(session.session_id)
        return self._update_lifecycle(
            current, Mission04LifecycleState.DAY_COMPLETE, self.clock(),
            reason="Remaining paper option lots squared off.",
        )

    def _recover(self, session, trade, now, lease, reason):
        self.ledger.mark_recovery(trade, at=now, reason=reason, lease=lease)
        self._stop_stream()
        current = self.repository.get_session(session.session_id)
        return self._update_lifecycle(
            current, Mission04LifecycleState.RECOVERY_REQUIRED, now,
            reason=f"Option recovery required: {reason}.",
        )
