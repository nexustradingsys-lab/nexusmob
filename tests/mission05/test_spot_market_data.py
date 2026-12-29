from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.kite_market_data import KiteMarketDataPolicy
from app.mission05.spot_market_data import KiteSpotOnlyMarketData
from tests.mission04.test_phase8_orchestration import _policy
from tests.mission05.test_option_market_data import FakeAuth, FakeKite


def test_spot_adapter_never_requires_futures_metadata(tmp_path):
    now = datetime(2026, 12, 28, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    client = FakeKite(now)
    client.token = 256265
    adapter = KiteSpotOnlyMarketData(
        FakeAuth(client), clock=lambda: now,
        policy=KiteMarketDataPolicy(
            expected_spot_instrument_type="EQ",
            master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
            execution=_policy(),
        ),
        contract_metadata_path=Path(tmp_path / "does-not-exist"),
    )
    assert adapter.verify(now).authenticated
    spot = adapter.spot_instrument(now)
    assert spot.instrument_token == 256265
    assert adapter.fetch_latest_spot_quote(spot).last_price == 123.5
    assert client.master_calls == 0
    with pytest.raises(RuntimeError, match="does not"):
        adapter.fetch_futures_quote(None)


def test_verify_reference_is_not_future_dated_when_quote_call_advances_clock(tmp_path):
    reference = datetime(2026, 12, 28, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    clock = [reference]
    client = FakeKite(reference)
    client.token = 256265

    def quote(key):
        clock[0] += timedelta(milliseconds=250)
        return {key: {
            "instrument_token": 256265,
            "last_price": 123.5,
            "timestamp": reference,
        }}

    client.quote = quote
    adapter = KiteSpotOnlyMarketData(
        FakeAuth(client), clock=lambda: clock[0],
        policy=KiteMarketDataPolicy(
            expected_spot_instrument_type="EQ",
            master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
            execution=_policy(),
        ),
        contract_metadata_path=Path(tmp_path / "does-not-exist"),
    )
    assert adapter.verify(reference).authenticated
    assert adapter.spot_instrument(reference).instrument_token == 256265
