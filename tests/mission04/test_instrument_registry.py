from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.mission04.futures_contract_schedule import (
    FUTURES_SYMBOLS_BY_MONTH,
    UnsupportedFuturesContractDate,
    select_futures_contract_for_time,
)
from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    RegistryResolutionError,
    resolve_instrument_registry,
    resolve_spot_instrument,
    select_monthly_futures_contract,
)


IST = ZoneInfo("Asia/Kolkata")
FRESHNESS = MasterFreshnessPolicy(max_age=timedelta(days=30))
FETCHED_AT = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def _spot(**overrides):
    return {
        "tradingsymbol": "NIFTY 50",
        "exchange": "NSE",
        "segment": "INDICES",
        "instrument_type": "EQ",
        "instrument_token": 256265,
        **overrides,
    }


def _future(symbol, expiry, token, **overrides):
    return {
        "tradingsymbol": symbol,
        "exchange": "NFO",
        "segment": "NFO-FUT",
        "instrument_type": "FUT",
        "instrument_token": token,
        "expiry": expiry,
        "lot_size": 65,
        "tick_size": 0.05,
        **overrides,
    }


def _records(*rows):
    expiries = {
        "NIFTY26DECFUT": date(2026, 12, 31),
        "NIFTY27JANFUT": date(2027, 1, 28),
        "NIFTY27FEBFUT": date(2027, 2, 25),
        "NIFTY27MARFUT": date(2027, 3, 25),
        "NIFTY27APRFUT": date(2027, 4, 29),
        "NIFTY27MAYFUT": date(2027, 5, 27),
    }
    futures = tuple(
        _future(symbol, expiry, 900000 + index)
        for index, (symbol, expiry) in enumerate(expiries.items())
    )
    return [_spot(), *futures, *rows]


def _select(records, at):
    return select_monthly_futures_contract(
        records,
        trading_at=at,
        master_fetched_at=FETCHED_AT,
        reference_at=max(at, FETCHED_AT),
        freshness_policy=FRESHNESS,
    )


@pytest.mark.parametrize(
    ("timestamp", "symbol"),
    [
        ("2026-12-01T10:00:00+05:30", "NIFTY26DECFUT"),
        ("2026-12-20T10:00:00+05:30", "NIFTY26DECFUT"),
        ("2026-12-21T10:00:00+05:30", "NIFTY27JANFUT"),
        ("2027-01-20T10:00:00+05:30", "NIFTY27JANFUT"),
        ("2027-01-21T10:00:00+05:30", "NIFTY27FEBFUT"),
        ("2027-02-21T10:00:00+05:30", "NIFTY27MARFUT"),
        ("2027-03-21T10:00:00+05:30", "NIFTY27APRFUT"),
        ("2027-04-21T10:00:00+05:30", "NIFTY27MAYFUT"),
        ("2027-05-20T10:00:00+05:30", "NIFTY27MAYFUT"),
    ],
)
def test_approved_schedule_selects_the_exact_symbol(timestamp, symbol):
    selected = select_futures_contract_for_time(datetime.fromisoformat(timestamp))
    assert selected.tradingsymbol == symbol


def test_mapping_contains_only_the_operator_supplied_contracts():
    assert dict(FUTURES_SYMBOLS_BY_MONTH) == {
        (2026, 12): "NIFTY26DECFUT",
        (2027, 1): "NIFTY27JANFUT",
        (2027, 2): "NIFTY27FEBFUT",
        (2027, 3): "NIFTY27MARFUT",
        (2027, 4): "NIFTY27APRFUT",
        (2027, 5): "NIFTY27MAYFUT",
    }


@pytest.mark.parametrize(
    "at",
    [
        datetime(2026, 11, 1, 10, tzinfo=IST),
        datetime(2027, 5, 21, 10, tzinfo=IST),
        datetime(2027, 6, 1, 10, tzinfo=IST),
    ],
)
def test_unsupported_mapping_ranges_fail_closed(at):
    with pytest.raises(UnsupportedFuturesContractDate):
        select_futures_contract_for_time(at)


def test_ist_date_controls_selection_at_utc_day_boundary():
    at = datetime(2026, 12, 20, 18, 30, tzinfo=timezone.utc)
    selected = select_futures_contract_for_time(at)
    assert selected.trading_date == date(2026, 12, 21)
    assert selected.tradingsymbol == "NIFTY27JANFUT"


def test_contract_resolves_exact_symbol_without_underlying_or_cycle_fields():
    at = datetime(2026, 12, 20, 10, tzinfo=IST)
    selected = _select(_records(), at)
    assert selected.tradingsymbol == "NIFTY26DECFUT"
    assert selected.instrument_token == 900000
    assert selected.lot_size == 65
    assert selected.expiry == date(2026, 12, 31)


def test_missing_or_ambiguous_selected_symbol_fails_closed():
    at = datetime(2026, 12, 20, 10, tzinfo=IST)
    records = _records()
    records = [row for row in records if row.get("tradingsymbol") != "NIFTY26DECFUT"]
    with pytest.raises(RegistryResolutionError, match="absent"):
        _select(records, at)

    with pytest.raises(RegistryResolutionError, match="ambiguous"):
        _select(
            _records(
                _future("NIFTY26DECFUT", date(2026, 12, 30), 990001)
            ),
            at,
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"exchange": "BSE"},
        {"segment": "NFO-OPT"},
        {"instrument_type": "OPT"},
        {"expiry": date(2027, 1, 28)},
        {"lot_size": 0},
        {"tick_size": 0},
    ],
)
def test_selected_contract_with_wrong_identity_or_invalid_metadata_fails(overrides):
    at = datetime(2026, 12, 20, 10, tzinfo=IST)
    bad = _future("NIFTY26DECFUT", date(2026, 12, 31), 900001)
    bad.update(overrides)
    with pytest.raises(RegistryResolutionError):
        _select(_records(bad), at)


def test_expired_exact_selected_contract_does_not_fall_back():
    at = datetime(2026, 12, 20, 10, tzinfo=IST)
    rows = _records()
    rows = [
        row
        if row.get("tradingsymbol") != "NIFTY26DECFUT"
        else _future("NIFTY26DECFUT", date(2026, 12, 19), 900000)
        for row in rows
    ]
    with pytest.raises(RegistryResolutionError, match="expired"):
        _select(rows, at)


def test_spot_identity_requires_exact_exchange_symbol_and_token():
    spot = resolve_spot_instrument(
        [_spot()],
        master_fetched_at=FETCHED_AT,
        reference_at=FETCHED_AT,
        freshness_policy=FRESHNESS,
    )
    assert (spot.exchange, spot.tradingsymbol, spot.instrument_token) == (
        "NSE",
        "NIFTY 50",
        256265,
    )
    for bad in (
        _spot(instrument_token=256266),
        _spot(tradingsymbol="NIFTYBEES"),
        _spot(exchange="BSE"),
        _spot(segment="NSE"),
        _spot(instrument_type="FUT"),
    ):
        with pytest.raises(RegistryResolutionError):
            resolve_spot_instrument(
                [bad],
                master_fetched_at=FETCHED_AT,
                reference_at=FETCHED_AT,
                freshness_policy=FRESHNESS,
            )


def test_calendar_is_not_consulted_for_contract_selection():
    saturday = datetime(2026, 12, 19, 10, tzinfo=IST)
    selected = _select(_records(), saturday)
    assert selected.tradingsymbol == "NIFTY26DECFUT"
