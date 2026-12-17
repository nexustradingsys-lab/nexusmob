from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.mission04.instrument_registry import SelectedContract
from app.mission04.paper_execution import (
    FuturesQuote,
    FuturesQuoteStaleError,
    PaperExecutionPolicy,
    require_fresh_futures_quote,
)
from app.mission04.models import SelectedFuturesContract


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
BASE = datetime(2026, 12, 16, 9, 45, tzinfo=IST).astimezone(UTC)


def make_contract() -> SelectedContract:
    return SelectedContract(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="NIFTY26DEC-FUT",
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


def test_paper_execution_policy_requires_explicit_positive_tick():
    policy = PaperExecutionPolicy(
        futures_quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        price_tick=Decimal("0.05"),
        quote_clock_skew=timedelta(seconds=1),
    )
    assert policy.price_tick == Decimal("0.05")
