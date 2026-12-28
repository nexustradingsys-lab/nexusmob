from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.mission04.models import Direction
from app.mission05.option_market_data import KiteOptionMarketData, OptionMarketDataError
from app.mission05.option_selection import OptionSelectionError


IST = ZoneInfo("Asia/Kolkata")


class FakeKite:
    def __init__(self, now):
        self.now = now
        self.master_calls = 0
        self.token = 12345
        self.price = 123.5
        self.timestamp = now

    def instruments(self, exchange):
        assert exchange == "NFO"
        self.master_calls += 1
        return [{
            "exchange": "NFO", "segment": "NFO-OPT", "name": "NIFTY",
            "instrument_type": "PE", "expiry": date(2027, 1, 5), "strike": 24450,
            "tradingsymbol": "NIFTY-TEST-PE", "instrument_token": 12345,
            "lot_size": 65, "tick_size": 0.05,
        }]

    def quote(self, key):
        return {key: {
            "instrument_token": self.token, "last_price": self.price,
            "timestamp": self.timestamp,
        }}


class FakeAuth:
    def __init__(self, client):
        self.client = client

    def create_kite_client(self, *, verify_profile=False):
        assert verify_profile
        return self.client


def test_option_data_is_verified_exact_and_daily_cached():
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    client = FakeKite(now)
    adapter = KiteOptionMarketData(
        FakeAuth(client), clock=lambda: now, quote_max_age=timedelta(seconds=30),
        clock_skew=timedelta(seconds=1),
    )
    with pytest.raises(OptionMarketDataError):
        adapter.select(24525, Direction.SHORT)
    adapter.verify()
    contract = adapter.select(24525, Direction.SHORT)
    assert adapter.select(24525, Direction.SHORT) == contract
    assert client.master_calls == 1
    assert adapter.quote(contract).last_price == Decimal("123.5")
    client.token = 23456
    with pytest.raises(OptionMarketDataError, match="token"):
        adapter.quote(contract)


def test_option_quotes_fail_closed_for_stale_or_invalid_values():
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    client = FakeKite(now)
    adapter = KiteOptionMarketData(
        FakeAuth(client), clock=lambda: now, quote_max_age=timedelta(seconds=30),
        clock_skew=timedelta(seconds=1),
    )
    adapter.verify()
    with pytest.raises(OptionSelectionError):
        adapter.select(24525, Direction.LONG)
    contract = adapter.select(24525, Direction.SHORT)
    client.timestamp = now - timedelta(seconds=31)
    with pytest.raises(OptionMarketDataError, match="stale"):
        adapter.quote(contract)
    client.timestamp = now
    client.price = 123.53
    with pytest.raises(OptionMarketDataError, match="tick size"):
        adapter.quote(contract)


def test_missing_next_week_expiry_does_not_fetch_master():
    now = datetime(2027, 3, 29, 10, 0, tzinfo=IST)
    client = FakeKite(now)
    adapter = KiteOptionMarketData(
        FakeAuth(client), clock=lambda: now, quote_max_age=timedelta(seconds=30),
        clock_skew=timedelta(seconds=1),
    )
    adapter.verify()
    with pytest.raises(OptionSelectionError, match="expiry"):
        adapter.select(24525, Direction.SHORT)
    assert client.master_calls == 0


def test_current_master_must_still_match_selected_contract():
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    client = FakeKite(now)
    adapter = KiteOptionMarketData(
        FakeAuth(client), clock=lambda: now, quote_max_age=timedelta(seconds=30),
        clock_skew=timedelta(seconds=1),
    )
    adapter.verify()
    contract = adapter.select(24525, Direction.SHORT)
    adapter._records[0]["lot_size"] = 1
    with pytest.raises(OptionMarketDataError, match="identity"):
        adapter.quote(contract)
