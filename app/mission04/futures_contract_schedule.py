from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Mapping
from zoneinfo import ZoneInfo


_IST = ZoneInfo("Asia/Kolkata")

FUTURES_SYMBOLS_BY_MONTH: Mapping[tuple[int, int], str] = MappingProxyType(
    {
        (2026, 12): "NIFTY26DECFUT",
        (2027, 1): "NIFTY27JANFUT",
        (2027, 2): "NIFTY27FEBFUT",
        (2027, 3): "NIFTY27MARFUT",
        (2027, 4): "NIFTY27APRFUT",
        (2027, 5): "NIFTY27MAYFUT",
    }
)


class UnsupportedFuturesContractDate(ValueError):
    pass


@dataclass(frozen=True)
class FuturesContractSelection:
    trading_date: date
    contract_month: tuple[int, int]
    tradingsymbol: str
    selection_reason: str


def select_futures_contract_for_time(trading_at: datetime) -> FuturesContractSelection:
    if not isinstance(trading_at, datetime):
        raise TypeError("trading_at must be a datetime.")
    if trading_at.tzinfo is None or trading_at.utcoffset() is None:
        raise ValueError("trading_at must be timezone-aware.")

    local_date = trading_at.astimezone(_IST).date()
    year, month = local_date.year, local_date.month
    selection_reason = "CURRENT_MONTH"
    if local_date.day >= 21:
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        selection_reason = "NEXT_MONTH"

    symbol = FUTURES_SYMBOLS_BY_MONTH.get((year, month))
    if symbol is None:
        raise UnsupportedFuturesContractDate(
            "No approved NIFTY futures contract mapping exists for "
            f"{year:04d}-{month:02d}."
        )
    return FuturesContractSelection(
        trading_date=local_date,
        contract_month=(year, month),
        tradingsymbol=symbol,
        selection_reason=selection_reason,
    )
