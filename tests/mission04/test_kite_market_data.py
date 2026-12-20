from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import threading
import time
from zoneinfo import ZoneInfo

import pytest

from kiteconnect.exceptions import KiteException

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.auth.zerodha import KiteAuthenticationError
from app.mission04.calendar import TradingCalendar
from app.mission04.candle_engine import (
    CandleRejectionCode,
    TradingSessionWindow,
    normalize_batch,
    select_completed_candles,
)
from app.mission04.instrument_registry import (
    MasterFreshnessPolicy,
    RegistryResolutionError,
    SelectedContract,
    resolve_instrument_registry,
    resolve_prepared_registry,
)
from app.mission04.kite_market_data import (
    CandleTimestampSemantics,
    KiteMarketDataPolicy,
    KiteReadOnlyMarketDataAdapter,
    prepare_application_master,
)
from app.mission04.market_data import (
    MarketDataMalformedError,
    MarketDataStaleError,
    MarketDataUnavailableError,
)
from app.mission04.models import SelectedFuturesContract
from app.mission04.paper_execution import (
    FuturesQuoteMalformedError,
    FuturesQuoteStaleError,
    FuturesQuoteUnavailableError,
    PaperExecutionPolicy,
)


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
SPOT_TOKEN = 256265
FUTURES_TOKEN = 900001
FUTURES_SYMBOL = "NIFTY27JANFUT"


def _spot_record(**overrides):
    return {
        "exchange": "NSE",
        "segment": "INDICES",
        "instrument_type": "EQ",
        "tradingsymbol": "NIFTY 50",
        "instrument_token": SPOT_TOKEN,
        "name": "NIFTY 50",
        "tick_size": 0.05,
        **overrides,
    }


def _future_record(
    *,
    token=FUTURES_TOKEN,
    symbol=FUTURES_SYMBOL,
    expiry=date(2027, 1, 28),
    cycle="MONTHLY",
    underlying="NIFTY",
    **overrides,
):
    return {
        "exchange": "NFO",
        "segment": "NFO-FUT",
        "instrument_type": "FUT",
        "tradingsymbol": symbol,
        "instrument_token": token,
        "underlying": underlying,
        "contract_cycle": cycle,
        "expiry": expiry,
        "lot_size": 25,
        "tick_size": 0.05,
        "name": "NIFTY",
        **overrides,
    }


class _Clock:
    def __init__(self, value=NOW):
        self.value = value

    def __call__(self):
        return self.value


class _FakeKite:
    def __init__(self, *, instruments=None, quotes=None, candles=None):
        self.master = list(instruments or [_spot_record(), _future_record()])
        self.quotes = quotes
        self.candles = list(candles or [])
        self.calls = []
        self.access_token = "synthetic-credential-must-not-leak"

    def instruments(self):
        self.calls.append(("instruments",))
        return list(self.master)

    def historical_data(self, token, start, end, interval):
        self.calls.append(("historical_data", token, start, end, interval))
        return list(self.candles)

    def ltp(self, key):
        self.calls.append(("ltp", key))
        if self.quotes is None:
            row = {
                "last_price": 25000.0,
                "instrument_token": FUTURES_TOKEN,
                "exchange_timestamp": NOW - timedelta(seconds=2),
            }
            return {key: row}
        return self.quotes

    def place_order(self, *args, **kwargs):
        _ = args, kwargs
        raise AssertionError("Order capability must not be exposed or invoked.")


class _FakeAuthSession:
    def __init__(self, client, *, failure=None):
        self.client = client
        self.failure = failure
        self.verify_calls = []

    def create_kite_client(self, *, verify_profile=False):
        self.verify_calls.append(verify_profile)
        if self.failure:
            raise self.failure
        return self.client


def _policy():
    return KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        execution=PaperExecutionPolicy(
            quote_max_age=timedelta(seconds=30),
            instrument_master_max_age=timedelta(hours=1),
            quote_clock_skew=timedelta(seconds=1),
        ),
    )


def _adapter(
    *,
    records=None,
    candles=None,
    quotes=None,
    clock=None,
    policy=None,
    auth_failure=None,
    deadline_at=None,
):
    current_clock = clock or _Clock()
    client = _FakeKite(
        instruments=records,
        candles=candles,
        quotes=quotes,
    )
    auth = _FakeAuthSession(client, failure=auth_failure)
    adapter = KiteReadOnlyMarketDataAdapter(
        auth,
        clock=current_clock,
        policy=policy or _policy(),
        deadline_at=deadline_at,
    )
    return adapter, client, auth, current_clock


def _resolved(adapter, reference_at=NOW):
    snapshot = adapter.fetch_master(reference_at)
    return resolve_instrument_registry(
        snapshot.records,
        trading_at=reference_at,
        master_fetched_at=snapshot.fetched_at,
        reference_at=reference_at,
        freshness_policy=adapter.policy.master_freshness,
    )


def _stored_contract(selected: SelectedContract) -> SelectedFuturesContract:
    return SelectedFuturesContract(
        exchange=selected.exchange,
        segment=selected.segment,
        instrument_type=selected.instrument_type,
        underlying=selected.underlying_identity,
        tradingsymbol=selected.tradingsymbol,
        instrument_token=selected.instrument_token,
        expiry=selected.expiry,
        lot_size=selected.lot_size,
        master_fetched_at=selected.master_fetched_at,
        master_fingerprint=selected.master_fingerprint,
    )


def test_authentication_verifies_profile_and_exposes_only_read_methods():
    adapter, client, auth, _ = _adapter()
    result = adapter.verify(NOW)

    assert result.authenticated is True
    assert result.verified_at == NOW
    assert auth.verify_calls == [True]
    assert not hasattr(adapter, "place_order")
    assert not hasattr(adapter, "modify_order")
    assert not hasattr(adapter, "cancel_order")
    assert not hasattr(adapter._client, "place_order")
    assert not hasattr(adapter._client, "modify_order")
    assert not hasattr(adapter._client, "cancel_order")
    assert "synthetic-credential-must-not-leak" not in repr(adapter)
    assert "synthetic-credential-must-not-leak" not in repr(result)
    assert not any(call[0] == "place_order" for call in client.calls)


def test_missing_or_expired_authentication_fails_closed_without_market_calls():
    for failure in (
        KiteAuthenticationError("missing synthetic session"),
        KiteAuthenticationError("expired synthetic session"),
    ):
        adapter, client, _, _ = _adapter(auth_failure=failure)
        status = adapter.verify(NOW)
        assert status.authenticated is False
        assert status.verified_at is None
        with pytest.raises(KiteAuthenticationError, match="profile-verified"):
            adapter.fetch_master(NOW)
        assert client.calls == []


def test_market_data_calls_never_reuse_client_after_token_expiration():
    from kiteconnect.exceptions import TokenException

    client = _FakeKite()
    adapter, _, _, _ = _adapter()
    adapter.verify(NOW)

    def expired():
        raise TokenException("synthetic expired token")

    adapter._client.instruments = expired
    with pytest.raises(KiteAuthenticationError, match="expired"):
        adapter.fetch_master(NOW)
    with pytest.raises(KiteAuthenticationError, match="profile-verified"):
        adapter.fetch_master(NOW)
    assert client.calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"exchange": "BSE"},
        {"segment": "NSE"},
        {"tradingsymbol": "NIFTY ETF"},
        {"name": "NIFTY BANK"},
        {"instrument_token": 0},
    ],
)
def test_spot_identity_mismatches_are_rejected(overrides):
    adapter, _, _, _ = _adapter(records=[_spot_record(**overrides), _future_record()])
    adapter.verify(NOW)
    with pytest.raises(MarketDataMalformedError):
        adapter.fetch_master(NOW)


def test_spot_resolution_does_not_require_descriptive_name_field():
    raw = _spot_record()
    raw.pop("name")
    adapter, _, _, _ = _adapter(records=[raw, _future_record()])

    adapter.verify(NOW)

    assert _resolved(adapter).spot.instrument_token == SPOT_TOKEN


def test_ambiguous_spot_candidates_are_rejected():
    adapter, _, _, _ = _adapter(
        records=[
            _spot_record(),
            _spot_record(),
            _future_record(),
        ]
    )
    adapter.verify(NOW)
    with pytest.raises(MarketDataMalformedError, match="duplicate token"):
        adapter.fetch_master(NOW)


def test_conflicting_local_spot_type_assumptions_are_not_silently_accepted():
    with pytest.raises(ValueError, match="instrument_type EQ only"):
        _policy_for_spot_type("INDEX")


def _policy_for_spot_type(spot_type):
    return KiteMarketDataPolicy(
        expected_spot_instrument_type=spot_type,
        master_freshness=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        execution=PaperExecutionPolicy(
            quote_max_age=timedelta(seconds=30),
            instrument_master_max_age=timedelta(hours=1),
            quote_clock_skew=timedelta(seconds=1),
        ),
    )


def test_futures_identity_does_not_depend_on_master_underlying_or_cycle_fields():
    raw = _future_record()
    raw.pop("contract_cycle")
    raw.pop("underlying")
    adapter, _, _, _ = _adapter(records=[_spot_record(), raw])
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    assert selected.tradingsymbol == FUTURES_SYMBOL


def test_exact_symbol_is_authoritative_even_without_classification_fields():
    raw = _future_record()
    raw.pop("contract_cycle")
    raw.pop("underlying")
    adapter, _, _, _ = _adapter(records=[_spot_record(), raw])
    adapter.verify(NOW)
    assert _resolved(adapter).futures.tradingsymbol == FUTURES_SYMBOL


def test_futures_contract_cycle_metadata_does_not_override_allowlist_identity():
    adapter, _, _, _ = _adapter(
        records=[_spot_record(), _future_record(cycle="WEEKLY")],
    )
    adapter.verify(NOW)
    assert _resolved(adapter).futures.tradingsymbol == FUTURES_SYMBOL


def test_master_contains_fingerprints_and_registry_selects_only_monthly_nifty():
    adapter, _, _, _ = _adapter(
        records=[
            _spot_record(),
            _future_record(cycle="WEEKLY", token=900002, symbol="SYNTH-WEEKLY"),
            _future_record(),
        ]
    )
    adapter.verify(NOW)
    registry = _resolved(adapter)

    assert registry.spot.instrument_token == SPOT_TOKEN
    assert registry.futures.instrument_token == FUTURES_TOKEN
    assert registry.futures.contract_cycle == "MONTHLY"
    assert adapter._master.master_fingerprint
    assert adapter._master.source_fingerprint
    assert adapter._master.source == "kite-instruments"


def test_fetch_master_reuses_fresh_application_snapshot_without_api_download():
    _, client, auth, clock = _adapter()
    adapter = KiteReadOnlyMarketDataAdapter(
        auth,
        clock=clock,
        policy=_policy(),
        cached_master_records=tuple(client.master),
        cached_master_fetched_at=NOW,
    )
    adapter.verify(NOW)

    snapshot = adapter.fetch_master(NOW)

    assert snapshot.records == tuple(client.master)
    assert adapter.master_source == "application_cache"
    assert client.calls == []


def test_stale_application_snapshot_fails_closed_without_api_fallback():
    _, client, auth, clock = _adapter()
    adapter = KiteReadOnlyMarketDataAdapter(
        auth,
        clock=clock,
        policy=_policy(),
        cached_master_records=tuple(client.master),
        cached_master_fetched_at=NOW - timedelta(hours=2),
    )
    adapter.verify(NOW)

    with pytest.raises(MarketDataStaleError, match="stale"):
        adapter.fetch_master(NOW)

    assert client.calls == []


def test_provider_prepares_immutable_snapshot_once_and_replaces_it_on_refresh():
    client = _FakeKite()
    client.master[1]["metadata"] = {"sources": ["original"]}
    provider = ZerodhaMarketDataProvider(client)
    provider.refresh_instruments()
    first = provider.snapshot_prepared_mission04_master()
    assert first is not None
    assert first.master_fingerprint and first.source_fingerprint
    assert provider.snapshot_prepared_mission04_master() is first
    assert first.prepared_registry is not None
    assert first.prepared_registry.by_token[FUTURES_TOKEN]["lot_size"] == 25
    with pytest.raises(TypeError):
        first.records[1]["lot_size"] = 99
    client.master[1]["metadata"]["sources"].append("changed")
    assert first.records[1]["metadata"]["sources"] == ("original",)
    client.master[1]["lot_size"] = 50
    assert first.records[1]["lot_size"] == 25
    provider.refresh_instruments()
    second = provider.snapshot_prepared_mission04_master()
    assert second is not None and second is not first
    assert second.records[1]["lot_size"] == 50
    assert second.master_fingerprint != first.master_fingerprint


def test_provider_invalid_refresh_clears_prepared_snapshot(caplog):
    client = _FakeKite()
    provider = ZerodhaMarketDataProvider(client)
    provider.refresh_instruments()
    assert provider.snapshot_prepared_mission04_master() is not None
    client.master.append(_spot_record())
    provider.refresh_instruments()
    assert provider.snapshot_prepared_mission04_master() is None
    assert "instrument master preparation failed" in caplog.text


def test_provider_refresh_failure_clears_prepared_snapshot_and_propagates():
    client = _FakeKite()
    provider = ZerodhaMarketDataProvider(client)
    provider.refresh_instruments()

    def failed():
        raise RuntimeError("synthetic refresh failure")

    client.instruments = failed
    with pytest.raises(RuntimeError, match="synthetic refresh failure"):
        provider.refresh_instruments()
    assert provider.snapshot_prepared_mission04_master() is None


def test_concurrent_refresh_exposes_only_complete_old_or_new_snapshots(monkeypatch):
    import app.acquisition.kite as acquisition_kite

    client = _FakeKite()
    provider = ZerodhaMarketDataProvider(client)
    provider.refresh_instruments()
    first = provider.snapshot_prepared_mission04_master()
    assert first is not None
    clock = _Clock(first.fetched_at)
    auth = _FakeAuthSession(client)
    client.master[1]["lot_size"] = 50
    entered, release = threading.Event(), threading.Event()
    prepare = acquisition_kite.prepare_application_master

    def delayed_prepare(records, fetched_at):
        entered.set()
        assert release.wait(5)
        return prepare(records, fetched_at)

    monkeypatch.setattr(acquisition_kite, "prepare_application_master", delayed_prepare)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(provider.refresh_instruments)
        try:
            assert entered.wait(5)
            assert provider.snapshot_prepared_mission04_master() is first
            assert first.records[1]["lot_size"] == 25
            adapter = KiteReadOnlyMarketDataAdapter(
                auth, clock=clock, policy=_policy(), prepared_master=first
            )
            assert adapter.verify(first.fetched_at).authenticated
            assert adapter.fetch_master(first.fetched_at) is first
            assert adapter._resolve_spot(reference_at=first.fetched_at).instrument_token == SPOT_TOKEN
        finally:
            release.set()
        future.result(timeout=5)
    second = provider.snapshot_prepared_mission04_master()
    assert second is not None and second is not first
    assert second.records[1]["lot_size"] == 50


def test_prepared_master_rejects_stale_or_future_timestamps_without_fallback():
    _, client, auth, clock = _adapter()
    for fetched_at in (NOW - timedelta(hours=2), NOW + timedelta(seconds=1)):
        prepared = prepare_application_master(client.master, fetched_at)
        adapter = KiteReadOnlyMarketDataAdapter(
            auth, clock=clock, policy=_policy(), prepared_master=prepared
        )
        adapter.verify(NOW)
        with pytest.raises(MarketDataStaleError, match="stale"):
            adapter.fetch_master(NOW)
    assert client.calls == []


@pytest.mark.parametrize(
    "futures",
    [
        [],
        [_future_record(), _future_record(token=900002)],
        [_future_record(exchange="BSE")],
        [_future_record(lot_size=0)],
        [_future_record(tick_size=0)],
        [_future_record(expiry=date(2027, 2, 1))],
    ],
)
def test_prepared_registry_preserves_contract_validation_errors(futures):
    rows = [_spot_record(), *futures]
    prepared = prepare_application_master(rows, NOW).prepared_registry
    with pytest.raises(RegistryResolutionError) as original:
        resolve_instrument_registry(
            rows, trading_at=NOW, master_fetched_at=NOW,
            reference_at=NOW, freshness_policy=_policy().master_freshness,
        )
    with pytest.raises(RegistryResolutionError) as cached:
        resolve_prepared_registry(
            prepared, trading_at=NOW, reference_at=NOW,
            freshness_policy=_policy().master_freshness,
        )
    assert str(cached.value) == str(original.value)


def test_monthly_preference_and_day_24_rollover_use_existing_registry():
    now_day_23 = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    records = [
        _spot_record(),
        _future_record(token=900001, symbol="NIFTY26DECFUT", expiry=date(2026, 12, 31)),
        _future_record(token=900002, symbol="NIFTY27JANFUT", expiry=date(2027, 1, 28)),
    ]
    adapter, _, _, clock = _adapter(records=records, clock=_Clock(now_day_23))
    adapter.verify(now_day_23)
    selected = _resolved(adapter, now_day_23).futures
    assert selected.tradingsymbol == "NIFTY26DECFUT"

    now_day_24 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    clock.value = now_day_24
    adapter.verify(now_day_24)
    selected = _resolved(adapter, now_day_24).futures
    assert selected.tradingsymbol == "NIFTY27JANFUT"


def test_historical_request_uses_bounded_15_minute_range_and_preserves_open_time():
    candle_open = datetime(2026, 12, 20, 9, 15, tzinfo=IST)
    adapter, client, _, _ = _adapter(
        candles=[
            {
                "date": candle_open,
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 0,
            }
        ]
    )
    adapter.verify(NOW)
    resolved = _resolved(adapter)
    start = datetime(2026, 12, 20, 9, 15, tzinfo=IST)
    end = datetime(2026, 12, 20, 9, 30, tzinfo=IST)
    batch = adapter.fetch_historical_spot_candles(
        resolved.spot, start_at=start, end_at=end
    )

    request = next(call for call in client.calls if call[0] == "historical_data")
    assert request[1] == SPOT_TOKEN
    assert request[2] == datetime(2026, 12, 20, 9, 15)
    assert request[3] == datetime(2026, 12, 20, 9, 30)
    assert request[4] == "15minute"
    assert batch.candles[0]["timestamp"] == candle_open.astimezone(UTC)
    assert batch.candles[0]["timestamp"] != (
        candle_open + timedelta(minutes=15)
    ).astimezone(UTC)


def test_observed_kite_offset_timestamp_is_open_label_and_completes_at_boundary():
    candle_open = datetime(
        2026, 12, 16, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    observed_at = datetime(2026, 12, 16, 9, 29, 59, tzinfo=IST)
    adapter, _, _, _ = _adapter(
        records=[
            _spot_record(),
            _future_record(
                token=900002,
                symbol="NIFTY26DECFUT",
                expiry=date(2026, 12, 31),
            ),
            _future_record(),
        ],
        candles=[
            {
                "date": candle_open,
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 0,
            }
        ],
        clock=_Clock(observed_at),
    )
    adapter.verify(observed_at)
    spot = _resolved(adapter, observed_at).spot
    batch = adapter.fetch_historical_spot_candles(
        spot,
        start_at=candle_open,
        end_at=candle_open + timedelta(minutes=15),
    )
    normalized = normalize_batch(batch)
    session = TradingSessionWindow(
        trading_date=date(2026, 12, 16),
        open_at=datetime.combine(
            date(2026, 12, 16), datetime_time(9, 15), tzinfo=IST
        ),
        close_at=datetime.combine(
            date(2026, 12, 16), datetime_time(15, 30), tzinfo=IST
        ),
        calendar_version="verified-timestamp-test",
        source_reference="test-only",
    )

    before_close = select_completed_candles(
        normalized,
        reference_at=observed_at,
        session_windows=session,
    )
    at_close = select_completed_candles(
        normalized,
        reference_at=candle_open + timedelta(minutes=15),
        session_windows=session,
    )

    assert batch.candles[0]["timestamp"] == datetime(
        2026, 12, 16, 3, 45, tzinfo=UTC
    )
    assert normalized.accepted[0].candle_open_at == datetime(
        2026, 12, 16, 3, 45, tzinfo=UTC
    )
    assert normalized.accepted[0].candle_close_at == datetime(
        2026, 12, 16, 4, 0, tzinfo=UTC
    )
    assert before_close.accepted == ()
    assert before_close.rejected[-1].code is CandleRejectionCode.INCOMPLETE_CANDLE
    assert len(at_close.accepted) == 1


def test_naive_candle_timestamp_is_rejected_without_timezone_guessing():
    candle = {
        "date": datetime(2026, 12, 20, 9, 15),
        "open": 100,
        "high": 102,
        "low": 99,
        "close": 101,
        "volume": 0,
    }
    adapter, _, _, _ = _adapter(candles=[candle])
    adapter.verify(NOW)
    spot = _resolved(adapter).spot
    with pytest.raises(MarketDataMalformedError, match="naive"):
        adapter.fetch_historical_spot_candles(
            spot,
            start_at=datetime(2026, 12, 20, 9, 15, tzinfo=IST),
            end_at=datetime(2026, 12, 20, 9, 30, tzinfo=IST),
        )

    with pytest.raises(TypeError):
        _policy(naive_timezone=IST)


def test_unverified_candle_timestamp_semantics_cannot_be_configured():
    with pytest.raises(TypeError):
        _policy(timestamp_semantics=CandleTimestampSemantics.UNVERIFIED)


def test_malformed_candle_shape_and_history_bounds_fail_explicitly():
    adapter, _, _, _ = _adapter(candles=[{"date": NOW, "open": 1}])
    adapter.verify(NOW)
    spot = _resolved(adapter).spot
    with pytest.raises(MarketDataMalformedError, match="missing OHLC"):
        adapter.fetch_historical_spot_candles(
            spot, start_at=NOW, end_at=NOW + timedelta(minutes=15)
        )
    with pytest.raises(MarketDataMalformedError, match="one-session safety bound"):
        adapter.fetch_historical_spot_candles(
            spot, start_at=NOW, end_at=NOW + timedelta(days=6)
        )


def test_candle_engine_still_rejects_malformed_ohlc_from_adapter_batch():
    adapter, _, _, _ = _adapter(
        candles=[
            {
                "date": datetime(2026, 12, 20, 9, 15, tzinfo=IST),
                "open": 100,
                "high": 98,
                "low": 99,
                "close": 101,
                "volume": 1,
            }
        ]
    )
    adapter.verify(NOW)
    spot = _resolved(adapter).spot
    batch = adapter.fetch_historical_spot_candles(
        spot,
        start_at=datetime(2026, 12, 20, 9, 15, tzinfo=IST),
        end_at=datetime(2026, 12, 20, 9, 30, tzinfo=IST),
    )
    normalized = normalize_batch(batch)
    assert not normalized.accepted
    assert normalized.rejected


def test_fresh_futures_quote_uses_token_symbol_source_time_and_central_tick_policy():
    adapter, client, _, _ = _adapter()
    adapter.verify(NOW)
    selected = _resolved(adapter).futures

    quote = adapter.fetch_futures_quote(_stored_contract(selected))

    assert quote.instrument.instrument_token == FUTURES_TOKEN
    assert quote.instrument.tradingsymbol == FUTURES_SYMBOL
    assert quote.last_price == Decimal("25000.0")
    assert quote.source_timestamp == NOW - timedelta(seconds=2)
    assert quote.received_at == NOW
    assert client.calls[-1] == ("ltp", f"NFO:{FUTURES_SYMBOL}")


def test_futures_quote_market_data_outage_uses_provider_unavailable_error():
    adapter, _, _, _ = _adapter()
    adapter.verify(NOW)
    selected = _resolved(adapter).futures

    def unavailable(_key):
        assert _key == f"NFO:{FUTURES_SYMBOL}"
        raise KiteException("synthetic transport failure")

    adapter._client.ltp = unavailable
    with pytest.raises(FuturesQuoteUnavailableError, match="unavailable"):
        adapter.fetch_futures_quote(_stored_contract(selected))


@pytest.mark.parametrize(
    "quotes,error",
    [
        ({}, FuturesQuoteMalformedError),
        (
            {"NFO:NIFTY26DECFUT": {"last_price": 0}},
            FuturesQuoteMalformedError,
        ),
        (
            {
                "NFO:NIFTY26DECFUT": {
                    "last_price": 25000,
                    "instrument_token": FUTURES_TOKEN + 1,
                    "exchange_timestamp": NOW,
                }
            },
            FuturesQuoteMalformedError,
        ),
    ],
)
def test_missing_ambiguous_or_mismatched_futures_quotes_reject(quotes, error):
    adapter, _, _, _ = _adapter(quotes=quotes)
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    with pytest.raises(error):
        adapter.fetch_futures_quote(_stored_contract(selected))


def test_stale_and_missing_quote_timestamps_are_rejected_without_fallback():
    key = f"NFO:{FUTURES_SYMBOL}"
    stale = {
        key: {
            "last_price": 25000,
            "instrument_token": FUTURES_TOKEN,
            "exchange_timestamp": NOW - timedelta(minutes=2),
        }
    }
    adapter, client, _, _ = _adapter(quotes=stale)
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    with pytest.raises(FuturesQuoteStaleError):
        adapter.fetch_futures_quote(_stored_contract(selected))

    missing = {key: {"last_price": 25000, "instrument_token": FUTURES_TOKEN}}
    adapter, _, _, _ = _adapter(quotes=missing)
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    with pytest.raises(FuturesQuoteStaleError, match="no source timestamp"):
        adapter.fetch_futures_quote(_stored_contract(selected))
    assert sum(call[0] == "ltp" for call in client.calls) == 1


def test_spot_quote_source_timestamp_and_freshness_use_existing_contract():
    key = "NSE:NIFTY 50"
    payload = {
        key: {
            "last_price": 22000,
            "instrument_token": SPOT_TOKEN,
            "exchange_timestamp": NOW - timedelta(seconds=1),
        }
    }
    adapter, _, _, _ = _adapter(quotes=payload)
    adapter.verify(NOW)
    spot = _resolved(adapter).spot
    quote = adapter.fetch_latest_spot_quote(spot)
    assert quote.last_price == 22000
    assert quote.source_timestamp == NOW - timedelta(seconds=1)
    assert quote.received_at == NOW


def test_stale_master_and_changed_original_contract_fail_closed():
    clock = _Clock()
    adapter, _, _, _ = _adapter(clock=clock)
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    clock.value = NOW + timedelta(hours=2)
    with pytest.raises(FuturesQuoteStaleError):
        adapter.fetch_futures_quote(_stored_contract(selected))

    clock = _Clock()
    changed = _future_record(expiry=date(2027, 2, 25))
    adapter, _, _, _ = _adapter(records=[_spot_record(), changed], clock=clock)
    adapter.verify(NOW)
    with pytest.raises(ValueError, match="expiry outside"):
        _resolved(adapter)


def test_future_dated_quote_source_is_rejected():
    key = f"NFO:{FUTURES_SYMBOL}"
    adapter, _, _, _ = _adapter(
        quotes={
            key: {
                "last_price": 25000,
                "instrument_token": FUTURES_TOKEN,
                "exchange_timestamp": NOW + timedelta(seconds=5),
            }
        }
    )
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    with pytest.raises(FuturesQuoteStaleError, match="future-dated"):
        adapter.fetch_futures_quote(_stored_contract(selected))


def test_provider_does_not_substitute_cached_quote_when_response_is_missing():
    key = f"NFO:{FUTURES_SYMBOL}"
    adapter, client, _, _ = _adapter(quotes={})
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    with pytest.raises(FuturesQuoteMalformedError):
        adapter.fetch_futures_quote(_stored_contract(selected))
    assert [call for call in client.calls if call[0] == "ltp"] == [("ltp", key)]


def test_monthly_selection_rejects_missing_lot_size_and_invalid_expiry():
    for overrides in (
        {"lot_size": None},
        {"expiry": "not-a-date"},
    ):
        adapter, _, _, _ = _adapter(records=[_spot_record(), _future_record(**overrides)])
        adapter.verify(NOW)
        with pytest.raises(ValueError):
            _resolved(adapter)


def test_market_data_adapter_and_worker_have_no_broker_mutation_capabilities():
    from app.mission04.worker import Mission04Worker

    forbidden = {"place_order", "modify_order", "cancel_order", "place_gtt", "modify_gtt"}
    adapter_tree = ast.parse(
        Path("app/mission04/kite_market_data.py").read_text(encoding="utf-8")
    )
    worker_tree = ast.parse(Path("app/mission04/worker.py").read_text(encoding="utf-8"))
    for tree in (adapter_tree, worker_tree):
        assert not any(
            isinstance(node, ast.Attribute) and node.attr in forbidden
            for node in ast.walk(tree)
        )
    assert not any(name in forbidden for name in dir(KiteReadOnlyMarketDataAdapter))
    assert not any(name in forbidden for name in dir(Mission04Worker))


def test_cli_market_data_check_reports_no_live_validation_without_client(monkeypatch, capsys):
    from app.mission04 import __main__ as mission_main

    monkeypatch.setattr(sys, "argv", ["mission04", "market-data-check"])
    assert mission_main.main() == 0
    output = capsys.readouterr().out
    assert "LIVE_VALIDATION_NOT_REQUESTED" in output
    assert "network call was made" in output
    assert "synthetic-credential-must-not-leak" not in output


def test_cli_explicit_live_flag_is_disabled_without_network(monkeypatch, capsys):
    from app.mission04 import __main__ as mission_main

    monkeypatch.setattr(sys, "argv", ["mission04", "market-data-check", "--live"])
    assert mission_main.main() == 2
    output = capsys.readouterr().out
    assert "LIVE_MODE_DISABLED_FOR_PHASE_9" in output
    assert '"live_validation_requested": true' in output
    assert '"live_validation_performed": false' in output
    assert '"network_calls_made": false' in output


def _synthetic_candles():
    candles = []
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    for index in range(20):
        opening = start + timedelta(minutes=15 * index)
        row = {
            "date": opening,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 100,
        }
        if index == 17:
            row.update(open=100.0, high=100.0, low=60.0, close=100.0)
        elif index == 18:
            row.update(open=90.0, high=130.0, low=90.0, close=120.0)
        elif index == 19:
            row.update(open=110.0, high=120.0, low=100.0, close=115.0)
        candles.append(row)
    return candles


@pytest.mark.parametrize("prepared", [False, True])
def test_synthetic_diagnostic_shows_candidate_without_persistence_or_execution(
    prepared, monkeypatch
):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    clock = _Clock(NOW)
    adapter, client, auth, _ = _adapter(candles=_synthetic_candles(), clock=clock)
    if prepared:
        import app.mission04.instrument_registry as registry_module
        import app.mission04.kite_market_data as market_data_module

        snapshot = prepare_application_master(client.master, NOW)
        expected = resolve_instrument_registry(
            client.master,
            trading_at=NOW,
            master_fetched_at=NOW,
            reference_at=NOW,
            freshness_policy=_policy().master_freshness,
        )

        def unexpected(*args, **kwargs):
            raise AssertionError("A diagnostic reprocessed the instrument master")

        monkeypatch.setattr(market_data_module, "_fingerprint", unexpected)
        monkeypatch.setattr(registry_module, "_fingerprint", unexpected)
        monkeypatch.setattr(
            KiteReadOnlyMarketDataAdapter, "_canonical_master_record", unexpected
        )
        adapter = KiteReadOnlyMarketDataAdapter(
            auth, clock=clock, policy=_policy(), prepared_master=snapshot
        )
    calendar = TradingCalendar(
        {
            "schema_version": 1,
            "calendar_version": "synthetic-2026",
            "calendar_year": 2026,
            "market_segment": "NSE_EQUITY_DERIVATIVES",
            "source_description": "Synthetic test calendar",
            "source_reference": "TEST-CALENDAR",
            "verified_at": "2026-12-21T08:00:00Z",
            "effective_from": "2026-12-21",
            "effective_to": "2026-12-21",
            "open_dates": ["2026-12-21"],
            "closed_dates": [],
            "special_sessions": [],
        },
        max_age=timedelta(days=7),
    )
    result = run_market_data_diagnostic(
        adapter,
        calendar,
        clock=clock,
        checked_at=NOW,
        authentication_baseline_at=datetime(2026, 12, 21, 9, 0, tzinfo=IST),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )

    assert result.status == "VALIDATED"
    assert result.live_validation_requested is True
    assert result.spot_identity["instrument_token"] == SPOT_TOKEN
    assert result.futures_identity["lot_size"] == 25
    assert result.latest_completed_spot_candle["close_at"] == (
        datetime(2026, 12, 21, 14, 15, tzinfo=IST).isoformat()
    )
    assert result.candidate_signal["qualified"] is True
    assert result.candidate_signal["direction"] == "LONG"
    assert result.futures_quote["freshness"] == "FRESH"
    assert set(result.stage_timings_ms) == {
        "authentication",
        "instrument_master",
        "registry_resolution",
        "calendar_evaluation",
        "spot_candles_and_strategy",
        "futures_quote",
    }
    assert all(
        isinstance(duration_ms, int) and duration_ms >= 0
        for duration_ms in result.stage_timings_ms.values()
    )
    assert all(call[0] != "place_order" for call in client.calls)
    assert not hasattr(result, "trade_id")
    if prepared:
        second = run_market_data_diagnostic(
            adapter,
            calendar,
            clock=clock,
            checked_at=NOW,
            authentication_baseline_at=datetime(2026, 12, 21, 9, 0, tzinfo=IST),
            regular_session_source_reference="synthetic regular-hours source",
            freshness_policy=adapter.policy.master_freshness,
        )
        assert second.status == "VALIDATED"
        assert second.spot_identity == result.spot_identity
        assert second.futures_identity == result.futures_identity
        assert second.futures_identity["master_fingerprint"] == expected.metadata.master_fingerprint
        assert not any(call[0] == "instruments" for call in client.calls)


def test_verified_timestamp_diagnostic_uses_normalized_strategy_candles():
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    clock = _Clock(NOW)
    adapter, client, _, _ = _adapter(
        candles=_synthetic_candles(),
        clock=clock,
    )
    calendar = TradingCalendar(
        {
            "schema_version": 1,
            "calendar_version": "synthetic-2026",
            "calendar_year": 2026,
            "market_segment": "NSE_EQUITY_DERIVATIVES",
            "source_description": "Synthetic test calendar",
            "source_reference": "TEST-CALENDAR",
            "verified_at": "2026-12-21T08:00:00Z",
            "effective_from": "2026-12-21",
            "effective_to": "2026-12-21",
            "open_dates": ["2026-12-21"],
            "closed_dates": [],
            "special_sessions": [],
        },
        max_age=timedelta(days=7),
    )

    result = run_market_data_diagnostic(
        adapter,
        calendar,
        clock=clock,
        checked_at=NOW,
        authentication_baseline_at=datetime(2026, 12, 21, 9, 0, tzinfo=IST),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )

    assert result.status == "VALIDATED"
    assert result.candidate_signal is not None
    assert result.latest_completed_spot_candle is not None
    assert result.raw_candle_inspection is None
    assert any(call[0] == "historical_data" for call in client.calls)
    assert all(call[0] != "place_order" for call in client.calls)


def test_raw_candle_inspection_preserves_naive_timestamp_without_localizing():
    naive_timestamp = datetime(2026, 12, 20, 9, 15)
    adapter, _, _, _ = _adapter(
        candles=[
            {
                "date": naive_timestamp,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
            }
        ],
    )
    assert adapter.verify(NOW).authenticated
    spot = _resolved(adapter).spot

    sample = adapter.inspect_historical_spot_candles(
        spot,
        start_at=datetime(2026, 12, 20, 9, 15, tzinfo=IST),
        end_at=datetime(2026, 12, 20, 9, 30, tzinfo=IST),
    )

    assert sample.candles[0]["date"] is naive_timestamp


def test_expired_diagnostic_deadline_prevents_profile_and_market_data_calls():
    adapter, client, auth, _ = _adapter(deadline_at=time.monotonic() - 1)

    with pytest.raises(MarketDataUnavailableError, match="deadline exceeded"):
        adapter.verify(NOW)

    assert auth.verify_calls == []
    assert client.calls == []


def test_call_finishing_after_deadline_prevents_next_kite_request():
    adapter, client, _, _ = _adapter(
        deadline_at=time.monotonic() + 0.2
    )
    assert adapter.verify(NOW).authenticated

    def delayed_instruments():
        client.calls.append(("instruments",))
        time.sleep(0.25)
        return client.master

    client.instruments = delayed_instruments
    with pytest.raises(MarketDataUnavailableError, match="deadline exceeded"):
        adapter.fetch_master(NOW)

    assert client.calls == [("instruments",)]
