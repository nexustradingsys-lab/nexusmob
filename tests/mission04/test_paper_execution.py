from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.mission04.candle_engine import CandleSelectionResult, TradingSessionWindow
from app.mission04.instrument_registry import SelectedContract, SpotInstrument
from app.mission04.market_data import SpotQuote
from app.mission04.models import Direction, MarketRole, SessionState
from app.mission04.paper_execution import (
    FuturesQuote,
    FuturesQuoteStaleError,
    PaperEntryStatus,
    PaperExecutionPolicy,
    execute_paper_entry,
    require_fresh_futures_quote,
)
from app.mission04.trade_monitor import MonitorStatus, monitor_open_trade
from app.mission04.models import SelectedFuturesContract
from tests.mission04.conftest import make_session, make_signal


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
BASE = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)


def make_contract() -> SelectedContract:
    return SelectedContract(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="NIFTY26DECFUT",
        instrument_token=987654,
        underlying_identity="NIFTY",
        expiry=date(2026, 12, 31),
        lot_size=65,
        contract_cycle="MONTHLY",
        master_fetched_at=BASE,
        master_fingerprint="synthetic-fingerprint",
        selection_date=date(2026, 12, 16),
        selection_reason="PREFERRED_MONTH",
    )


def make_quote(contract: SelectedContract) -> FuturesQuote:
    return FuturesQuote(
        instrument=SelectedFuturesContract(
            exchange=contract.exchange,
            segment=contract.segment,
            instrument_type=contract.instrument_type,
            underlying=contract.underlying_identity,
            tradingsymbol=contract.tradingsymbol,
            instrument_token=contract.instrument_token,
            expiry=contract.expiry,
            lot_size=contract.lot_size,
            master_fetched_at=contract.master_fetched_at,
            master_fingerprint=contract.master_fingerprint,
        ),
        last_price=Decimal("25000"),
        tick_size=Decimal("0.05"),
        source_timestamp=BASE,
        received_at=BASE,
        source="synthetic",
    )


def test_paper_quote_must_be_fresh_for_decision_time():
    contract = make_contract()
    quote = make_quote(contract)
    try:
        require_fresh_futures_quote(
            quote,
            expected_instrument=quote.instrument,
            reference_at=BASE + timedelta(seconds=31),
            max_age=timedelta(seconds=30),
            clock_skew=timedelta(seconds=1),
        )
    except FuturesQuoteStaleError:
        pass
    else:
        raise AssertionError("Stale futures quote was accepted")


def test_paper_execution_policy_uses_quote_age_and_clock_skew_only():
    policy = PaperExecutionPolicy(
        quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        quote_clock_skew=timedelta(seconds=1),
    )
    assert policy.quote_max_age == timedelta(seconds=30)


def test_entry_fill_and_target_trigger_keep_futures_execution_separate_from_spot():
    trading_date = date(2026, 12, 16)
    entry_at = datetime(2026, 12, 16, 10, 1, tzinfo=IST)
    exit_check_at = entry_at + timedelta(seconds=20)
    session = make_session(
        session_id="separation-session",
        trading_date=trading_date,
        state=SessionState.ARMED,
        baseline=entry_at - timedelta(minutes=10),
    )
    signal = make_signal(
        signal_id="separation-signal",
        evaluation_id="separation-evaluation",
        session_id=session.session_id,
        opportunity_at=entry_at - timedelta(minutes=1),
        direction=Direction.LONG,
    )
    contract = make_contract()
    spot_instrument = SpotInstrument(
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        tradingsymbol="NIFTY 50",
        instrument_token=256265,
        underlying_identity="NIFTY 50",
    )
    policy = PaperExecutionPolicy(
        quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        quote_clock_skew=timedelta(seconds=1),
    )

    class _Repository:
        trade = None
        entry_snapshot = None
        exit_command = None
        events = []

        def get_session(self, session_id):
            return replace(
                session,
                state=SessionState.POSITION_OPEN
                if self.trade is not None
                else SessionState.ARMED,
            )

        def get_signal(self, signal_id):
            return signal if signal_id == signal.signal_id else None

        def get_trade_by_date(self, _trading_date):
            return self.trade

        def record_paper_entry(self, trade, *, entry_event, entry_snapshot, lease):
            self.trade = trade
            self.entry_snapshot = entry_snapshot
            return True

        def get_trade(self, trade_id):
            return self.trade if self.trade.trade_id == trade_id else None

        def latest_trade_snapshot(self, trade_id, *, role):
            assert role is MarketRole.FUTURES
            return self.entry_snapshot

        def persist_market_snapshot(self, snapshot):
            return True

        def persist_system_event(self, event):
            self.events.append(event)
            return True

        def record_paper_exit(self, command, *, lease):
            self.exit_command = command
            return True

    class _Spot:
        price = 22000.0
        checked_at = entry_at

        def fetch_latest_spot_quote(self, instrument):
            return SpotQuote(
                instrument=instrument,
                last_price=self.price,
                source_timestamp=self.checked_at,
                received_at=self.checked_at,
                source="synthetic-spot",
            )

    class _Futures:
        price = Decimal("25000.00")
        checked_at = entry_at
        requested_tokens = []

        def fetch_futures_quote(self, instrument):
            self.requested_tokens.append(instrument.instrument_token)
            return FuturesQuote(
                instrument=instrument,
                last_price=self.price,
                tick_size=Decimal("0.05"),
                source_timestamp=self.checked_at,
                received_at=self.checked_at,
                source="synthetic-futures",
            )

    repository = _Repository()
    spot = _Spot()
    futures = _Futures()
    session_window = TradingSessionWindow(
        trading_date=trading_date,
        open_at=datetime.combine(trading_date, time(9, 15), IST),
        close_at=datetime.combine(trading_date, time(15, 0), IST),
        calendar_version="synthetic-v1",
        source_reference="synthetic",
    )
    result = execute_paper_entry(
        repository,
        session,
        signal,
        contract,
        futures,
        spot_instrument=spot_instrument,
        spot_provider=spot,
        session_window=session_window,
        decision_at=entry_at,
        lease=object(),
        policy=policy,
    )

    assert result.status is PaperEntryStatus.ENTRY_RECORDED
    assert repository.trade.entry_price == 25000.0
    assert repository.trade.spot_entry_price == 22000.0
    assert repository.trade.target_basis == "SPOT"
    assert repository.trade.target_price == 22100.0
    assert futures.requested_tokens == [contract.instrument_token]

    spot.price = 22100.0
    spot.checked_at = exit_check_at
    futures.price = Decimal("25010.00")
    futures.checked_at = exit_check_at
    monitored = monitor_open_trade(
        repository,
        repository.trade.trade_id,
        contract,
        futures,
        spot_instrument=spot_instrument,
        spot_provider=spot,
        spot_candles=CandleSelectionResult((), (), ()),
        session_window=session_window,
        decision_at=exit_check_at,
        lease=object(),
        policy=policy,
    )

    assert monitored.status is MonitorStatus.EXITED
    assert repository.exit_command.reason.value == "TARGET"
    assert repository.exit_command.exit_price == 25010.0
    target_event = next(
        event
        for event in repository.events
        if event.event_type == "TARGET_REACHED"
    )
    assert target_event.payload["spot_cmp"] == "22100.0"
