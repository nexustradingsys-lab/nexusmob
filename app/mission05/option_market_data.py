"""Read-only NIFTY option market data for Mission 05."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from kiteconnect.exceptions import KiteException
from requests.exceptions import RequestException

from app.auth.zerodha import KiteAuthenticationError
from app.mission04.kite_market_data import (
    _positive_decimal,
    _quote_source_timestamp,
)
from app.mission04.models import Direction, require_aware
from app.mission04.request_limiter import SharedQuoteLimiter
from app.mission05.option_selection import (
    OptionContract, next_week_expiry, select_option_contract,
)


_IST = ZoneInfo("Asia/Kolkata")


class OptionMarketDataError(RuntimeError):
    pass


class OptionClient(Protocol):
    def instruments(self, exchange: str): ...
    def quote(self, key: str): ...


class AuthenticatedKiteSession(Protocol):
    def create_kite_client(self, *, verify_profile: bool = False) -> OptionClient: ...


@dataclass(frozen=True)
class OptionQuote:
    contract: OptionContract
    last_price: Decimal
    source_at: datetime
    received_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.contract, OptionContract):
            raise TypeError("An exact option contract is required.")
        if not isinstance(self.last_price, Decimal) or not self.last_price.is_finite() or self.last_price <= 0:
            raise ValueError("Option premium must be a positive finite Decimal.")
        if self.last_price % self.contract.tick_size:
            raise ValueError("Option premium must match the contract tick size.")
        require_aware(self.source_at, "source_at")
        require_aware(self.received_at, "received_at")


class _ReadOnlyOptionClient:
    def __init__(self, client: OptionClient) -> None:
        self.__client = client

    def instruments(self):
        return self.__client.instruments("NFO")

    def quote(self, key: str):
        return self.__client.quote(key)


class KiteOptionMarketData:
    """Fetch NIFTY option metadata and quotes without exposing an order interface."""

    def __init__(
        self, auth: AuthenticatedKiteSession, *, clock: Callable[[], datetime],
        quote_max_age: timedelta, clock_skew: timedelta,
        quote_limiter: SharedQuoteLimiter | None = None,
    ) -> None:
        if quote_max_age <= timedelta(0) or clock_skew < timedelta(0):
            raise ValueError("Invalid option quote freshness policy.")
        self._auth = auth
        self._clock = clock
        self._quote_max_age = quote_max_age
        self._clock_skew = clock_skew
        self._quote_limiter = quote_limiter
        self._client: _ReadOnlyOptionClient | None = None
        self._records = None
        self._master_date = None

    def verify(self) -> None:
        self._client = None
        self._records = None
        self._master_date = None
        self._client = _ReadOnlyOptionClient(
            self._auth.create_kite_client(verify_profile=True)
        )

    def select(self, spot_price: float, direction: Direction) -> OptionContract:
        now = self._now()
        client = self._require_client()
        trading_date = now.astimezone(_IST).date()
        next_week_expiry(trading_date)
        if self._records is None or self._master_date != trading_date:
            try:
                records = client.instruments()
            except (KiteException, KiteAuthenticationError, RequestException, OSError) as exc:
                raise OptionMarketDataError("Kite option instrument master is unavailable.") from exc
            if not isinstance(records, list):
                raise OptionMarketDataError("Kite option instrument master is invalid.")
            if any(not isinstance(row, dict) for row in records):
                raise OptionMarketDataError("Kite option instrument master contains an invalid row.")
            self._records = tuple(
                row.copy() for row in records
                if row.get("exchange") == "NFO"
                and row.get("segment") == "NFO-OPT"
                and row.get("name") == "NIFTY"
            )
            self._master_date = trading_date
        return select_option_contract(
            self._records, trading_date=trading_date,
            spot_price=spot_price, direction=direction,
        )

    def quote(self, contract: OptionContract) -> OptionQuote:
        if not isinstance(contract, OptionContract):
            raise TypeError("An exact selected option contract is required.")
        client = self._require_client()
        now = self._now()
        if self._records is None or self._master_date != now.astimezone(_IST).date():
            raise OptionMarketDataError("A current verified option master is required.")
        matches = [
            row for row in self._records
            if row.get("instrument_token") == contract.instrument_token
        ]
        if len(matches) != 1:
            raise OptionMarketDataError("Selected option token is unavailable or ambiguous.")
        row = matches[0]
        if (
            row.get("tradingsymbol") != contract.symbol
            or row.get("instrument_type") != contract.option_type
            or row.get("expiry") not in (contract.expiry, contract.expiry.isoformat())
            or Decimal(str(row.get("strike"))) != contract.strike
            or row.get("lot_size") != contract.lot_size
            or Decimal(str(row.get("tick_size"))) != contract.tick_size
            or contract.expiry < now.astimezone(_IST).date()
        ):
            raise OptionMarketDataError("Selected option identity has changed or expired.")
        key = f"NFO:{contract.symbol}"
        operation = lambda: client.quote(key)
        try:
            response = (
                self._quote_limiter.call(operation)
                if self._quote_limiter is not None else operation()
            )
        except (KiteException, KiteAuthenticationError, RequestException, OSError) as exc:
            raise OptionMarketDataError("Kite option quote is unavailable.") from exc
        if not isinstance(response, dict) or set(response) != {key}:
            raise OptionMarketDataError("Option quote response is missing or ambiguous.")
        payload = response[key]
        if (
            not isinstance(payload, dict)
            or isinstance(payload.get("instrument_token"), bool)
            or payload.get("instrument_token") != contract.instrument_token
        ):
            raise OptionMarketDataError("Option quote token does not match the contract.")
        price = _positive_decimal(payload.get("last_price"), "option last_price")
        source = _quote_source_timestamp(payload)
        received = self._now()
        if source is None:
            raise OptionMarketDataError("Option quote has no source timestamp.")
        age = received.astimezone(timezone.utc) - source.astimezone(timezone.utc)
        if age > self._quote_max_age or age < -self._clock_skew:
            raise OptionMarketDataError("Option quote is stale or future-dated.")
        if price % contract.tick_size:
            raise OptionMarketDataError("Option price does not match its master tick size.")
        return OptionQuote(contract, price, source, received)

    def _require_client(self) -> _ReadOnlyOptionClient:
        if self._client is None:
            raise OptionMarketDataError("Verified Kite option access is required.")
        return self._client

    def _now(self) -> datetime:
        now = self._clock()
        require_aware(now, "clock")
        return now
