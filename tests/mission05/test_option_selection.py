from datetime import date

import pytest

from app.mission04.models import Direction
from app.mission05.option_selection import (
    OptionSelectionError, next_week_expiry, option_strike, select_option_contract,
)


@pytest.mark.parametrize(("trading_date", "expected"), [
    (date(2026, 12, 28), date(2027, 1, 5)),
    (date(2027, 1, 3), date(2027, 1, 5)),
    (date(2027, 1, 18), date(2027, 1, 25)),
    (date(2027, 1, 25), date(2027, 2, 2)),
    (date(2027, 3, 22), date(2027, 3, 30)),
])
def test_next_week_uses_only_supplied_expiries(trading_date, expected):
    assert next_week_expiry(trading_date) == expected


def test_unlisted_next_week_expiry_fails_closed():
    with pytest.raises(OptionSelectionError):
        next_week_expiry(date(2027, 3, 29))


@pytest.mark.parametrize(("spot", "call", "put"), [
    (24500, 24600, 24400),
    (24510, 24600, 24400),
    (24524.99, 24600, 24400),
    (24525, 24650, 24450),
    (24549, 24650, 24450),
])
def test_strike_rounds_half_up_before_offset(spot, call, put):
    assert option_strike(spot, Direction.LONG) == (call, "CE")
    assert option_strike(spot, Direction.SHORT) == (put, "PE")


@pytest.mark.parametrize("spot", [0, -1, float("nan"), float("inf"), True])
def test_invalid_spot_cannot_select_an_option(spot):
    with pytest.raises(OptionSelectionError):
        option_strike(spot, Direction.LONG)


def test_contract_selection_uses_exact_master_identity_and_lot_size():
    row = {
        "exchange": "NFO", "segment": "NFO-OPT", "name": "NIFTY",
        "instrument_type": "PE", "expiry": date(2027, 1, 5), "strike": 24450,
        "tradingsymbol": "NIFTY-TEST-PE", "instrument_token": 12345,
        "lot_size": 65, "tick_size": 0.05,
    }
    contract = select_option_contract(
        [row], trading_date=date(2026, 12, 28), spot_price=24525, direction=Direction.SHORT,
    )
    assert (contract.symbol, contract.option_type, contract.strike, contract.lot_size) == (
        "NIFTY-TEST-PE", "PE", 24450, 65,
    )
    for records in ([], [row, row], [{**row, "lot_size": 0}]):
        with pytest.raises(OptionSelectionError):
            select_option_contract(
                records, trading_date=date(2026, 12, 28),
                spot_price=24525, direction=Direction.SHORT,
            )
