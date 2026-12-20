from datetime import datetime, timedelta, timezone

import pytest

from app.mission04.instrument_registry import FuturesInstrument, SpotInstrument
from app.mission04.market_data import (
    HistoricalCandleBatch,
    MarketDataMalformedError,
    MarketDataStaleError,
    MarketDataUnavailableError,
    SpotMarketDataProvider,
    SpotQuote,
    require_fresh_quote,
)


UTC = timezone.utc
FETCHED_AT = datetime(2030, 1, 7, 10, 5, tzinfo=UTC)
REQUEST_START = datetime(2030, 1, 7, 3, 45, tzinfo=UTC)
REQUEST_END = datetime(2030, 1, 7, 4, 0, tzinfo=UTC)
SPOT = SpotInstrument(
    exchange="NSE",
    segment="INDICES",
    instrument_type="EQ",
    tradingsymbol="NIFTY 50",
    instrument_token=256265,
    underlying_identity="NIFTY 50",
)


def _record(timestamp="2030-01-07T09:15:00+05:30"):
    return {
        "timestamp": timestamp,
        "open": 100.0,
        "high": 102.0,
        "low": 99.0,
        "close": 101.0,
        "volume": 0,
    }


class FakeSpotProvider:
    def __init__(self, *, failure=None):
        self.failure = failure

    def fetch_historical_spot_candles(
        self, instrument, *, start_at, end_at, interval="15minute"
    ):
        if self.failure:
            raise self.failure
        return HistoricalCandleBatch(
            instrument=instrument,
            interval=interval,
            requested_start_at=start_at,
            requested_end_at=end_at,
            fetched_at=FETCHED_AT,
            source="synthetic-provider",
            candles=(_record(),),
        )

    def fetch_latest_spot_quote(self, instrument):
        return SpotQuote(
            instrument=instrument,
            last_price=101.0,
            source_timestamp=FETCHED_AT - timedelta(seconds=2),
            received_at=FETCHED_AT,
            source="synthetic-provider",
        )


def test_fake_provider_implements_spot_only_protocol_and_returns_identity_and_times():
    provider: SpotMarketDataProvider = FakeSpotProvider()
    batch = provider.fetch_historical_spot_candles(
        SPOT, start_at=REQUEST_START, end_at=REQUEST_END
    )
    quote = provider.fetch_latest_spot_quote(SPOT)

    assert batch.instrument == SPOT
    assert batch.interval == "15minute"
    assert batch.requested_start_at == REQUEST_START
    assert batch.requested_end_at == REQUEST_END
    assert batch.fetched_at == FETCHED_AT
    assert batch.candles == (_record(),)
    assert quote.source_timestamp is not None
    assert not hasattr(provider, "place_order")
    assert not hasattr(provider, "modify_order")
    assert not hasattr(provider, "cancel_order")


def test_provider_exposes_explicit_unavailable_stale_and_malformed_failures():
    for error in (
        MarketDataUnavailableError("synthetic unavailable"),
        MarketDataStaleError("synthetic stale"),
        MarketDataMalformedError("synthetic malformed"),
    ):
        with pytest.raises(type(error)):
            FakeSpotProvider(failure=error).fetch_historical_spot_candles(
                SPOT, start_at=REQUEST_START, end_at=REQUEST_END
            )


def test_historical_batch_rejects_non_spot_instrument():
    futures = FuturesInstrument(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="SYNTHETIC-FUT",
        instrument_token=98765,
        underlying_identity="NIFTY",
        expiry=datetime(2030, 1, 31).date(),
        lot_size=1,
        contract_cycle="MONTHLY",
    )

    with pytest.raises(MarketDataMalformedError, match="SpotInstrument"):
        HistoricalCandleBatch(
            instrument=futures,
            interval="15minute",
            requested_start_at=REQUEST_START,
            requested_end_at=REQUEST_END,
            fetched_at=FETCHED_AT,
            source="synthetic-provider",
            candles=(_record(),),
        )


def test_historical_batch_rejects_futures_interval_and_naive_request_times():
    with pytest.raises(MarketDataMalformedError, match="15minute"):
        HistoricalCandleBatch(
            instrument=SPOT,
            interval="day",
            requested_start_at=REQUEST_START,
            requested_end_at=REQUEST_END,
            fetched_at=FETCHED_AT,
            source="synthetic-provider",
            candles=(),
        )
    with pytest.raises(MarketDataMalformedError, match="timezone-aware"):
        HistoricalCandleBatch(
            instrument=SPOT,
            interval="15minute",
            requested_start_at=datetime(2030, 1, 7, 3, 45),
            requested_end_at=REQUEST_END,
            fetched_at=FETCHED_AT,
            source="synthetic-provider",
            candles=(),
        )


def test_historical_batch_rejects_unidentifiable_record_and_missing_source():
    with pytest.raises(MarketDataMalformedError, match="mappings"):
        HistoricalCandleBatch(
            instrument=SPOT,
            interval="15minute",
            requested_start_at=REQUEST_START,
            requested_end_at=REQUEST_END,
            fetched_at=FETCHED_AT,
            source="synthetic-provider",
            candles=(object(),),
        )
    with pytest.raises(MarketDataMalformedError, match="non-empty"):
        HistoricalCandleBatch(
            instrument=SPOT,
            interval="15minute",
            requested_start_at=REQUEST_START,
            requested_end_at=REQUEST_END,
            fetched_at=FETCHED_AT,
            source=" ",
            candles=(_record(),),
        )


def test_quote_freshness_requires_a_verified_recent_source_timestamp():
    fresh_quote = FakeSpotProvider().fetch_latest_spot_quote(SPOT)
    assert require_fresh_quote(
        fresh_quote, reference_at=FETCHED_AT, max_age=timedelta(seconds=5)
    ) == fresh_quote

    stale_quote = SpotQuote(
        instrument=SPOT,
        last_price=101,
        source_timestamp=FETCHED_AT - timedelta(minutes=2),
        received_at=FETCHED_AT,
        source="synthetic-provider",
    )
    with pytest.raises(MarketDataStaleError, match="stale"):
        require_fresh_quote(
            stale_quote, reference_at=FETCHED_AT, max_age=timedelta(seconds=5)
        )

    missing_timestamp = SpotQuote(
        instrument=SPOT,
        last_price=101,
        source_timestamp=None,
        received_at=FETCHED_AT,
        source="synthetic-provider",
    )
    with pytest.raises(MarketDataStaleError, match="no verified source"):
        require_fresh_quote(
            missing_timestamp, reference_at=FETCHED_AT, max_age=timedelta(seconds=5)
        )
