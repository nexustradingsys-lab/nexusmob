from __future__ import annotations

from datetime import date, datetime, timezone
import json
import sys

import pytest

from app.mission04.futures_metadata_diagnostic import (
    build_futures_metadata_report,
)
from app.mission04.kite_market_data import (
    KiteReadOnlyMarketDataAdapter,
    RawKiteInstrumentMasterSnapshot,
)
from app.mission04.market_data import MarketDataMalformedError


CAPTURED_AT = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)


def _nifty_future(**overrides):
    return {
        "exchange": "NFO",
        "segment": "NFO-FUT",
        "instrument_type": "FUT",
        "tradingsymbol": "NIFTY30JANFUT",
        "instrument_token": 987654321,
        "expiry": date(2030, 1, 31),
        "lot_size": 25,
        "tick_size": 0.05,
        "underlying": "NIFTY",
        "contract_cycle": "MONTHLY",
        "name": "NIFTY",
        **overrides,
    }


def _snapshot(*records):
    return RawKiteInstrumentMasterSnapshot(
        records=tuple(records),
        fetched_at=CAPTURED_AT,
    )


def test_report_filters_and_sanitizes_instrument_master():
    token = 987654321
    report = build_futures_metadata_report(
        _snapshot(
            _nifty_future(
                access_token="must-not-leak",
                api_secret="also-must-not-leak",
                unknown_field="unknown-must-not-leak",
            ),
            _nifty_future(
                segment="NFO-OPT",
                instrument_type="CE",
                tradingsymbol="NIFTY-WEEKLY-OPTION",
            ),
            _nifty_future(
                underlying="BANKNIFTY",
                name="BANKNIFTY",
                tradingsymbol="BANKNIFTY-FUT",
            ),
            _nifty_future(
                underlying=None,
                name=None,
                tradingsymbol="NIFTY-UNCLASSIFIED-FUT",
            ),
        )
    )

    encoded = json.dumps(report, sort_keys=True)
    assert report["captured_at_utc"] == "2030-01-07T09:00:00Z"
    assert report["nfo_futures_count"] == 3
    assert report["nifty_records_count"] == 1
    assert report["unclassified_nfo_futures_count"] == 1
    assert report["filter"]["tradingsymbol_used_for_identity"] is False
    record = report["records"][0]
    assert record["instrument_token_present"] is True
    assert record["field_presence"]["instrument_token"] is True
    assert "instrument_token" not in record["metadata"]
    assert token not in record.values()
    assert str(token) not in encoded
    assert "must-not-leak" not in encoded
    assert "also-must-not-leak" not in encoded
    assert "unknown-must-not-leak" not in encoded
    assert "BANKNIFTY-FUT" not in encoded
    assert "NIFTY-UNCLASSIFIED-FUT" not in encoded


def test_report_marks_missing_and_invalid_metadata_without_echoing_values():
    report = build_futures_metadata_report(
        _snapshot(
            _nifty_future(
                instrument_token="private-token-value",
                expiry="not-a-date",
                lot_size=0,
                tick_size="not-a-tick",
                underlying=None,
                contract_cycle="UNKNOWN",
                name="NIFTY",
            )
        )
    )
    record = report["records"][0]

    assert record["missing_fields"] == ["underlying"]
    assert record["invalid_fields"] == [
        "contract_cycle",
        "expiry",
        "instrument_token",
        "lot_size",
        "tick_size",
    ]
    assert record["field_presence"]["instrument_token"] is True
    assert record["instrument_token_present"] is True
    assert "private-token-value" not in json.dumps(report, sort_keys=True)


def test_report_detects_classification_and_duplicate_token_conflicts():
    report = build_futures_metadata_report(
        _snapshot(
            _nifty_future(
                instrument_token=42,
                name="BANKNIFTY",
                contract_cycle="MONTHLY",
            ),
            _nifty_future(
                instrument_token=42,
                name="NIFTY",
                contract_cycle="WEEKLY",
                expiry=date(2030, 2, 28),
            ),
        )
    )

    assert report["nifty_records_count"] == 2
    assert report["duplicate_token_classification_inconsistency_count"] == 1
    assert report["records"][0]["classification_conflicts"] == [
        "duplicate_token_classification_inconsistency",
        "underlying_name_mismatch",
    ]
    assert report["records"][1]["classification_conflicts"] == [
        "duplicate_token_classification_inconsistency"
    ]
    assert "42" not in json.dumps(report, sort_keys=True)


def test_duplicate_tokens_with_conflicting_explicit_names_are_detected():
    report = build_futures_metadata_report(
        _snapshot(
            _nifty_future(
                instrument_token=51,
                underlying=None,
                name="NIFTY",
            ),
            _nifty_future(
                instrument_token=51,
                underlying=None,
                name="BANKNIFTY",
            ),
        )
    )

    assert report["nifty_records_count"] == 1
    assert report["duplicate_token_classification_inconsistency_count"] == 1
    assert report["records"][0]["classification_conflicts"] == [
        "duplicate_token_classification_inconsistency"
    ]


def test_raw_diagnostic_read_does_not_apply_trading_master_classification():
    incomplete_future = _nifty_future(
        instrument_token=73,
        underlying=None,
        contract_cycle=None,
    )

    class FakeKite:
        def __init__(self):
            self.calls = []

        def instruments(self):
            self.calls.append("instruments")
            return [incomplete_future]

    class FakeAuthSession:
        def __init__(self, client):
            self.client = client

        def create_kite_client(self, *, verify_profile=False):
            assert verify_profile is True
            return self.client

    client = FakeKite()
    adapter = KiteReadOnlyMarketDataAdapter.for_instrument_master_diagnostic(
        FakeAuthSession(client),
        clock=lambda: CAPTURED_AT,
    )

    assert adapter.verify(CAPTURED_AT).authenticated is True
    snapshot = adapter.fetch_raw_instrument_master_for_diagnostic(CAPTURED_AT)
    with pytest.raises(MarketDataMalformedError, match="diagnostic-only"):
        adapter.fetch_master(CAPTURED_AT)

    assert client.calls == ["instruments"]
    assert snapshot.records == (incomplete_future,)
    assert snapshot.fetched_at == CAPTURED_AT


def test_cli_requires_acknowledgement_before_authentication_or_network(
    monkeypatch, capsys
):
    from app.mission04 import __main__ as mission_main

    def forbidden(*args, **kwargs):
        assert not args and not kwargs
        raise AssertionError("Authentication/configuration must not be accessed.")

    monkeypatch.setattr(mission_main, "KiteAuthSession", forbidden)
    monkeypatch.setattr(mission_main, "load_runtime_configuration", forbidden)
    monkeypatch.setattr(
        sys,
        "argv",
        ["mission04", "futures-metadata-check"],
    )

    assert mission_main.main() == 2
    output = json.loads(capsys.readouterr().out)
    assert output == {
        "error": "Explicit read-only Kite request acknowledgement required.",
        "network_calls_made": False,
        "status": "ACKNOWLEDGEMENT_REQUIRED",
    }


def test_cli_runs_diagnostic_only_after_acknowledgement(monkeypatch):
    from app.mission04 import __main__ as mission_main

    calls = []
    monkeypatch.setattr(
        mission_main,
        "_run_futures_metadata_check",
        lambda: calls.append("run") or 0,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mission04",
            "futures-metadata-check",
            "--confirm-read-only-kite-request",
        ],
    )

    assert mission_main.main() == 0
    assert calls == ["run"]


def test_diagnostic_cli_uses_only_fake_readonly_kite_and_needs_no_calendar(
    monkeypatch, capsys
):
    from app.mission04 import __main__ as mission_main

    record = _nifty_future(instrument_token=13579)

    def forbidden_runtime_loader(*args, **kwargs):
        assert not args and not kwargs
        raise AssertionError("Trading calendar/policy configuration is not required.")

    class FakeKite:
        def __init__(self):
            self.calls = []

        def instruments(self):
            self.calls.append("instruments")
            return [record]

    class FakeAuthSession:
        def __init__(self, client):
            self.client = client

        def get_access_token(self):
            return "synthetic-token-not-for-output"

        def create_kite_client(self, *, verify_profile=False):
            assert verify_profile is True
            return self.client

    client = FakeKite()
    auth = FakeAuthSession(client)
    monkeypatch.setattr(
        mission_main,
        "settings",
        type("SettingsStub", (), {"kite_credentials_configured": True})(),
    )
    monkeypatch.setattr(
        mission_main,
        "KiteAuthSession",
        lambda _settings: auth,
    )
    monkeypatch.setattr(
        mission_main,
        "load_runtime_configuration",
        forbidden_runtime_loader,
    )

    assert mission_main._run_futures_metadata_check() == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert client.calls == ["instruments"]
    assert report["nifty_records_count"] == 1
    assert "synthetic-token-not-for-output" not in output
    assert "13579" not in output


def test_diagnostic_cli_reports_missing_credentials_without_authentication(
    monkeypatch, capsys
):
    from app.mission04 import __main__ as mission_main

    def forbidden(*args, **kwargs):
        assert not args and not kwargs
        raise AssertionError("Authentication must not be constructed.")

    monkeypatch.setattr(
        mission_main,
        "settings",
        type("SettingsStub", (), {"kite_credentials_configured": False})(),
    )
    monkeypatch.setattr(mission_main, "KiteAuthSession", forbidden)

    assert mission_main._run_futures_metadata_check() == 3
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "AUTHENTICATION_CONFIGURATION_REQUIRED"
    assert result["network_calls_made"] is False
    assert "API key and API secret" in result["requirement"]


def test_diagnostic_cli_reports_missing_session_without_network(
    monkeypatch, capsys
):
    from app.mission04 import __main__ as mission_main

    class FakeAuthSession:
        def __init__(self, _settings):
            pass

        def get_access_token(self):
            return None

        def create_kite_client(self, *, verify_profile=False):
            raise AssertionError("A Kite client must not be created without a token.")

    monkeypatch.setattr(
        mission_main,
        "settings",
        type("SettingsStub", (), {"kite_credentials_configured": True})(),
    )
    monkeypatch.setattr(mission_main, "KiteAuthSession", FakeAuthSession)

    assert mission_main._run_futures_metadata_check() == 3
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "AUTHENTICATION_CONFIGURATION_REQUIRED"
    assert result["network_calls_made"] is False
    assert "authenticated Kite session" in result["requirement"]
