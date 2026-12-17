from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    RegistryResolutionError,
    resolve_instrument_registry,
    resolve_spot_instrument,
    select_monthly_futures_contract,
)


_IST = ZoneInfo("Asia/Kolkata")
_MASTER_FETCHED_AT = datetime(2030, 1, 1, 3, 0, tzinfo=timezone.utc)
_REFERENCE_AT = datetime(2030, 1, 1, 4, 0, tzinfo=timezone.utc)
_FRESHNESS = MasterFreshnessPolicy(max_age=timedelta(days=7))


def _spot(**overrides):
    record = {
        "tradingsymbol": "NIFTY 50",
        "exchange": "NSE",
        "segment": "INDICES",
        "instrument_type": "EQ",
        "instrument_token": 1001,
    }
    record.update(overrides)
    return record


def _future(
    *,
    expiry="2030-01-31",
    lot_size=42,
    token=2001,
    symbol="NIFTY30JANFUT",
    cycle="MONTHLY",
    underlying="NIFTY",
    exchange="NFO",
    segment="NFO-FUT",
    instrument_type="FUT",
):
    return {
        "tradingsymbol": symbol,
        "exchange": exchange,
        "segment": segment,
        "instrument_type": instrument_type,
        "instrument_token": token,
        "underlying": underlying,
        "contract_cycle": cycle,
        "expiry": expiry,
        "lot_size": lot_size,
    }


def _master(*futures, extra=()):
    return [_spot(), *futures, *extra]


def _trading_at(day, *, hour=10, minute=0, tz=_IST):
    return datetime(2030, 1, day, hour, minute, tzinfo=tz)


def _select(master, trading_at, *, fetched_at=_MASTER_FETCHED_AT, reference_at=_REFERENCE_AT):
    return select_monthly_futures_contract(
        master,
        trading_at=trading_at,
        master_fetched_at=fetched_at,
        reference_at=reference_at,
        freshness_policy=_FRESHNESS,
    )


def test_resolves_exact_nifty_50_spot_identity():
    record = _spot(tradingsymbol="  nifty   50 ")
    resolved = resolve_spot_instrument(
        [record],
        master_fetched_at=_MASTER_FETCHED_AT,
        reference_at=_REFERENCE_AT,
        freshness_policy=_FRESHNESS,
    )

    assert resolved.tradingsymbol == "NIFTY 50"
    assert resolved.exchange == "NSE"
    assert resolved.segment == "INDICES"
    assert resolved.instrument_type == "EQ"
    assert resolved.instrument_token == 1001


def test_zero_valid_spot_candidates_fail_closed_for_etfs_constituents_and_futures():
    rows = [
        _spot(tradingsymbol="NIFTYBEES", segment="NSE", instrument_token=1002),
        _spot(tradingsymbol="RELIANCE", segment="NSE", instrument_token=1003),
        _future(token=2001),
    ]

    with pytest.raises(RegistryResolutionError, match="no valid NIFTY 50 spot"):
        resolve_spot_instrument(
            rows,
            master_fetched_at=_MASTER_FETCHED_AT,
            reference_at=_REFERENCE_AT,
            freshness_policy=_FRESHNESS,
        )


def test_multiple_valid_spot_candidates_fail_closed():
    rows = [_spot(), _spot(instrument_token=1002)]

    with pytest.raises(RegistryResolutionError, match="ambiguous NIFTY 50 spot"):
        resolve_spot_instrument(
            rows,
            master_fetched_at=_MASTER_FETCHED_AT,
            reference_at=_REFERENCE_AT,
            freshness_policy=_FRESHNESS,
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"exchange": "BSE"},
        {"segment": "NSE"},
        {"instrument_type": "FUT"},
        {"instrument_token": None},
        {"instrument_token": 0},
    ],
)
def test_wrong_spot_exchange_segment_type_or_token_is_rejected(overrides):
    with pytest.raises(RegistryResolutionError):
        resolve_spot_instrument(
            [_spot(**overrides)],
            master_fetched_at=_MASTER_FETCHED_AT,
            reference_at=_REFERENCE_AT,
            freshness_policy=_FRESHNESS,
        )


@pytest.mark.parametrize(
    ("trading_day", "expected_symbol"),
    [(1, "NIFTY30JANFUT"), (23, "NIFTY30JANFUT"), (24, "NIFTY30FEBFUT")],
)
def test_day_of_month_policy_selects_preferred_month(trading_day, expected_symbol):
    result = _select(
        _master(
            _future(expiry="2030-01-31", token=2001, symbol="NIFTY30JANFUT"),
            _future(expiry="2030-02-28", token=2002, symbol="NIFTY30FEBFUT"),
            _future(expiry="2030-03-29", token=2003, symbol="NIFTY30MARFUT"),
        ),
        _trading_at(trading_day),
    )

    assert result.tradingsymbol == expected_symbol
    assert result.selection_reason == "PREFERRED_MONTH"


def test_trading_date_is_derived_in_asia_kolkata():
    # 20:00 UTC on Jan 23 is 01:30 IST on Jan 24; the next month is preferred.
    trading_at = datetime(2030, 1, 23, 20, 0, tzinfo=timezone.utc)
    result = _select(
        _master(
            _future(expiry="2030-01-31", token=2001, symbol="NIFTY30JANFUT"),
            _future(expiry="2030-02-28", token=2002, symbol="NIFTY30FEBFUT"),
        ),
        trading_at,
    )

    assert result.selection_date == date(2030, 1, 24)
    assert result.tradingsymbol == "NIFTY30FEBFUT"


def test_december_day_24_rolls_preference_into_next_calendar_year():
    trading_at = datetime(2030, 12, 24, 10, 0, tzinfo=_IST)
    result = select_monthly_futures_contract(
        _master(
            _future(
                expiry="2031-01-30",
                token=2001,
                symbol="SYNTHETIC-JAN31",
            ),
            _future(
                expiry="2031-02-27",
                token=2002,
                symbol="SYNTHETIC-FEB31",
            ),
        ),
        trading_at=trading_at,
        master_fetched_at=_MASTER_FETCHED_AT,
        reference_at=_REFERENCE_AT,
        freshness_policy=_FRESHNESS,
    )

    assert result.expiry == date(2031, 1, 30)
    assert result.selection_reason == "PREFERRED_MONTH"


@pytest.mark.parametrize(
    ("futures", "expected_expiry"),
    [
        (
            [
                _future(expiry="2030-01-10", token=2001, symbol="EXPIRED-JAN"),
                _future(expiry="2030-02-28", token=2002, symbol="NEXT-FEB"),
            ],
            date(2030, 2, 28),
        ),
        (
            [_future(expiry="2030-02-28", token=2002, symbol="NEXT-FEB")],
            date(2030, 2, 28),
        ),
    ],
)
def test_expired_or_missing_preferred_month_falls_forward(futures, expected_expiry):
    result = _select(_master(*futures), _trading_at(15))

    assert result.expiry == expected_expiry
    assert result.selection_reason == "NEXT_VALID_MONTH_FALLBACK"


def test_fallback_never_selects_an_earlier_month():
    with pytest.raises(RegistryResolutionError, match="no unexpired monthly"):
        _select(
            _master(_future(expiry="2030-01-31", token=2001, symbol="JAN-ONLY")),
            _trading_at(24),
        )


def test_weekly_options_wrong_underlying_and_other_exchanges_are_never_selected():
    invalid = [
        _future(cycle="WEEKLY", token=2001, symbol="WEEKLY"),
        _future(
            segment="NFO-OPT",
            instrument_type="CE",
            token=2002,
            symbol="OPTION",
        ),
        _future(underlying="BANKNIFTY", token=2003, symbol="BANK-FUT"),
        _future(exchange="NSE", token=2004, symbol="WRONG-EXCHANGE"),
        _future(segment="NFO-OPT", token=2005, symbol="WRONG-SEGMENT"),
    ]

    with pytest.raises(RegistryResolutionError, match="no NFO/NFO-FUT NIFTY monthly"):
        _select(_master(*invalid), _trading_at(15))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("instrument_token", None, "instrument_token"),
        ("expiry", None, "expiry"),
        ("expiry", "not-a-date", "expiry"),
        ("lot_size", None, "lot_size"),
        ("lot_size", 0, "lot_size"),
        ("lot_size", -5, "lot_size"),
        ("lot_size", 42.0, "lot_size"),
    ],
)
def test_invalid_futures_master_fields_are_rejected(field, value, message):
    record = _future(token=2001)
    if value is None:
        record.pop(field, None)
    else:
        record[field] = value

    with pytest.raises(RegistryResolutionError, match=message):
        _select(_master(record), _trading_at(15))


def test_duplicate_monthly_contract_rows_are_rejected():
    with pytest.raises(RegistryResolutionError, match="duplicate or ambiguous"):
        _select(
            _master(
                _future(token=2001, symbol="NIFTY30JAN-A"),
                _future(token=2002, symbol="NIFTY30JAN-B"),
            ),
            _trading_at(15),
        )


def test_selected_snapshot_carries_master_fingerprint_reason_and_actual_lot_size():
    master = _master(_future(lot_size=37))
    result = resolve_instrument_registry(
        master,
        trading_at=_trading_at(15),
        master_fetched_at=_MASTER_FETCHED_AT,
        reference_at=_REFERENCE_AT,
        freshness_policy=_FRESHNESS,
    )

    assert result.futures.lot_size == 37
    assert result.futures.master_fetched_at == _MASTER_FETCHED_AT
    assert len(result.futures.master_fingerprint) == 64
    assert result.futures.selection_date == date(2030, 1, 15)
    assert result.futures.selection_reason == "PREFERRED_MONTH"
    assert result.metadata.selection_reason == result.futures.selection_reason


def test_empty_or_malformed_master_data_is_rejected():
    with pytest.raises(RegistryResolutionError, match="empty"):
        _select([], _trading_at(15))
    with pytest.raises(RegistryResolutionError, match="not an object"):
        _select([None], _trading_at(15))
    with pytest.raises(RegistryResolutionError, match="invalid tradingsymbol"):
        _select([{"exchange": "NSE", "segment": "INDICES", "instrument_type": "EQ"}], _trading_at(15))


def test_master_freshness_requires_explicit_nonfuture_timestamp_and_policy():
    master = _master(_future())
    with pytest.raises(RegistryResolutionError, match="supplied and timezone-aware"):
        _select(master, _trading_at(15), fetched_at=None)
    with pytest.raises(RegistryResolutionError, match="future"):
        _select(
            master,
            _trading_at(15),
            fetched_at=datetime(2030, 1, 1, 5, 0, tzinfo=timezone.utc),
        )
    with pytest.raises(RegistryResolutionError, match="stale"):
        _select(
            master,
            _trading_at(15),
            reference_at=datetime(2030, 1, 10, tzinfo=timezone.utc),
        )


def test_master_requires_explicit_monthly_cycle_for_futures_rows():
    record = _future()
    record.pop("contract_cycle")

    with pytest.raises(RegistryResolutionError, match="contract_cycle"):
        _select(_master(record), _trading_at(15))


def test_selection_is_deterministic_for_explicit_reference_inputs():
    master = _master(
        _future(expiry="2030-01-31", token=2001, symbol="JAN"),
        _future(expiry="2030-02-28", token=2002, symbol="FEB"),
    )
    first = _select(master, _trading_at(23))
    second = _select(deepcopy(master), _trading_at(23))

    assert first == second


def test_master_fingerprint_is_independent_of_row_order():
    first = _select(
        _master(
            _future(expiry="2030-01-31", token=2001, symbol="JAN"),
            _future(expiry="2030-02-28", token=2002, symbol="FEB"),
        ),
        _trading_at(23),
    )
    second = _select(
        _master(
            _future(expiry="2030-02-28", token=2002, symbol="FEB"),
            _future(expiry="2030-01-31", token=2001, symbol="JAN"),
        ),
        _trading_at(23),
    )

    assert first.master_fingerprint == second.master_fingerprint
