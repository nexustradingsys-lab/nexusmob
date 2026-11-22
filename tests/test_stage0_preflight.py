import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.acquisition.stage0 import Stage0Acquisition
from app.acquisition.stage0 import SECTOR_SYMBOLS
from app.acquisition.kite import ZerodhaMarketDataProvider
from app.auth.zerodha import KiteAuthenticationError
from app.automation.run_manager import ArtifactExistsError, RunLockError, RunManager
from app.automation.schemas import RunStatus, StageStatus
from app.automation.stage0_preflight import (
    MarketPhase,
    PreflightOutcome,
    SessionContext,
    ValidationStatus,
    evaluate_stage0_preflight,
    infer_stage0_session_context,
)
from app.automation import stage0_runner
from app.config import settings
from app.main import app


ROOT = Path(__file__).resolve().parents[1]
SOP_SOURCE = ROOT / "docs" / "sop" / "v6.0"
SESSION = SessionContext(
    trading_date=date(2026, 11, 16),
    previous_trading_date=date(2026, 11, 13),
    market_phase=MarketPhase.INTRADAY,
)
EVALUATED_AT = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
LIVE_TIMESTAMP = "2026-11-16T04:30:00+00:00"
PREVIOUS_TIMESTAMP = "2026-11-13T10:00:00+05:30"


def _candle(timestamp, value=100, volume=0):
    return {
        "open": value,
        "high": value + 2,
        "low": value - 2,
        "close": value + 1,
        "volume": volume,
        "timestamp": timestamp,
    }


def _market_data(value):
    return {
        "ltp": value + 1,
        "previous_close": value,
        "open": value,
        "high": value + 3,
        "low": value - 1,
        "market_timestamp": LIVE_TIMESTAMP,
        "daily_candles": [_candle(PREVIOUS_TIMESTAMP, value)],
        "fifteen_minute_candles": [
            _candle("2026-11-16T09:15:00+05:30", value),
            _candle("2026-11-16T09:30:00+05:30", value + 1),
        ],
    }


def _acquisition():
    return {
        "schema_version": "mobile_raw_v2",
        "execution": {
            "execution_id": "synthetic-stage0",
            "timestamp": LIVE_TIMESTAMP,
            "timezone": "Asia/Kolkata",
        },
        "stage": 0,
        "status": "SUCCESS",
        "raw_inputs": {
            "nifty": {
                "status": "AVAILABLE",
                "source_timestamp": PREVIOUS_TIMESTAMP,
                "data": _market_data(100),
            },
            "banknifty": {
                "status": "AVAILABLE",
                "source_timestamp": PREVIOUS_TIMESTAMP,
                "data": _market_data(200),
            },
            "finnifty": {
                "status": "AVAILABLE",
                "source_timestamp": LIVE_TIMESTAMP,
                "data": {
                    "ltp": 300,
                    "previous_close": 299,
                    "open": 299,
                    "high": 302,
                    "low": 298,
                    "timestamp": LIVE_TIMESTAMP,
                    "market_timestamp_origin": "EXCHANGE",
                },
            },
            "india_vix": {
                "status": "AVAILABLE",
                "source_timestamp": LIVE_TIMESTAMP,
                "data": {
                    "current": 14.0,
                    "previous_close": 13.5,
                    "open": 13.5,
                    "high": 14.2,
                    "low": 13.2,
                    "change": 0.5,
                    "change_percent": 3.7,
                    "timestamp": LIVE_TIMESTAMP,
                },
            },
            "breadth": {
                "status": "AVAILABLE",
                "source_timestamp": LIVE_TIMESTAMP,
                "data": {
                    "nifty": {
                        "advances": 30,
                        "declines": 20,
                        "unchanged": 0,
                        "timestamp": LIVE_TIMESTAMP,
                    }
                },
            },
            "sectors": {
                "status": "AVAILABLE",
                "source_timestamp": LIVE_TIMESTAMP,
                "data": {
                    "observations": [
                        {
                            "symbol": symbol,
                            "ltp": 100,
                            "previous_close": 99,
                            "change_percent": 1.0,
                            "timestamp": LIVE_TIMESTAMP,
                        } for symbol in SECTOR_SYMBOLS
                    ]
                },
            },
        },
        "audit": {"source_errors": {}, "source_diagnostics": []},
    }


def _report(acquisition=None, session=SESSION):
    return evaluate_stage0_preflight(
        "NX-20261116-001",
        acquisition if acquisition is not None else _acquisition(),
        session=session,
        evaluation_time=EVALUATED_AT,
    )


def test_session_context_is_inferred_from_matching_exchange_and_candle_dates():
    inferred = infer_stage0_session_context(
        _acquisition(),
        evaluation_time=EVALUATED_AT,
    )

    assert inferred == SESSION


def test_session_context_is_not_inferred_when_index_sessions_disagree():
    acquisition = _acquisition()
    acquisition["raw_inputs"]["banknifty"]["data"]["daily_candles"] = [
        _candle("2026-11-12T10:00:00+05:30")
    ]

    assert (
        infer_stage0_session_context(
            acquisition,
            evaluation_time=EVALUATED_AT,
        )
        is None
    )


def _remove_path(payload, path):
    parts = path.split(".")
    current = payload
    for part in parts[:-1]:
        current = current[part]
    current.pop(parts[-1], None)


def test_synthetic_acquisition_maps_inputs_and_defers_candle_interpretation_to_reasoning():
    report = _report()
    inputs = {item.label: item for item in report.inputs}

    assert len(inputs) == len(report.inputs)
    assert inputs["Nifty Spot"].expected_json_path == "raw_inputs.nifty.data.ltp"
    assert inputs["Nifty Current"].expected_json_path == inputs["Nifty Spot"].expected_json_path
    assert inputs["BankNifty Spot"].expected_json_path == "raw_inputs.banknifty.data.ltp"
    assert inputs["Nifty Daily structure"].status == ValidationStatus.PRESENT
    assert inputs["Nifty 15-minute structure"].status == ValidationStatus.PRESENT
    assert inputs["BankNifty Daily structure"].status == ValidationStatus.PRESENT
    assert inputs["BankNifty 15-minute structure"].status == ValidationStatus.PRESENT
    unsupported = {"Opening gap", "Opening-range behaviour", "Intraday price acceptance"}
    assert all(
        item.status == ValidationStatus.PRESENT
        for item in report.inputs
        if item.mandatory and item.label not in unsupported
    )
    assert all(
        item.actual_value is not None or item.safe_summary is not None
        for item in report.inputs
    )
    assert inputs["Opening gap"].status == ValidationStatus.MISSING
    assert inputs["Opening-range behaviour"].status == ValidationStatus.MISSING
    assert inputs["Intraday price acceptance"].status == ValidationStatus.MISSING
    assert all(
        not inputs[label].blocks_reasoning
        for label in (
            "Opening gap",
            "Opening-range behaviour",
            "Intraday price acceptance",
        )
    )
    assert report.outcome == PreflightOutcome.READY_FOR_REASONING
    assert report.reasoning_allowed


@pytest.mark.parametrize(
    "label,path",
    [
        ("Nifty Spot", "raw_inputs.nifty.data.ltp"),
        ("Nifty Current", "raw_inputs.nifty.data.ltp"),
        ("Nifty Previous close", "raw_inputs.nifty.data.previous_close"),
        ("Nifty Open", "raw_inputs.nifty.data.open"),
        ("Nifty High", "raw_inputs.nifty.data.high"),
        ("Nifty Low", "raw_inputs.nifty.data.low"),
        ("Nifty 15-minute structure", "raw_inputs.nifty.data.fifteen_minute_candles"),
        ("Nifty Daily structure", "raw_inputs.nifty.data.daily_candles"),
        ("BankNifty Spot", "raw_inputs.banknifty.data.ltp"),
        ("BankNifty Previous close", "raw_inputs.banknifty.data.previous_close"),
        ("BankNifty Open", "raw_inputs.banknifty.data.open"),
        ("BankNifty High", "raw_inputs.banknifty.data.high"),
        ("BankNifty Low", "raw_inputs.banknifty.data.low"),
        ("BankNifty 15-minute structure", "raw_inputs.banknifty.data.fifteen_minute_candles"),
        ("BankNifty Daily structure", "raw_inputs.banknifty.data.daily_candles"),
        ("FinNifty", "raw_inputs.finnifty.data.ltp"),
        ("India VIX", "raw_inputs.india_vix.data.current"),
        ("Nifty Advance/Decline", "raw_inputs.breadth.data.nifty.advances"),
        ("Sector participation", "raw_inputs.sectors.data.observations"),
    ],
)
def test_each_mapped_mandatory_input_is_independently_blocking(label, path):
    payload = _acquisition()
    if label == "Sector participation":
        payload["raw_inputs"]["sectors"]["data"]["observations"].pop()
    else:
        _remove_path(payload, path)

    report = _report(payload)
    item = next(candidate for candidate in report.inputs if candidate.label == label)

    assert item.status in {ValidationStatus.MISSING, ValidationStatus.INVALID}
    assert item.blocks_reasoning
    assert any(label in reason for reason in report.blocking_reasons)


@pytest.mark.parametrize(
    "path,value,status",
    [
        ("raw_inputs.nifty.data.ltp", None, ValidationStatus.MISSING),
        ("raw_inputs.nifty.data.ltp", float("nan"), ValidationStatus.INVALID),
        ("raw_inputs.nifty.data.ltp", float("inf"), ValidationStatus.INVALID),
        ("raw_inputs.nifty.data.ltp", "100", ValidationStatus.INVALID),
        ("raw_inputs.nifty.data.ltp", True, ValidationStatus.INVALID),
        ("raw_inputs.breadth.data.nifty.advances", "30", ValidationStatus.INVALID),
    ],
)
def test_numeric_values_are_strictly_validated(path, value, status):
    payload = _acquisition()
    parts = path.split(".")
    target = payload
    for part in parts[:-1]:
        target = target[part]
    target[parts[-1]] = value

    report = _report(payload)
    label = "Nifty Advance/Decline" if "breadth" in path else None
    if label is None:
        item = next(
            candidate
            for candidate in report.inputs
            if candidate.expected_json_path == path
        )
    else:
        item = next(candidate for candidate in report.inputs if candidate.label == label)
    assert item.status == status


def test_valid_nifty_and_banknifty_quotes_are_present():
    report = _report()
    by_label = {item.label: item for item in report.inputs}

    for label in (
        "Nifty Spot",
        "Nifty Open",
        "Nifty High",
        "Nifty Low",
        "Nifty Current",
        "BankNifty Spot",
        "BankNifty Open",
        "BankNifty High",
        "BankNifty Low",
        "BankNifty Current",
    ):
        assert by_label[label].status == ValidationStatus.PRESENT


@pytest.mark.parametrize(
    "index,label_prefix,field,value",
    [
        ("nifty", "Nifty", "high", 99),
        ("nifty", "Nifty", "low", 101),
        ("nifty", "Nifty", "ltp", 104),
        ("nifty", "Nifty", "ltp", 98),
        ("banknifty", "BankNifty", "high", 199),
        ("banknifty", "BankNifty", "low", 201),
        ("banknifty", "BankNifty", "ltp", 204),
        ("banknifty", "BankNifty", "ltp", 198),
    ],
)
def test_inconsistent_index_quote_is_invalid(index, label_prefix, field, value):
    payload = _acquisition()
    payload["raw_inputs"][index]["data"][field] = value

    report = _report(payload)
    target_label = {
        "open": f"{label_prefix} Open",
        "high": f"{label_prefix} High",
        "low": f"{label_prefix} Low",
        "ltp": f"{label_prefix} Spot",
    }[field]

    assert next(item for item in report.inputs if item.label == target_label).status == ValidationStatus.INVALID


@pytest.mark.parametrize(
    "index,label_prefix,field,value,expected",
    [
        ("nifty", "Nifty", "ltp", None, ValidationStatus.MISSING),
        ("nifty", "Nifty", "ltp", float("nan"), ValidationStatus.INVALID),
        ("nifty", "Nifty", "ltp", float("inf"), ValidationStatus.INVALID),
        ("nifty", "Nifty", "ltp", 0, ValidationStatus.INVALID),
        ("nifty", "Nifty", "ltp", -1, ValidationStatus.INVALID),
        ("nifty", "Nifty", "ltp", "101", ValidationStatus.INVALID),
        ("nifty", "Nifty", "open", None, ValidationStatus.MISSING),
        ("nifty", "Nifty", "high", float("nan"), ValidationStatus.INVALID),
        ("nifty", "Nifty", "low", float("-inf"), ValidationStatus.INVALID),
        ("banknifty", "BankNifty", "ltp", 0, ValidationStatus.INVALID),
        ("banknifty", "BankNifty", "open", -1, ValidationStatus.INVALID),
        ("banknifty", "BankNifty", "high", "203", ValidationStatus.INVALID),
    ],
)
def test_quote_components_require_positive_finite_numbers(index, label_prefix, field, value, expected):
    payload = _acquisition()
    payload["raw_inputs"][index]["data"][field] = value
    labels = {
        "ltp": f"{label_prefix} Spot",
        "open": f"{label_prefix} Open",
        "high": f"{label_prefix} High",
        "low": f"{label_prefix} Low",
    }

    report = _report(payload)

    assert next(item for item in report.inputs if item.label == labels[field]).status == expected


def test_non_finite_values_have_json_safe_diagnostics():
    payload = _acquisition()
    payload["raw_inputs"]["nifty"]["data"]["ltp"] = float("nan")

    report = _report(payload)
    encoded = json.dumps(report.model_dump(mode="json"), allow_nan=False)

    assert "non-finite numeric value: NaN" in encoded


@pytest.mark.parametrize(
    "candles,expected_status",
    [
        ([], ValidationStatus.MISSING),
        ([{**_candle("2026-11-16T09:15:00+05:30"), "timestamp": None}], ValidationStatus.MISSING),
        ([{**_candle("2026-11-16T09:15:00+05:30"), "timestamp": "not-a-time"}], ValidationStatus.INVALID),
        ([{**_candle("2026-11-16T09:15:00+05:30"), "open": "100"}], ValidationStatus.INVALID),
    ],
)
def test_candle_arrays_require_nonempty_typed_ohlc_and_timestamps(candles, expected_status):
    payload = _acquisition()
    payload["raw_inputs"]["nifty"]["data"]["fifteen_minute_candles"] = candles

    report = _report(payload)

    assert next(
        item for item in report.inputs if item.label == "Nifty 15-minute structure"
    ).status == expected_status


def test_zero_candle_volume_is_not_valid_volume_confirmation():
    report = _report()
    volume_inputs = [item for item in report.inputs if "volume confirmation" in item.label]

    assert len(volume_inputs) == 4
    assert all(item.status == ValidationStatus.INVALID for item in volume_inputs)
    assert all(not item.blocks_reasoning for item in volume_inputs)


def test_stale_data_previous_session_context_and_missing_calendar_fail_closed():
    payload = _acquisition()
    payload["raw_inputs"]["nifty"]["data"]["market_timestamp"] = PREVIOUS_TIMESTAMP

    report = _report(payload)
    nifty_spot = next(item for item in report.inputs if item.label == "Nifty Spot")
    nifty_daily = next(item for item in report.inputs if item.label == "Nifty Daily structure")
    no_calendar_report = _report(session=None)
    no_calendar_spot = next(
        item for item in no_calendar_report.inputs if item.label == "Nifty Spot"
    )

    assert nifty_spot.status == ValidationStatus.STALE
    assert nifty_daily.status == ValidationStatus.PRESENT
    assert no_calendar_spot.status == ValidationStatus.STALE
    assert no_calendar_report.outcome == PreflightOutcome.DATA_INSUFFICIENT


def test_previous_session_intraday_candles_are_never_current_session_structure():
    payload = _acquisition()
    payload["raw_inputs"]["nifty"]["data"]["fifteen_minute_candles"] = [
        _candle(PREVIOUS_TIMESTAMP)
    ]

    report = _report(payload)
    inputs = {item.label: item for item in report.inputs}

    assert inputs["Nifty Daily structure"].status == ValidationStatus.PRESENT
    assert inputs["Nifty 15-minute structure"].status == ValidationStatus.STALE


@pytest.mark.parametrize(
    "timestamp,expected",
    [
        (None, ValidationStatus.MISSING),
        ("not-a-time", ValidationStatus.INVALID),
    ],
)
def test_live_source_timestamp_missing_and_invalid_are_distinguished(timestamp, expected):
    payload = _acquisition()
    payload["raw_inputs"]["nifty"]["data"]["market_timestamp"] = timestamp

    report = _report(payload)

    assert next(item for item in report.inputs if item.label == "Nifty Spot").status == expected


def test_finnifty_locally_generated_timestamp_is_not_accepted_as_fresh():
    payload = _acquisition()
    payload["raw_inputs"]["finnifty"]["data"]["market_timestamp_origin"] = "LOCAL_ACQUISITION"

    report = _report(payload)

    fin_nifty = next(item for item in report.inputs if item.label == "FinNifty")
    assert fin_nifty.status == ValidationStatus.MISSING
    assert fin_nifty.source_timestamp is None


@pytest.mark.parametrize(
    "source_timestamp,expected",
    [
        ("2026-11-16T04:30:00+00:00", "2026-11-16T04:30:00+00:00"),
        ("2026-11-16T04:30:00", None),
        ("invalid-source-time", None),
        (None, None),
    ],
)
def test_kite_quote_only_exports_verified_source_timestamps(source_timestamp, expected):
    class FakeKiteClient:
        def ltp(self, key):
            payload = {"last_price": 123.0}
            if source_timestamp is not None:
                payload["exchange_timestamp"] = source_timestamp
            return {key: payload}

    provider = ZerodhaMarketDataProvider(FakeKiteClient())
    provider.instrument_master = [
        {
            "tradingsymbol": "NIFTY 50",
            "exchange": "NSE",
            "segment": "INDICES",
            "instrument_type": "INDEX",
            "instrument_token": 123,
        }
    ]

    quote = provider.get_quote("NIFTY 50")

    assert quote["source_timestamp"] == expected
    assert quote["timestamp"] != expected


def test_stage0_local_finnifty_acquisition_time_is_not_source_time():
    provider = SimpleNamespace(
        get_quote=lambda symbol: {
            "last_price": 300,
            "previous_close": 299,
            "open": 299,
            "high": 302,
            "low": 298,
            "timestamp": LIVE_TIMESTAMP,
            "source_timestamp": None,
        },
        get_historical_candles=lambda *args: [],
    )
    nse = SimpleNamespace(get_all_indices=lambda: {"data": [], "timestamp": LIVE_TIMESTAMP})

    result = Stage0Acquisition(provider, nse).acquire()
    finnifty = result["raw_inputs"]["finnifty"]

    assert finnifty["data"]["timestamp"] == LIVE_TIMESTAMP
    assert finnifty["data"]["market_timestamp_origin"] == "LOCAL_ACQUISITION"
    assert finnifty["data"]["source_timestamp"] is None
    assert finnifty["acquired_at"] is not None
    assert finnifty["source_timestamp"] is None
    assert finnifty["source_timestamp_status"] == "UNAVAILABLE"


def test_stage0_preserves_verified_finnifty_source_timestamp_separately():
    provider = SimpleNamespace(
        get_quote=lambda symbol: {
            "last_price": 300,
            "previous_close": 299,
            "open": 299,
            "high": 302,
            "low": 298,
            "timestamp": LIVE_TIMESTAMP,
            "source_timestamp": LIVE_TIMESTAMP,
        },
        get_historical_candles=lambda *args: [],
    )
    nse = SimpleNamespace(get_all_indices=lambda: {"data": [], "timestamp": LIVE_TIMESTAMP})

    result = Stage0Acquisition(provider, nse).acquire()
    finnifty = result["raw_inputs"]["finnifty"]

    assert finnifty["data"]["timestamp"] == LIVE_TIMESTAMP
    assert finnifty["data"]["source_timestamp"] == LIVE_TIMESTAMP
    assert finnifty["source_timestamp"] == LIVE_TIMESTAMP
    assert finnifty["data"]["market_timestamp_origin"] == "LOCAL_ACQUISITION"


def test_opening_range_and_acceptance_require_model_assessment():
    report = _report()
    by_label = {item.label: item for item in report.inputs}

    assert by_label["Opening-range behaviour"].expected_json_path is None
    assert by_label["Intraday price acceptance"].expected_json_path is None
    assert by_label["Intraday price acceptance"].status == ValidationStatus.MISSING
    assert not by_label["Intraday price acceptance"].blocks_reasoning
    assert "supplied candles" in by_label["Intraday price acceptance"].reason


def test_source_exception_is_technical_but_unavailable_record_is_data_insufficient():
    exceptional = _acquisition()
    exceptional["status"] = "ERROR"
    exceptional["audit"]["source_diagnostics"] = [
        {
            "source": "nifty.quote",
            "classification": "SOURCE_EXCEPTION",
            "code": "provider_call_failed",
            "exception_type": "TimeoutError",
        }
    ]
    unavailable = _acquisition()
    unavailable["status"] = "ERROR"
    unavailable["audit"]["source_diagnostics"] = [
        {
            "source": "finnifty.index_data",
            "classification": "UNAVAILABLE",
            "code": "index_record_unavailable",
        }
    ]

    technical_report = _report(exceptional)
    unavailable_report = _report(unavailable)

    assert technical_report.outcome == PreflightOutcome.TECHNICAL_FAILED
    assert technical_report.technical_errors[0].code == "provider_call_failed"
    assert unavailable_report.outcome == PreflightOutcome.DATA_INSUFFICIENT


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value.update(schema_version="other"),
        lambda value: value.update(stage=1),
        lambda value: value.update(status="UNKNOWN"),
        lambda value: value.update(raw_inputs=[]),
        lambda value: value.pop("execution"),
    ],
)
def test_unusable_top_level_acquisition_is_technical_failure(mutation):
    payload = _acquisition()
    mutation(payload)

    report = _report(payload)

    assert report.outcome == PreflightOutcome.TECHNICAL_FAILED
    assert not report.reasoning_allowed


def test_missing_breadth_and_sector_records_block_reasoning():
    payload = _acquisition()
    payload["raw_inputs"]["breadth"]["data"]["nifty"] = None
    payload["raw_inputs"]["breadth"]["status"] = "UNAVAILABLE"
    payload["raw_inputs"]["sectors"]["data"]["observations"] = []
    payload["raw_inputs"]["sectors"]["status"] = "UNAVAILABLE"
    payload["status"] = "ERROR"
    payload["audit"]["source_diagnostics"] = [
        {
            "source": "breadth.dataset",
            "classification": "UNAVAILABLE",
            "code": "dataset_unavailable",
        },
        {
            "source": "sectors.dataset",
            "classification": "UNAVAILABLE",
            "code": "dataset_unavailable",
        },
    ]

    report = _report(payload)
    by_label = {item.label: item for item in report.inputs}

    assert by_label["Nifty Advance/Decline"].status == ValidationStatus.MISSING
    assert by_label["Sector participation"].status == ValidationStatus.MISSING
    assert report.outcome == PreflightOutcome.DATA_INSUFFICIENT


def _write_sop(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for filename in (
        "Nexus_Institutional_Equity_Trading_Desk_SOP_v6.0.pdf",
        "sop.yaml",
        "SHA256.txt",
    ):
        shutil.copyfile(SOP_SOURCE / filename, directory / filename)
    return directory


def _manager(tmp_path):
    manager = RunManager(
        tmp_path / "runs",
        sop_directory=_write_sop(tmp_path / "sop"),
        clock=lambda: EVALUATED_AT,
    )
    return manager, manager.create_run()


class _FakeProvider:
    def __init__(self, client):
        self.client = client

    def refresh_instruments(self):
        return []


class _FakeAuth:
    def create_kite_client(self, *, verify_profile=False):
        assert verify_profile is True
        return object()


def test_data_insufficient_run_persists_immutable_artifacts_and_skips_later_stages(
    tmp_path, monkeypatch
):
    manager, run = _manager(tmp_path)
    acquisition = _acquisition()
    acquisition["raw_inputs"]["finnifty"]["data"] = None
    acquisition["raw_inputs"]["finnifty"]["status"] = "UNAVAILABLE"
    acquisition["status"] = "ERROR"
    acquisition["audit"]["source_diagnostics"] = [
        {
            "source": "finnifty.dataset",
            "classification": "UNAVAILABLE",
            "code": "dataset_unavailable",
        }
    ]
    monkeypatch.setattr(stage0_runner, "ZerodhaMarketDataProvider", _FakeProvider)
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda provider: SimpleNamespace(acquire=lambda: acquisition),
    )

    report = stage0_runner.run_stage0_preflight(manager, run.run_id, _FakeAuth())
    updated = manager.get_run(run.run_id)
    run_directory = manager.get_run_directory(run.run_id)

    assert report.outcome == PreflightOutcome.DATA_INSUFFICIENT
    assert updated.status == RunStatus.NO_TRADE
    assert updated.stage_status.STAGE_0 == StageStatus.COMPLETED
    assert updated.stage_status.STAGE_1 == StageStatus.SKIPPED
    assert updated.stage_status.STAGE_2 == StageStatus.SKIPPED
    assert json.loads((run_directory / "Stage_0/acquisition.json").read_text())["status"] == "ERROR"
    assert json.loads((run_directory / "Stage_0/preflight.json").read_text())["outcome"] == "DATA_INSUFFICIENT"
    decision = json.loads((run_directory / "Stage_0/decision.json").read_text())
    assert decision["reasoning_performed"] is False
    assert decision["stage1_direction"] == "NOT_EVALUATED"
    with pytest.raises(ArtifactExistsError, match="already exists"):
        manager.write_json_artifact(run.run_id, "Stage_0/preflight.json", {})


def test_inconsistent_quote_is_preserved_in_raw_acquisition_artifact(tmp_path, monkeypatch):
    manager, run = _manager(tmp_path)
    acquisition = _acquisition()
    acquisition["raw_inputs"]["nifty"]["data"]["high"] = 99
    monkeypatch.setattr(stage0_runner, "ZerodhaMarketDataProvider", _FakeProvider)
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda provider: SimpleNamespace(acquire=lambda: acquisition),
    )

    report = stage0_runner.run_stage0_preflight(manager, run.run_id, _FakeAuth())
    raw = json.loads(
        (manager.get_run_directory(run.run_id) / "Stage_0/acquisition.json").read_text()
    )

    assert report.outcome == PreflightOutcome.DATA_INSUFFICIENT
    assert raw["raw_inputs"]["nifty"]["data"]["high"] == 99
    assert raw["raw_inputs"]["nifty"]["data"]["open"] == 100


def test_technical_acquisition_failure_preserves_diagnostics_and_fails_run(
    tmp_path, monkeypatch
):
    manager, run = _manager(tmp_path)
    acquisition = _acquisition()
    acquisition["status"] = "ERROR"
    acquisition["audit"]["source_diagnostics"] = [
        {
            "source": "nifty.fifteen_minute_candles",
            "classification": "SOURCE_EXCEPTION",
            "code": "provider_call_failed",
            "exception_type": "TimeoutError",
        }
    ]
    monkeypatch.setattr(stage0_runner, "ZerodhaMarketDataProvider", _FakeProvider)
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda provider: SimpleNamespace(acquire=lambda: acquisition),
    )

    report = stage0_runner.run_stage0_preflight(manager, run.run_id, _FakeAuth())
    run_directory = manager.get_run_directory(run.run_id)
    failure = json.loads((run_directory / "Stage_0/failure.json").read_text())

    assert report.outcome == PreflightOutcome.TECHNICAL_FAILED
    assert manager.get_run(run.run_id).status == RunStatus.FAILED
    assert manager.get_run(run.run_id).stage_status.STAGE_0 == StageStatus.FAILED
    assert (run_directory / "Stage_0/acquisition.json").is_file()
    assert (run_directory / "Stage_0/preflight.json").is_file()
    assert not (run_directory / "Stage_0/decision.json").exists()
    assert failure["code"] == "provider_call_failed"
    assert failure["exception_type"] is None


def test_authentication_failure_fails_run_without_raw_error_details(tmp_path, monkeypatch):
    manager, run = _manager(tmp_path)

    class ExpiredAuth:
        def create_kite_client(self, *, verify_profile=False):
            raise KiteAuthenticationError("expired token value must not be persisted")

    report = stage0_runner.run_stage0_preflight(manager, run.run_id, ExpiredAuth())
    failure = json.loads(
        (manager.get_run_directory(run.run_id) / "Stage_0/failure.json").read_text()
    )

    assert report.outcome == PreflightOutcome.TECHNICAL_FAILED
    assert manager.get_run(run.run_id).status == RunStatus.FAILED
    assert failure["code"] == "kite_authentication_failed"
    assert "expired token value" not in json.dumps(failure)


def test_preflight_route_runs_only_for_private_clients_and_uses_run_manager(
    tmp_path, monkeypatch
):
    test_settings = replace(
        settings,
        analysis_runs_path=tmp_path / "api-runs",
        kite_api_key="",
        kite_api_secret="",
        kite_access_token="",
    )
    monkeypatch.setattr("app.main.settings", test_settings)
    monkeypatch.setattr(stage0_runner, "ZerodhaMarketDataProvider", _FakeProvider)
    acquisition = _acquisition()
    acquisition["raw_inputs"]["finnifty"]["data"] = None
    acquisition["raw_inputs"]["finnifty"]["status"] = "UNAVAILABLE"
    acquisition["status"] = "ERROR"
    acquisition["audit"]["source_diagnostics"] = [
        {
            "source": "finnifty.dataset",
            "classification": "UNAVAILABLE",
            "code": "dataset_unavailable",
        }
    ]
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda provider: SimpleNamespace(acquire=lambda: acquisition),
    )

    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        app.state.kite_auth = _FakeAuth()
        app.state.stage0_session_context = SESSION
        run_id = client.post("/automation/runs").json()["run_id"]

        response = client.post(f"/automation/runs/{run_id}/stage0/preflight")
        status_response = client.get(f"/automation/runs/{run_id}")

    assert response.status_code == 200
    assert response.json()["preflight"]["outcome"] == "DATA_INSUFFICIENT"
    assert status_response.status_code == 200


def test_preflight_route_rejects_non_private_clients():
    with TestClient(app, client=("8.8.8.8", 12345)) as client:
        response = client.post(
            "/automation/runs/NX-20261116-001/stage0/preflight"
        )

    assert response.status_code == 403


def test_concurrent_or_duplicate_preflight_is_rejected(tmp_path, monkeypatch):
    manager, run = _manager(tmp_path)
    started = threading.Event()
    release = threading.Event()

    class BlockingAcquisition:
        def __init__(self, provider):
            pass

        def acquire(self):
            started.set()
            release.wait(timeout=3)
            return _acquisition()

    monkeypatch.setattr(stage0_runner, "ZerodhaMarketDataProvider", _FakeProvider)
    monkeypatch.setattr(stage0_runner, "Stage0Acquisition", BlockingAcquisition)
    with ThreadPoolExecutor(max_workers=2) as executor:
        active = executor.submit(
            stage0_runner.run_stage0_preflight,
            manager,
            run.run_id,
            _FakeAuth(),
        )
        assert started.wait(timeout=2)
        with pytest.raises(RunLockError):
            stage0_runner.run_stage0_preflight(manager, run.run_id, _FakeAuth())
        release.set()
        active.result(timeout=5)

    with pytest.raises(ValueError, match="run once"):
        stage0_runner.run_stage0_preflight(manager, run.run_id, _FakeAuth())


def test_existing_stage0_acquisition_keeps_contract_and_adds_diagnostics():
    provider = SimpleNamespace(
        get_quote=lambda symbol: None,
        get_historical_candles=lambda *args: [],
    )
    nse = SimpleNamespace(get_all_indices=lambda: {"data": [], "timestamp": LIVE_TIMESTAMP})

    result = Stage0Acquisition(provider, nse).acquire()

    assert result["schema_version"] == "mobile_raw_v2"
    assert result["stage"] == 0
    assert {"execution", "raw_inputs", "audit", "status"} <= set(result)
    assert "source_errors" in result["audit"]
    assert any(
        item["classification"] == "UNAVAILABLE"
        for item in result["audit"]["source_diagnostics"]
    )


def test_stage0_candle_timestamps_are_json_safe():
    timestamp = datetime(2026, 11, 16, 9, 15, tzinfo=timezone.utc)
    naive_timestamp = datetime(2026, 11, 16, 9, 30)
    provider = SimpleNamespace(
        get_quote=lambda symbol: None,
        get_historical_candles=lambda *args: [
            {
                "open": 100,
                "high": 102,
                "low": 99,
                "close": 101,
                "volume": 0,
                "timestamp": timestamp,
            },
            {
                "open": 101,
                "high": 103,
                "low": 100,
                "close": 102,
                "volume": 0,
                "timestamp": naive_timestamp,
            },
        ],
    )
    nse = SimpleNamespace(get_all_indices=lambda: {"data": [], "timestamp": LIVE_TIMESTAMP})

    result = Stage0Acquisition(provider, nse).acquire()

    assert (
        result["raw_inputs"]["nifty"]["data"]["daily_candles"][0]["timestamp"]
        == timestamp.isoformat()
    )
    assert (
        result["raw_inputs"]["nifty"]["data"]["daily_candles"][1]["timestamp"]
        == "2026-11-16T09:30:00+05:30"
    )
    json.dumps(result, allow_nan=False)


def test_throwing_nse_client_reports_sanitized_source_exception_without_missing_records(
    monkeypatch,
):
    secret = "nse-credential-marker"
    monkeypatch.setattr(
        "app.security.settings",
        replace(settings, kite_api_secret=secret),
    )

    class ThrowingNseClient:
        def get_all_indices(self):
            raise TimeoutError(f"simulated NSE retrieval timeout: {secret}")

    result = Stage0Acquisition(None, ThrowingNseClient()).acquire()
    diagnostics = result["audit"]["source_diagnostics"]

    assert result["status"] == "ERROR"
    assert result["audit"]["source_errors"]["nse.indices"] == (
        "simulated NSE retrieval timeout: [REDACTED]"
    )
    assert diagnostics == [
        {
            "source": "nse.indices",
            "classification": "SOURCE_EXCEPTION",
            "code": "provider_call_failed",
            "exception_type": "TimeoutError",
            "message": "simulated NSE retrieval timeout: [REDACTED]",
        }
    ]
    assert secret not in json.dumps(diagnostics)
    assert _report(result).outcome == PreflightOutcome.TECHNICAL_FAILED


@pytest.mark.parametrize(
    "nse_response",
    [
        {},
        {"data": None},
        {"data": "credential-marker"},
        ["credential-marker"],
        None,
    ],
)
def test_malformed_nse_response_envelopes_fail_preflight_without_leaking_payload(
    nse_response,
):
    nse = SimpleNamespace(get_all_indices=lambda: nse_response)

    acquisition = Stage0Acquisition(None, nse).acquire()
    report = _report(acquisition)
    diagnostic = next(
        item
        for item in acquisition["audit"]["source_diagnostics"]
        if item["source"] == "nse.indices"
    )

    assert acquisition["status"] == "ERROR"
    assert diagnostic["classification"] == "SOURCE_EXCEPTION"
    assert diagnostic["code"] == "invalid_response_envelope"
    assert diagnostic["message"] == (
        "NSE response must be an object containing a list-valued data field."
    )
    assert "credential-marker" not in json.dumps(diagnostic)
    assert report.outcome == PreflightOutcome.TECHNICAL_FAILED
    assert report.technical_errors[0].code == "invalid_response_envelope"


@pytest.mark.parametrize(
    "nse_response,outcome,run_status",
    [
        (
            {"data": None},
            PreflightOutcome.TECHNICAL_FAILED,
            RunStatus.FAILED,
        ),
        (
            {"data": []},
            PreflightOutcome.DATA_INSUFFICIENT,
            RunStatus.NO_TRADE,
        ),
    ],
)
def test_malformed_and_empty_nse_responses_do_not_invoke_openai(
    tmp_path, monkeypatch, nse_response, outcome, run_status
):
    manager, run = _manager(tmp_path)
    openai_calls = []
    monkeypatch.setattr(
        stage0_runner,
        "OpenAI",
        lambda *args, **kwargs: openai_calls.append((args, kwargs)),
        raising=False,
    )
    monkeypatch.setattr(stage0_runner, "ZerodhaMarketDataProvider", _FakeProvider)
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda provider: Stage0Acquisition(
            None,
            SimpleNamespace(get_all_indices=lambda: nse_response),
        ),
    )

    report = stage0_runner.run_stage0_preflight(manager, run.run_id, _FakeAuth())

    assert report.outcome == outcome
    assert manager.get_run(run.run_id).status == run_status
    assert openai_calls == []


def test_valid_nse_response_with_expected_records_has_no_unavailable_index_diagnostics():
    records = []
    for symbol in SECTOR_SYMBOLS:
        nse_symbol = "NIFTY FINANCIAL SERVICES" if symbol == "NIFTY FIN SERVICE" else symbol
        records.append(
            {
                "index": nse_symbol,
                "indexSymbol": nse_symbol,
                "last": 100.0,
                "previousClose": 99.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "advances": 5,
                "declines": 4,
                "unchanged": 1,
                "variation": 1.0,
                "percentChange": 1.0,
                "timestamp": LIVE_TIMESTAMP,
            }
        )
    records.append(
        {
            "index": "INDIA VIX",
            "indexSymbol": "INDIA VIX",
            "last": 14.0,
            "previousClose": 13.0,
            "open": 13.0,
            "high": 15.0,
            "low": 12.0,
            "variation": 1.0,
            "percentChange": 7.69,
            "timestamp": LIVE_TIMESTAMP,
        }
    )
    nse = SimpleNamespace(
        get_all_indices=lambda: {"data": records, "timestamp": LIVE_TIMESTAMP}
    )

    result = Stage0Acquisition(None, nse).acquire()

    assert not any(
        source in result["audit"]["source_errors"]
        for source in ("nifty.index_data", "banknifty.index_data", "finnifty.index_data")
    )
    assert not any(
        item["source"] == "nse.indices"
        or item["code"] == "index_record_unavailable"
        for item in result["audit"]["source_diagnostics"]
    )
    assert result["raw_inputs"]["nifty"]["data"]["ltp"] == 100.0
    assert result["raw_inputs"]["banknifty"]["data"]["ltp"] == 100.0
    assert result["raw_inputs"]["india_vix"]["data"]["current"] == 14.0
    assert len(result["raw_inputs"]["sectors"]["data"]["observations"]) == len(SECTOR_SYMBOLS)


def test_successful_nse_response_reports_only_the_genuinely_missing_index():
    records = []
    for symbol in SECTOR_SYMBOLS:
        if symbol == "NIFTY 50":
            continue
        nse_symbol = "NIFTY FINANCIAL SERVICES" if symbol == "NIFTY FIN SERVICE" else symbol
        records.append(
            {
                "index": nse_symbol,
                "indexSymbol": nse_symbol,
                "last": 100.0,
                "previousClose": 99.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "advances": 5,
                "declines": 4,
                "unchanged": 1,
                "percentChange": 1.0,
                "timestamp": LIVE_TIMESTAMP,
            }
        )
    records.append(
        {
            "index": "INDIA VIX",
            "indexSymbol": "INDIA VIX",
            "last": 14.0,
            "previousClose": 13.0,
            "open": 13.0,
            "high": 15.0,
            "low": 12.0,
            "variation": 1.0,
            "percentChange": 7.69,
            "timestamp": LIVE_TIMESTAMP,
        }
    )
    nse = SimpleNamespace(
        get_all_indices=lambda: {"data": records, "timestamp": LIVE_TIMESTAMP}
    )

    result = Stage0Acquisition(None, nse).acquire()
    diagnostics = result["audit"]["source_diagnostics"]

    assert result["audit"]["source_errors"]["nifty.index_data"] == "NSE index record unavailable"
    assert not any(key in result["audit"]["source_errors"] for key in ("banknifty.index_data", "finnifty.index_data"))
    assert {
        (item["source"], item["classification"], item["code"])
        for item in diagnostics
    } >= {
        ("nifty.index_data", "UNAVAILABLE", "index_record_unavailable"),
    }
    assert not any(item["source"] == "nse.indices" for item in diagnostics)
