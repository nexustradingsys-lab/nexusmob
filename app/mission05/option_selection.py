"""Approved expiry and exact instrument selection for Mission 05."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable, Mapping

from app.mission04.models import Direction


OPTION_EXPIRIES_2027 = (
    date(2027, 1, 5), date(2027, 1, 12), date(2027, 1, 19), date(2027, 1, 25),
    date(2027, 2, 2), date(2027, 2, 9), date(2027, 2, 16), date(2027, 2, 23),
    date(2027, 3, 2), date(2027, 3, 9), date(2027, 3, 16), date(2027, 3, 23),
    date(2027, 3, 30),
)


class OptionSelectionError(ValueError):
    pass


@dataclass(frozen=True)
class OptionContract:
    symbol: str
    instrument_token: int
    expiry: date
    strike: int
    option_type: str
    lot_size: int
    tick_size: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise OptionSelectionError("Option symbol is required.")
        if (
            isinstance(self.instrument_token, bool) or not isinstance(self.instrument_token, int)
            or self.instrument_token <= 0 or isinstance(self.strike, bool)
            or not isinstance(self.strike, int) or self.strike <= 0
            or isinstance(self.lot_size, bool) or not isinstance(self.lot_size, int)
            or self.lot_size <= 0
        ):
            raise OptionSelectionError("Option identity, strike or lot size is invalid.")
        if not isinstance(self.expiry, date) or isinstance(self.expiry, datetime):
            raise OptionSelectionError("Option expiry must be a date.")
        if self.option_type not in {"CE", "PE"}:
            raise OptionSelectionError("Option type must be CE or PE.")
        if not isinstance(self.tick_size, Decimal) or not self.tick_size.is_finite() or self.tick_size <= 0:
            raise OptionSelectionError("Option tick size must be positive.")


def next_week_expiry(trading_date: date) -> date:
    if not isinstance(trading_date, date) or isinstance(trading_date, datetime):
        raise TypeError("trading_date must be a date.")
    next_monday = trading_date + timedelta(days=7 - trading_date.weekday())
    end = next_monday + timedelta(days=7)
    matches = [expiry for expiry in OPTION_EXPIRIES_2027 if next_monday <= expiry < end]
    if len(matches) != 1:
        raise OptionSelectionError("Next week's approved NIFTY option expiry is unavailable.")
    return matches[0]


def option_strike(spot_price: float, direction: Direction) -> tuple[int, str]:
    if isinstance(spot_price, bool):
        raise OptionSelectionError("Spot price must be finite and positive.")
    try:
        price = Decimal(str(spot_price))
    except (InvalidOperation, ValueError) as exc:
        raise OptionSelectionError("Spot price must be finite and positive.") from exc
    if not price.is_finite() or price <= 0:
        raise OptionSelectionError("Spot price must be finite and positive.")
    if not isinstance(direction, Direction):
        raise TypeError("Option direction must be LONG or SHORT.")
    try:
        rounded = int((price / 50).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * 50)
    except InvalidOperation as exc:
        raise OptionSelectionError("Spot price is outside the supported range.") from exc
    strike = rounded + (100 if direction is Direction.LONG else -100)
    if strike <= 0:
        raise OptionSelectionError("Selected option strike must be positive.")
    return strike, "CE" if direction is Direction.LONG else "PE"


def select_option_contract(
    records: Iterable[Mapping[str, object]], *,
    trading_date: date, spot_price: float, direction: Direction,
) -> OptionContract:
    expiry = next_week_expiry(trading_date)
    strike, option_type = option_strike(spot_price, direction)
    matches = []
    for row in records:
        if not isinstance(row, Mapping):
            raise OptionSelectionError("Instrument master contains an invalid row.")
        if (
            row.get("exchange") != "NFO" or row.get("segment") != "NFO-OPT"
            or row.get("name") != "NIFTY" or row.get("instrument_type") != option_type
        ):
            continue
        try:
            row_expiry = row.get("expiry")
            if isinstance(row_expiry, str):
                row_expiry = date.fromisoformat(row_expiry)
            row_strike = Decimal(str(row.get("strike")))
        except (ValueError, InvalidOperation) as exc:
            raise OptionSelectionError("NIFTY option metadata is malformed.") from exc
        if row_expiry == expiry and row_strike == strike:
            matches.append(row)
    if len(matches) != 1:
        raise OptionSelectionError("Selected NIFTY option is missing or ambiguous in the master.")
    row = matches[0]
    symbol, token, lot_size = row.get("tradingsymbol"), row.get("instrument_token"), row.get("lot_size")
    if (
        not isinstance(symbol, str) or not symbol.strip()
        or isinstance(token, bool) or not isinstance(token, int) or token <= 0
        or isinstance(lot_size, bool) or not isinstance(lot_size, int) or lot_size <= 0
    ):
        raise OptionSelectionError("Selected NIFTY option identity or lot size is invalid.")
    try:
        tick_size = Decimal(str(row.get("tick_size")))
    except InvalidOperation as exc:
        raise OptionSelectionError("Selected NIFTY option tick size is invalid.") from exc
    if not tick_size.is_finite() or tick_size <= 0:
        raise OptionSelectionError("Selected NIFTY option tick size is invalid.")
    return OptionContract(symbol, token, expiry, strike, option_type, lot_size, tick_size)
