from __future__ import annotations

import ast
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from kiteconnect.exceptions import KiteException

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
    SelectedContract,
    resolve_instrument_registry,
)
from app.mission04.kite_market_data import (
    CandleTimestampSemantics,
    KiteMarketDataPolicy,
    KiteReadOnlyMarketDataAdapter,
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
_METADATA_DIR = Path(".")


@pytest.fixture(autouse=True)
def _metadata_directory(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "_METADATA_DIR", tmp_path)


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

    def quote(self, key):
        self.calls.append(("quote", key))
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
    futures = {
        row["tradingsymbol"]: row
        for row in client.master
        if row.get("tradingsymbol") in {"NIFTY26DECFUT", "NIFTY27JANFUT", "NIFTY27FEBFUT"}
    }
    if "NIFTY26DECFUT" not in futures:
        futures["NIFTY26DECFUT"] = _future_record(
            symbol="NIFTY26DECFUT", expiry=date(2026, 12, 29)
        )
    metadata = {
        "schema_version": 1,
        "verified_at": current_clock().isoformat(),
        "source": "synthetic test metadata",
        "contracts": [
            {
                "symbol": row["tradingsymbol"],
                "exchange": row["exchange"],
                "segment": row["segment"],
                "instrument_type": row["instrument_type"],
                "expiry": row["expiry"].isoformat() if isinstance(row["expiry"], date) else row["expiry"],
                "lot_size": row["lot_size"],
                "tick_size": row["tick_size"],
            }
            for row in futures.values()
        ],
    }
    metadata_path = _METADATA_DIR / f"{uuid4().hex}.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    adapter = KiteReadOnlyMarketDataAdapter(
        auth,
        clock=current_clock,
        policy=policy or _policy(),
        deadline_at=deadline_at,
        contract_metadata_path=metadata_path,
    )
    return adapter, client, auth, current_clock


def _resolved(adapter, reference_at=NOW):
    client = adapter._client._KiteReadOnlyClientView__client
    quotes = client.quotes
    client.quotes = None
    try:
        snapshot = adapter.fetch_contract_metadata(reference_at)
    finally:
        client.quotes = quotes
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


@pytest.mark.parametrize("token", [None, 0, True, 900001.0])
def test_selected_contract_requires_an_exact_positive_integer_quote_token(token):
    key = f"NFO:{FUTURES_SYMBOL}"
    adapter, client, _, _ = _adapter(quotes={key: {"instrument_token": token}})
    adapter.verify(NOW)
    with pytest.raises(MarketDataMalformedError, match="token"):
        adapter.fetch_contract_metadata(NOW)
    assert client.calls == [("quote", key)]


def test_metadata_refresh_replaces_bounded_snapshot_without_catalogue():
    adapter, client, _, _ = _adapter()
    adapter.verify(NOW)
    first = adapter.fetch_contract_metadata(NOW)
    with pytest.raises(TypeError):
        first.records[1]["lot_size"] = 50
    metadata = json.loads(adapter._contract_metadata_path.read_text(encoding="utf-8"))
    for row in metadata["contracts"]:
        if row["symbol"] == FUTURES_SYMBOL:
            row["lot_size"] = 50
    adapter._contract_metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    second = adapter.fetch_contract_metadata(NOW)

    assert first.records[1]["lot_size"] == 25
    assert second.records[1]["lot_size"] == 50
    assert all(call[0] == "quote" for call in client.calls)


def test_invalid_refresh_discards_previous_contract_snapshot():
    adapter, _, _, _ = _adapter()
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    adapter._contract_metadata_path.write_text("{", encoding="utf-8")
    with pytest.raises(MarketDataMalformedError):
        adapter.fetch_contract_metadata(NOW)
    with pytest.raises(FuturesQuoteUnavailableError):
        adapter.fetch_futures_quote(_stored_contract(selected))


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
            adapter.fetch_contract_metadata(NOW)
        assert client.calls == []


def test_market_data_calls_never_reuse_client_after_token_expiration():
    from kiteconnect.exceptions import TokenException

    client = _FakeKite()
    adapter, _, _, _ = _adapter()
    adapter.verify(NOW)

    def expired(_key):
        raise TokenException("synthetic expired token")

    adapter._client.quote = expired
    with pytest.raises(KiteAuthenticationError, match="expired"):
        adapter.fetch_contract_metadata(NOW)
    with pytest.raises(KiteAuthenticationError, match="profile-verified"):
        adapter.fetch_contract_metadata(NOW)
    assert client.calls == []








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
    with pytest.raises(MarketDataMalformedError, match="16-day history safety bound"):
        adapter.fetch_historical_spot_candles(
            spot, start_at=NOW, end_at=NOW + timedelta(days=17, seconds=1)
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
    assert client.calls[-1] == ("quote", f"NFO:{FUTURES_SYMBOL}")


def test_futures_quote_market_data_outage_uses_provider_unavailable_error():
    adapter, _, _, _ = _adapter()
    adapter.verify(NOW)
    selected = _resolved(adapter).futures

    def unavailable(_key):
        assert _key == f"NFO:{FUTURES_SYMBOL}"
        raise KiteException("synthetic transport failure")

    adapter._client.quote = unavailable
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
    assert sum(call[0] == "quote" for call in client.calls) == 2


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


@pytest.mark.parametrize("instrument", ["spot", "futures"])
def test_kite_rest_quote_naive_timestamp_is_interpreted_as_ist(instrument):
    key = "NSE:NIFTY 50" if instrument == "spot" else f"NFO:{FUTURES_SYMBOL}"
    token = SPOT_TOKEN if instrument == "spot" else FUTURES_TOKEN
    expected = NOW - timedelta(seconds=2)
    quotes = {
        key: {
            "last_price": 25000,
            "instrument_token": token,
            "timestamp": expected.astimezone(IST).replace(tzinfo=None),
        }
    }
    adapter, _, _, _ = _adapter(quotes=quotes)
    adapter.verify(NOW)
    registry = _resolved(adapter)

    quote = (
        adapter.fetch_latest_spot_quote(registry.spot)
        if instrument == "spot"
        else adapter.fetch_futures_quote(_stored_contract(registry.futures))
    )
    assert quote.source_timestamp == expected


def test_stale_naive_kite_rest_quote_timestamp_is_rejected():
    key = f"NFO:{FUTURES_SYMBOL}"
    quotes = {
        key: {
            "last_price": 25000,
            "instrument_token": FUTURES_TOKEN,
            "timestamp": (NOW - timedelta(minutes=2)).astimezone(IST).replace(tzinfo=None),
        }
    }
    adapter, _, _, _ = _adapter(quotes=quotes)
    adapter.verify(NOW)
    selected = _resolved(adapter).futures
    with pytest.raises(FuturesQuoteStaleError):
        adapter.fetch_futures_quote(_stored_contract(selected))


def test_manual_metadata_snapshot_cannot_outlive_contract_expiry():
    clock = _Clock()
    policy = KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        master_freshness=MasterFreshnessPolicy(max_age=None),
        execution=PaperExecutionPolicy(
            quote_max_age=timedelta(seconds=30),
            instrument_master_max_age=None,
            quote_clock_skew=timedelta(seconds=1),
        ),
    )
    adapter, _, _, _ = _adapter(clock=clock, policy=policy)
    adapter.verify(NOW)
    spot = _resolved(adapter).spot
    clock.value = datetime(2027, 1, 29, 10, 0, tzinfo=IST)

    with pytest.raises(MarketDataStaleError, match="expired"):
        adapter.fetch_historical_spot_candles(
            spot, start_at=clock.value, end_at=clock.value
        )


def test_manual_metadata_passes_registry_and_execution_after_24_hours():
    from app.mission04.paper_execution import _validate_contract

    at = datetime(2027, 1, 19, 10, 0, tzinfo=IST)
    clock = _Clock(at)
    policy = KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        master_freshness=MasterFreshnessPolicy(max_age=None),
        execution=PaperExecutionPolicy(
            quote_max_age=timedelta(seconds=30),
            instrument_master_max_age=None,
            quote_clock_skew=timedelta(seconds=1),
        ),
    )
    adapter, _, _, _ = _adapter(clock=clock, policy=policy)
    path = adapter._contract_metadata_path
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata["verified_at"] = "2026-12-20T22:49:24+05:30"
    path.write_text(json.dumps(metadata), encoding="utf-8")
    adapter.verify(at)
    registry = _resolved(adapter, reference_at=at)

    selected = _validate_contract(
        registry.futures,
        trading_date=at.date(),
        reference_at=at,
        max_age=policy.execution.instrument_master_max_age,
    )
    assert selected.tradingsymbol == FUTURES_SYMBOL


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
    with pytest.raises(MarketDataMalformedError, match="expiry"):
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
    assert [call for call in client.calls if call[0] == "quote"] == [("quote", key)] * 2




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


def _diagnostic_calendar():
    return TradingCalendar(
        {
            "schema_version": 1,
            "calendar_version": "synthetic-2026",
            "calendar_year": 2026,
            "market_segment": "NSE_EQUITY_DERIVATIVES",
            "source_description": "Synthetic test calendar",
            "source_reference": "TEST-CALENDAR",
            "verified_at": "2026-12-21T08:00:00Z",
            "effective_from": "2026-12-05",
            "effective_to": "2026-12-21",
            "open_dates": ["2026-12-21"],
            "closed_dates": [
                (date(2026, 12, 5) + timedelta(days=index)).isoformat()
                for index in range(16)
                if (date(2026, 12, 5) + timedelta(days=index)).weekday() < 5
            ],
            "special_sessions": [],
        },
    )


def _early_session_history(now, calendars):
    rows = []
    first = now.date() - timedelta(days=16)
    for offset in range(17):
        day = first + timedelta(days=offset)
        calendar = calendars[day.year]
        if calendar.evaluate(day, checked_at=now).status.value != "OPEN":
            continue
        start = datetime.combine(day, datetime_time(9, 15), IST)
        count = int((now - start).total_seconds() // 900) if day == now.date() else 25
        for index in range(count):
            rows.append({
                "date": start + timedelta(minutes=15 * index),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 100,
            })
    rows[-3].update(open=100.0, high=100.0, low=60.0, close=100.0)
    rows[-2].update(open=90.0, high=130.0, low=90.0, close=120.0)
    rows[-1].update(open=110.0, high=120.0, low=100.0, close=115.0)
    return rows


def test_diagnostic_uses_previous_sessions_for_0945_current_day_signal(monkeypatch):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    monkeypatch.setitem(globals(), "NOW", now)
    calendar = TradingCalendar.from_file(
        "data/mission04/nse_equity_derivatives_calendar_2026.json"
    )
    candles = _early_session_history(now, {2026: calendar})
    clock = _Clock(now)
    adapter, client, _, _ = _adapter(candles=candles, clock=clock)
    original_fetch = client.historical_data

    def delayed_fetch(*args):
        result = original_fetch(*args)
        clock.value += timedelta(seconds=2)
        return result

    client.historical_data = delayed_fetch
    result = run_market_data_diagnostic(
        adapter, calendar, clock=clock, checked_at=now,
        authentication_baseline_at=now - timedelta(minutes=5),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )

    assert result.status == "VALIDATED"
    assert result.candidate_signal["qualified"] is True
    assert result.candidate_signal["direction"] == "LONG"
    assert result.candle_validation["completed"] == len(candles)
    assert len(candles) == 252
    assert result.latest_completed_spot_candle["close_at"] == now.isoformat()
    request = next(call for call in client.calls if call[0] == "historical_data")
    assert request[2] == datetime(2026, 12, 5, 9, 15)
    assert all(call[0] != "place_order" for call in client.calls)


def test_worker_rechecks_entry_cutoff_after_slow_quote_requests(repo, monkeypatch):
    from app.mission04.worker import AuthenticationStatus, Mission04Worker

    now = datetime(2026, 12, 21, 14, 29, 55, tzinfo=IST)
    monkeypatch.setitem(globals(), "NOW", now)
    calendar = TradingCalendar.from_file(
        "data/mission04/nse_equity_derivatives_calendar_2026.json"
    )
    clock = _Clock(now)
    adapter, client, _, _ = _adapter(
        candles=_early_session_history(now, {2026: calendar}), clock=clock
    )
    original_verify = adapter.verify

    def authenticated_before_signal(reference_at):
        status = original_verify(reference_at)
        return AuthenticationStatus(
            True, reference_at - timedelta(minutes=20), status.session_epoch
        )

    adapter.verify = authenticated_before_signal

    def delayed_quote(key):
        clock.value += timedelta(seconds=2)
        token = SPOT_TOKEN if key == "NSE:NIFTY 50" else FUTURES_TOKEN
        return {key: {
            "last_price": 25000.0,
            "instrument_token": token,
            "exchange_timestamp": clock.value,
        }}

    client.quote = delayed_quote
    original_fetch = client.historical_data

    def delayed_fetch(*args):
        result = original_fetch(*args)
        clock.value += timedelta(seconds=2)
        return result

    client.historical_data = delayed_fetch
    repo._clock = clock
    worker = Mission04Worker(
        repo, clock=clock, calendar=calendar, authentication=adapter,
        spot_provider=adapter, futures_provider=adapter, instrument_metadata=adapter,
        execution_policy=adapter.policy.execution,
        master_freshness=adapter.policy.master_freshness,
    )

    worker.run_cycle()

    assert clock.value.time() >= datetime_time(14, 30)
    assert repo.get_trade_by_date(now.date()) is None


@pytest.mark.parametrize("missing", ["previous_session", "previous_bar", "current_bar"])
def test_diagnostic_rejects_missing_history_without_bridging(monkeypatch, missing):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    monkeypatch.setitem(globals(), "NOW", now)
    calendar = TradingCalendar.from_file(
        "data/mission04/nse_equity_derivatives_calendar_2026.json"
    )
    candles = _early_session_history(now, {2026: calendar})
    if missing == "previous_session":
        candles = [row for row in candles if row["date"].date() != date(2026, 12, 18)]
    elif missing == "previous_bar":
        candles.pop(20)
    else:
        candles.pop()
    clock = _Clock(now)
    adapter, _, _, _ = _adapter(candles=candles, clock=clock)
    result = run_market_data_diagnostic(
        adapter, calendar, clock=clock, checked_at=now,
        authentication_baseline_at=now - timedelta(minutes=5),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )

    assert result.status == "PARTIAL_OR_BLOCKED"
    assert result.candidate_signal is None
    assert any("coverage" in error.lower() for error in result.errors)


def test_diagnostic_requires_verified_previous_year_calendar(monkeypatch):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    now = datetime(2027, 1, 4, 9, 45, tzinfo=IST)
    monkeypatch.setitem(globals(), "NOW", now)
    current = TradingCalendar.from_file(
        "deploy/calendars/mission04-2027-operator-confirmed.json"
    )
    previous = TradingCalendar.from_file(
        "data/mission04/nse_equity_derivatives_calendar_2026.json"
    )
    candles = _early_session_history(now, {2026: previous, 2027: current})
    clock = _Clock(now)
    adapter, _, _, _ = _adapter(candles=candles, clock=clock)
    options = dict(
        clock=clock, checked_at=now,
        authentication_baseline_at=now - timedelta(minutes=5),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )
    blocked = run_market_data_diagnostic(adapter, current, **options)
    assert blocked.status == "PARTIAL_OR_BLOCKED"
    assert any("previous-year calendar" in error.lower() for error in blocked.errors)

    allowed = run_market_data_diagnostic(
        adapter, current, previous_calendar=previous, **options
    )
    assert allowed.status == "VALIDATED"
    assert allowed.candidate_signal["qualified"] is True


@pytest.mark.parametrize(("login_before", "expect_trade"), [(True, True), (False, False)])
def test_worker_uses_history_for_current_day_pair_without_auth_replay(
    repo, monkeypatch, login_before, expect_trade
):
    from app.mission04.models import Mission04LifecycleState
    from app.mission04.worker import Mission04Worker

    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    monkeypatch.setitem(globals(), "NOW", now)
    calendar = TradingCalendar.from_file(
        "data/mission04/nse_equity_derivatives_calendar_2026.json"
    )
    candles = _early_session_history(now, {2026: calendar})
    clock = _Clock(now - timedelta(minutes=5) if login_before else now)
    adapter, client, _, _ = _adapter(candles=candles, clock=clock)

    def quote(key):
        client.calls.append(("quote", key))
        clock.value += timedelta(seconds=2)
        token = SPOT_TOKEN if key == "NSE:NIFTY 50" else FUTURES_TOKEN
        return {key: {
            "last_price": 25000.0,
            "instrument_token": token,
            "exchange_timestamp": clock.value - timedelta(seconds=2),
        }}

    client.quote = quote
    original_fetch = client.historical_data

    def delayed_fetch(*args):
        result = [
            row for row in original_fetch(*args)
            if args[1] <= row["date"].replace(tzinfo=None) <= args[2]
        ]
        clock.value += timedelta(seconds=2)
        return result

    client.historical_data = delayed_fetch
    repo._clock = clock
    worker = Mission04Worker(
        repo, clock=clock, calendar=calendar, authentication=adapter,
        spot_provider=adapter, futures_provider=adapter, instrument_metadata=adapter,
        execution_policy=adapter.policy.execution,
        master_freshness=adapter.policy.master_freshness,
    )
    if login_before:
        assert worker.run_cycle().lifecycle_state is Mission04LifecycleState.SESSION_ARMED
        clock.value = now

    session = worker.run_cycle()
    trade = repo.get_trade_by_date(now.date())

    assert (trade is not None) is expect_trade
    if expect_trade:
        assert session.lifecycle_state is Mission04LifecycleState.POSITION_OPEN
        assert trade.entry_at >= now
        clock.value = now + timedelta(seconds=30)
        monitored = worker.run_cycle()
        assert monitored.lifecycle_state is Mission04LifecycleState.POSITION_OPEN, monitored.reason
    else:
        assert session.lifecycle_state is Mission04LifecycleState.SCANNING
    assert all(call[0] != "place_order" for call in client.calls)


@pytest.mark.parametrize("missing", ["latest", "internal", "warmup"])
def test_diagnostic_rejects_incomplete_strategy_data(missing, monkeypatch):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    candles = _synthetic_candles()
    if missing == "internal":
        monkeypatch.setitem(globals(), "NOW", NOW - timedelta(minutes=15))
        candles = candles[:10] + candles[11:]
    elif missing == "warmup":
        monkeypatch.setitem(globals(), "NOW", NOW - timedelta(minutes=30))
        candles = candles[:19]
    clock = _Clock(NOW)
    adapter, _, _, _ = _adapter(candles=candles, clock=clock)
    result = run_market_data_diagnostic(
        adapter,
        _diagnostic_calendar(),
        clock=clock,
        checked_at=NOW,
        authentication_baseline_at=datetime(2026, 12, 21, 9, 0, tzinfo=IST),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )

    assert result.status == "PARTIAL_OR_BLOCKED"
    assert result.candidate_signal is None
    expected_error = "insufficient" if missing == "warmup" else "coverage"
    assert any(expected_error in error.lower() for error in result.errors)


def test_diagnostic_accepts_complete_data_with_no_signal(monkeypatch):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    monkeypatch.setitem(globals(), "NOW", NOW - timedelta(minutes=15))
    candles = [
        {**row, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
        for row in _synthetic_candles()
    ]
    clock = _Clock(NOW)
    adapter, _, _, _ = _adapter(candles=candles, clock=clock)
    result = run_market_data_diagnostic(
        adapter,
        _diagnostic_calendar(),
        clock=clock,
        checked_at=NOW,
        authentication_baseline_at=datetime(2026, 12, 21, 9, 0, tzinfo=IST),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=adapter.policy.master_freshness,
    )

    assert result.status == "VALIDATED"
    assert result.candidate_signal["qualified"] is False
    assert result.errors == ()


def test_diagnostic_reports_operator_metadata_policy_without_claiming_freshness(monkeypatch):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    monkeypatch.setitem(globals(), "NOW", NOW - timedelta(minutes=15))
    clock = _Clock(NOW)
    policy = KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        master_freshness=MasterFreshnessPolicy(max_age=None),
        execution=PaperExecutionPolicy(
            quote_max_age=timedelta(seconds=30),
            instrument_master_max_age=None,
            quote_clock_skew=timedelta(seconds=1),
        ),
    )
    adapter, _, _, _ = _adapter(candles=_synthetic_candles(), clock=clock, policy=policy)
    result = run_market_data_diagnostic(
        adapter,
        _diagnostic_calendar(),
        clock=clock,
        checked_at=NOW,
        authentication_baseline_at=datetime(2026, 12, 21, 9, 0, tzinfo=IST),
        regular_session_source_reference="synthetic regular-hours source",
        freshness_policy=policy.master_freshness,
    )

    assert result.status == "VALIDATED"
    assert result.contract_metadata_status == "OPERATOR_VALID_UNTIL_EXPIRY"


def test_synthetic_diagnostic_shows_candidate_without_persistence_or_execution(
    monkeypatch
):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    monkeypatch.setitem(globals(), "NOW", NOW - timedelta(minutes=15))
    clock = _Clock(NOW)
    adapter, client, _, _ = _adapter(candles=_synthetic_candles(), clock=clock)
    monkeypatch.setattr(
        client, "instruments",
        lambda: pytest.fail("Mission 04 must not request the instrument catalogue"),
    )
    calendar = _diagnostic_calendar()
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
        "contract_metadata",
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
    assert second.futures_identity == result.futures_identity
    assert not any(call[0] == "instruments" for call in client.calls)


def test_verified_timestamp_diagnostic_uses_normalized_strategy_candles(monkeypatch):
    from app.mission04.market_data_diagnostic import run_market_data_diagnostic

    monkeypatch.setitem(globals(), "NOW", NOW - timedelta(minutes=15))
    clock = _Clock(NOW)
    adapter, client, _, _ = _adapter(
        candles=_synthetic_candles(),
        clock=clock,
    )
    calendar = _diagnostic_calendar()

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

    def delayed_quote(key):
        client.calls.append(("quote", key))
        time.sleep(0.25)
        return {key: {"instrument_token": FUTURES_TOKEN}}

    client.quote = delayed_quote
    with pytest.raises(MarketDataUnavailableError, match="deadline exceeded"):
        adapter.fetch_contract_metadata(NOW)

    assert client.calls == [("quote", f"NFO:{FUTURES_SYMBOL}")]
