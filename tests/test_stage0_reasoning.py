import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.automation import stage0_reasoning, stage0_runner
from app.automation.run_manager import RunLockError, RunManager
from app.automation.schemas import RunStatus, StageStatus
from app.automation.sop_context import SopContextProvider, Stage
from app.automation.stage0_preflight import (
    evaluate_stage0_preflight,
    InputValidation,
    PreflightOutcome,
    Stage0PreflightReport,
    TechnicalError,
    ValidationStatus,
)
from app.automation.stage0_reasoning import (
    FactorName,
    Stage0EvidenceInsufficient,
    Stage0ReasoningError,
    validate_stage0_output,
)
from app.acquisition.stage0 import SECTOR_SYMBOLS, Stage0Acquisition
from app.config import settings
from app.routes import mobile


ROOT = Path(__file__).resolve().parents[1]
SOP_SOURCE = ROOT / "docs" / "sop" / "v6.0"
SOP_PDF = "Nexus_Institutional_Equity_Trading_Desk_SOP_v6.0.pdf"
RUN_TIME = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)


def _price_sequence():
    starts = datetime(
        2026,
        11,
        16,
        9,
        15,
        tzinfo=timezone(timedelta(hours=5, minutes=30)),
    )
    bars = [
        (100, 103, 99, 102),
        (102, 102.5, 100.5, 101),
        (101, 103.5, 100.5, 102.5),
        (102.5, 105, 102, 104),
        (104, 105, 102, 103),
        (103, 104, 102.5, 104),
        (104, 104, 101.5, 102),
        (102, 102, 99, 100),
    ]
    return [
        {
            "open": opening,
            "high": high,
            "low": low,
            "close": close,
            "timestamp": (starts + timedelta(minutes=15 * index)).isoformat(),
        }
        for index, (opening, high, low, close) in enumerate(bars)
    ]


def _raw_inputs(mode="buyer"):
    advances, declines = (2, 8) if mode in {"seller", "mixed"} else (8, 2)
    vix_open, vix_current = (10, 11) if mode == "seller" else (10, 9)
    if mode == "seller":
        changes = [-1, -1, -1, -1, -1, -1, -1, -1, -1, 1]
    elif mode == "mixed":
        changes = [1, 1, 1, 1, 1, -1, -1, -1, -1, -1]
    else:
        changes = [1, 1, 1, 1, 1, 1, 1, 1, 1, -1]
    observed_at = "2026-11-16T11:15:00+05:30"
    datasets = {
        "nifty": {
            "data": {
                "ltp": 104.0,
                "previous_close": 99.0,
                "open": 100.0,
                "high": 105.0,
                "low": 99.0,
                "market_timestamp": observed_at,
                "fifteen_minute_candles": _price_sequence(),
            }
        },
        "banknifty": {
            "data": {
                "ltp": 200.0,
                "previous_close": 195.0,
                "open": 196.0,
                "high": 201.0,
                "low": 194.0,
                "market_timestamp": observed_at,
            }
        },
        "finnifty": {"data": {"ltp": 100.0}},
        "breadth": {
            "data": {
                "nifty": {
                    "advances": advances,
                    "declines": declines,
                    "unchanged": 1,
                }
            }
        },
        "india_vix": {
            "data": {
                "open": vix_open,
                "current": vix_current,
                "timestamp": observed_at,
            }
        },
        "sectors": {
            "data": {
                "observations": [
                    {"symbol": symbol, "change_percent": change}
                    | {
                        "ltp": 100.0,
                        "previous_close": 99.0,
                        "timestamp": observed_at,
                    }
                    for symbol, change in zip(SECTOR_SYMBOLS, changes)
                ]
            }
        },
    }
    return {
        name: {
            "status": "AVAILABLE",
            "acquired_at": RUN_TIME.isoformat(),
            "source_timestamp": RUN_TIME.isoformat(),
            **dataset,
        }
        for name, dataset in datasets.items()
    }


RAW_INPUTS = _raw_inputs()


def _acquisition(raw_inputs=RAW_INPUTS):
    return {
        "schema_version": "mobile_raw_v2",
        "execution": {
            "execution_id": "test-stage0",
            "timestamp": RUN_TIME.isoformat(),
            "timezone": "Asia/Kolkata",
        },
        "stage": 0,
        "status": "SUCCESS",
        "raw_inputs": raw_inputs,
        "audit": {"source_errors": {}, "source_diagnostics": []},
    }


ACQUISITION = _acquisition()


def _report(run_id: str, outcome: PreflightOutcome) -> Stage0PreflightReport:
    present = outcome == PreflightOutcome.READY_FOR_REASONING
    inputs = [
        InputValidation(
            label="Synthetic required input",
            expected_json_path="raw_inputs.nifty.data.ltp",
            actual_value=RAW_INPUTS["nifty"]["data"]["ltp"] if present else None,
            status=ValidationStatus.PRESENT if present else ValidationStatus.MISSING,
            reason="Synthetic test preflight.",
            mandatory=True,
            blocks_reasoning=True,
        )
    ]
    return Stage0PreflightReport(
        run_id=run_id,
        execution_timestamp=RUN_TIME,
        acquisition_status="SUCCESS" if outcome != PreflightOutcome.TECHNICAL_FAILED else "ERROR",
        inputs=inputs,
        technical_errors=(
            [TechnicalError(code="provider_call_failed", source="nse.indices")]
            if outcome == PreflightOutcome.TECHNICAL_FAILED
            else []
        ),
        reasoning_allowed=present,
        outcome=outcome,
        blocking_reasons=[] if present else ["Synthetic preflight gate."],
    )


def _output_text(
    *,
    buyer_score: int | None = None,
    seller_score: int | None = None,
    market_type: str = "BUYER DAY",
    market_score: int | None = None,
    acceptance: str | None = None,
    status: str | None = None,
    handoff: str | None = None,
    factor_buyer_score: int | None = None,
    factor_seller_score: int | None = None,
    raw_inputs: dict | None = None,
    analysis_date: str = "2026-11-16",
) -> str:
    raw_inputs = raw_inputs or RAW_INPUTS
    up_factors = [
        FactorName.PRICE_OPENING_STRUCTURE,
        FactorName.BREADTH,
        FactorName.VIX_CONFIRMATION,
        FactorName.SECTOR_PARTICIPATION,
    ]
    down_factors = [
        FactorName.PRICE_OPENING_STRUCTURE,
        FactorName.BREADTH,
        FactorName.VIX_CONFIRMATION,
        FactorName.SECTOR_PARTICIPATION,
    ]
    if market_type == "NEUTRAL":
        default_buyer_factors = [FactorName.BREADTH, FactorName.SECTOR_PARTICIPATION]
        default_seller_factors = []
    elif market_type == "CONFLICTED":
        default_buyer_factors = [
            FactorName.PRICE_OPENING_STRUCTURE,
            FactorName.VIX_CONFIRMATION,
            FactorName.SECTOR_PARTICIPATION,
        ]
        default_seller_factors = [
            FactorName.PRICE_OPENING_STRUCTURE,
            FactorName.BREADTH,
            FactorName.SECTOR_PARTICIPATION,
        ]
    elif market_type == "SELLER DAY":
        default_buyer_factors = []
        default_seller_factors = down_factors
    else:
        default_buyer_factors = up_factors
        default_seller_factors = []
    buyer_pass_factors = (
        default_buyer_factors[:factor_buyer_score]
        if factor_buyer_score is not None
        else default_buyer_factors
    )
    seller_pass_factors = (
        default_seller_factors[:factor_seller_score]
        if factor_seller_score is not None
        else default_seller_factors
    )
    actual_buyer_score = (
        len(buyer_pass_factors) if buyer_score is None else buyer_score
    )
    actual_seller_score = (
        len(seller_pass_factors) if seller_score is None else seller_score
    )
    if acceptance is None:
        acceptance = (
            "UPSIDE" if market_type == "BUYER DAY"
            else "DOWNSIDE" if market_type == "SELLER DAY"
            else "None"
        )
    if status is None:
        status = "PASS" if acceptance in {"UPSIDE", "DOWNSIDE"} else "FAIL"
    if handoff is None:
        handoff = "PROCEED TO STAGE 1" if status == "PASS" else "STOP — DO NOT PROCEED"
    if market_score is None and market_type in {"BUYER DAY", "SELLER DAY"}:
        market_score = actual_buyer_score if market_type == "BUYER DAY" else actual_seller_score

    def candle_paths(start: int) -> list[str]:
        fields = ("open", "high", "low", "close", "timestamp")
        return [
            f"raw_inputs.nifty.data.fifteen_minute_candles.{index}.{field}"
            for index in range(start, start + 4)
            for field in fields
        ]

    breadth_paths = [
        "raw_inputs.breadth.data.nifty.advances",
        "raw_inputs.breadth.data.nifty.declines",
    ]
    vix_paths = [
        "raw_inputs.india_vix.data.open",
        "raw_inputs.india_vix.data.current",
        "raw_inputs.india_vix.data.timestamp",
    ]
    sector_paths = [
        f"raw_inputs.sectors.data.observations.{index}.{field}"
        for index in range(len(raw_inputs["sectors"]["data"]["observations"]))
        for field in ("symbol", "change_percent")
    ]

    def evidence_for(factor: FactorName, direction: str, passed: bool) -> list[str]:
        sequence_start = (
            0 if (direction == "UPSIDE") == passed else 4
        )
        sequence = candle_paths(sequence_start)
        if factor == FactorName.PRICE_OPENING_STRUCTURE:
            return sequence
        if factor == FactorName.BREADTH:
            return breadth_paths
        if factor == FactorName.VIX_CONFIRMATION:
            return vix_paths + sequence
        if factor == FactorName.BANKNIFTY_CONFIRMATION:
            return ["raw_inputs.banknifty.data.ltp"]
        return sector_paths

    factors = []
    for factor in FactorName:
        buyer_pass = factor in buyer_pass_factors
        seller_pass = factor in seller_pass_factors
        factors.append(
            {
                "factor": factor.value,
                "buyer": "PASS" if buyer_pass else "FAIL",
                "buyer_explanation": f"Buyer assessment for {factor.value}.",
                "buyer_evidence": evidence_for(factor, "UPSIDE", buyer_pass),
                "seller": "PASS" if seller_pass else "FAIL",
                "seller_explanation": f"Seller assessment for {factor.value}.",
                "seller_evidence": evidence_for(factor, "DOWNSIDE", seller_pass),
            }
        )
    acceptance_evidence = (
        candle_paths(0) if acceptance == "UPSIDE"
        else candle_paths(4) if acceptance == "DOWNSIDE"
        else []
    )
    return json.dumps(
        {
            "stage": "STAGE_0",
            "sop_version": "6.0",
            "analysis_date": analysis_date,
            "market_type": market_type,
            "buyer_score": actual_buyer_score,
            "seller_score": actual_seller_score,
            "market_score": market_score,
            "factor_assessments": factors,
            "opening_gap_assessment": {
                "status": "ASSESSED",
                "explanation": "Opening gap assessment.",
                "evidence": ["raw_inputs.nifty.data.previous_close"],
            },
            "opening_range_assessment": {
                "status": "ASSESSED",
                "explanation": "Opening range assessment.",
                "evidence": ["raw_inputs.nifty.data.fifteen_minute_candles"],
            },
            "price_acceptance": {
                "direction": acceptance,
                "explanation": "Price acceptance assessment.",
                "evidence": acceptance_evidence,
            },
            "mandatory_data_sufficiency": "SUFFICIENT",
            "missing_mandatory_inputs": [],
            "market_summary": [f"Summary {index}." for index in range(1, 6)],
            "stage0_status": status,
            "stage1_handoff": handoff,
        }
    )


def _alter_output(output_text: str, alter) -> str:
    output = json.loads(output_text)
    alter(output)
    return json.dumps(output)


def _mark_insufficient(output, *, missing=(), assessment=None):
    output.update(
        mandatory_data_sufficiency="INSUFFICIENT",
        missing_mandatory_inputs=list(missing),
        market_type=None,
        buyer_score=None,
        seller_score=None,
        market_score=None,
        factor_assessments=[],
        stage0_status="FAIL",
        stage1_handoff="STOP — DO NOT PROCEED",
    )
    if assessment is not None:
        output[assessment].update(
            status="DATA_INSUFFICIENT",
            evidence=[],
        )


def _response_record(output_text: str) -> dict:
    body = {
        "id": "resp-test",
        "model": "test-model",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": output_text}],
            }
        ],
    }
    return {
        "http_status": 200,
        "request_id": "req-test",
        "response_id": "resp-test",
        "model": "test-model",
        "status": "completed",
        "body": body,
        "output_text": output_text,
    }


class _FakeAuth:
    def create_kite_client(self, *, verify_profile: bool = False):
        assert verify_profile is True
        return object()


class _FakeReasoningClient:
    model = "test-model"

    def __init__(self, output_text: str):
        self.output_text = output_text
        self.calls: list[dict] = []

    def create_response(self, request_body: dict) -> dict:
        self.calls.append(request_body)
        return _response_record(self.output_text)


@pytest.fixture
def prepared_run(tmp_path, monkeypatch):
    sop_directory = tmp_path / "sop"
    sop_directory.mkdir()
    for filename in (SOP_PDF, "sop.yaml", "SHA256.txt"):
        shutil.copyfile(SOP_SOURCE / filename, sop_directory / filename)
    manager = RunManager(
        tmp_path / "runs",
        sop_directory=sop_directory,
        clock=lambda: RUN_TIME,
    )
    run = manager.create_run()
    monkeypatch.setattr(
        stage0_runner,
        "ZerodhaMarketDataProvider",
        lambda client: SimpleNamespace(refresh_instruments=lambda: None),
    )
    outcome = {
        "value": PreflightOutcome.READY_FOR_REASONING,
        "acquisition": ACQUISITION,
    }
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda provider: SimpleNamespace(acquire=lambda: outcome["acquisition"]),
    )
    monkeypatch.setattr(
        stage0_runner,
        "evaluate_stage0_preflight",
        lambda run_id, acquisition, session=None: _report(run_id, outcome["value"]),
    )
    return manager, run, outcome


def _run(manager, run, client, *, context_provider=None):
    return stage0_runner.run_stage0_analysis(
        manager,
        run.run_id,
        _FakeAuth(),
        context_provider=context_provider or SopContextProvider(),
        reasoning_client=client,
    )


@pytest.mark.parametrize(
    "outcome,expected_run_status",
    [
        (PreflightOutcome.TECHNICAL_FAILED, RunStatus.FAILED),
        (PreflightOutcome.DATA_INSUFFICIENT, RunStatus.NO_TRADE),
    ],
)
def test_preflight_failure_never_calls_openai(
    prepared_run, monkeypatch, outcome, expected_run_status
):
    manager, run, configured_outcome = prepared_run
    configured_outcome["value"] = outcome
    calls = []
    monkeypatch.setattr(
        stage0_reasoning.requests,
        "post",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    result = stage0_runner.run_stage0_analysis(manager, run.run_id, _FakeAuth())

    assert calls == []
    assert result.preflight.outcome == outcome
    assert result.run_status == expected_run_status
    stage_directory = manager.get_run_directory(run.run_id) / "Stage_0"
    assert not (stage_directory / "reasoning-request.json").exists()
    assert json.loads((stage_directory / "reasoning-response.json").read_text())["status"] == "NOT_ATTEMPTED"
    assert json.loads((stage_directory / "reasoning-validation.json").read_text())["status"] == "NOT_RUN"


def test_ready_preflight_makes_one_stage0_only_request_and_persists_audit_artifacts(
    prepared_run,
):
    manager, run, _ = prepared_run
    client = _FakeReasoningClient(_output_text())

    result = _run(manager, run, client)
    run_directory = manager.get_run_directory(run.run_id)
    request_artifact = json.loads(
        (run_directory / "Stage_0/reasoning-request.json").read_text()
    )
    response_artifact = json.loads(
        (run_directory / "Stage_0/reasoning-response.json").read_text()
    )
    validation_artifact = json.loads(
        (run_directory / "Stage_0/reasoning-validation.json").read_text()
    )
    decision_artifact = json.loads(
        (run_directory / "Stage_0/decision.json").read_text()
    )

    assert len(client.calls) == 1
    assert result.reasoning is not None
    assert result.run_status == RunStatus.AWAITING_STAGE_1
    assert request_artifact["stage"] == Stage.STAGE_0.value
    assert request_artifact["sop_version"] == "6.0"
    assert request_artifact["context_sha256"]
    body = request_artifact["request_body"]
    assert body["instructions"].startswith("GLOBAL SAFETY")
    assert "STAGE_0" in body["instructions"]
    assert "SOP 6.0" in body["instructions"]
    assert "STAGE_1 — SOP" not in body["instructions"]
    assert "STAGE_2 — SOP" not in body["instructions"]
    assert "attachments" not in body and "files" not in body
    assert SOP_PDF not in json.dumps(body)
    assert json.loads(body["input"]) == {
        "stage": "STAGE_0",
        "analysis_date": None,
        "session": None,
        "response_guidance": (
            "Apply only the supplied Stage 0 SOP context. Assess the supplied "
            "raw data where possible. Do not invent missing values, time "
            "windows, thresholds, or indicators. Use raw_inputs paths in the "
            "evidence arrays. If mandatory evidence cannot be established, "
            "report INSUFFICIENT and STOP."
        ),
        "raw_inputs": RAW_INPUTS,
    }
    assert response_artifact["status"] == "RECEIVED"
    assert response_artifact["response"]["body"]["id"] == "resp-test"
    assert validation_artifact["status"] == "VALID"
    assert decision_artifact["outcome"] == "PASS"
    assert decision_artifact["stage1_direction"] == "LONG"
    assert manager.get_run(run.run_id).stage_status.STAGE_1 == StageStatus.NOT_STARTED
    assert manager.get_run(run.run_id).stage_status.STAGE_2 == StageStatus.NOT_STARTED


def test_configured_openai_client_completes_analysis_and_persists_pass(
    prepared_run,
    monkeypatch,
):
    manager, run, _ = prepared_run
    monkeypatch.setattr(
        stage0_runner,
        "settings",
        replace(
            settings,
            openai_api_key="test-openai-key",
            openai_model="test-model",
            openai_timeout_seconds=5,
        ),
    )
    calls = []

    def successful_openai_request(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(
            status_code=200,
            headers={"x-request-id": "req-test"},
            json=lambda: _response_record(_output_text())["body"],
        )

    monkeypatch.setattr(stage0_reasoning.requests, "post", successful_openai_request)

    result = stage0_runner.run_stage0_analysis(
        manager,
        run.run_id,
        _FakeAuth(),
        context_provider=SopContextProvider(),
    )

    decision = manager.read_json_artifact(run.run_id, "Stage_0/decision.json")
    response = manager.read_json_artifact(
        run.run_id,
        "Stage_0/reasoning-response.json",
    )
    assert len(calls) == 1
    assert calls[0][0] == stage0_reasoning.OPENAI_RESPONSES_URL
    assert calls[0][1]["timeout"] == 5
    assert calls[0][1]["allow_redirects"] is False
    assert result.reasoning is not None
    assert result.run_status == RunStatus.AWAITING_STAGE_1
    assert decision["outcome"] == "PASS"
    assert decision["stage1_handoff"] == "PROCEED TO STAGE 1"
    assert response["status"] == "RECEIVED"


def test_openai_analysis_failure_does_not_change_raw_stage0_retrieval(
    prepared_run,
    monkeypatch,
):
    manager, run, _ = prepared_run
    monkeypatch.setattr(
        stage0_runner,
        "settings",
        replace(
            settings,
            openai_api_key="test-openai-key",
            openai_model="test-model",
            openai_timeout_seconds=5,
        ),
    )
    openai_calls = []

    def unavailable_openai(*args, **kwargs):
        openai_calls.append((args, kwargs))
        raise requests.ConnectionError("simulated OpenAI outage")

    monkeypatch.setattr(stage0_reasoning.requests, "post", unavailable_openai)
    analysis = stage0_runner.run_stage0_analysis(
        manager,
        run.run_id,
        _FakeAuth(),
        context_provider=SopContextProvider(),
    )
    assert analysis.failure_code == "openai_request_failed"
    assert manager.get_run(run.run_id).status == RunStatus.FAILED

    test_app = FastAPI()
    test_app.include_router(mobile.router)
    test_app.state.kite_provider = object()
    monkeypatch.setattr(
        mobile,
        "Stage0Acquisition",
        lambda provider: SimpleNamespace(acquire=lambda: ACQUISITION),
    )
    with TestClient(test_app) as client:
        raw_response = client.post("/mobile/stage0/raw")

    assert raw_response.status_code == 200
    assert raw_response.json() == ACQUISITION
    assert len(openai_calls) == 1
    assert manager.get_run(run.run_id).status == RunStatus.FAILED


def test_mocked_kite_acquisition_completes_one_openai_stage0_call(
    prepared_run,
    monkeypatch,
):
    manager, run, _ = prepared_run
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(timezone.utc).astimezone(ist).replace(
        hour=11,
        minute=15,
        second=0,
        microsecond=0,
    )
    evaluation_time = now_ist.astimezone(timezone.utc)
    trading_date = now_ist.date()
    previous_date = trading_date - timedelta(days=1)
    source_timestamp = now_ist.isoformat()

    class FakeKiteProvider:
        def refresh_instruments(self):
            return []

        def get_quote(self, symbol):
            return {
                "last_price": 100.0,
                "previous_close": 99.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "timestamp": source_timestamp,
                "source_timestamp": source_timestamp,
            }

        def get_historical_candles(self, symbol, interval, start, end):
            if interval == "day":
                stamp = datetime.combine(previous_date, datetime.min.time(), tzinfo=ist)
                return [{
                    "open": 99.0,
                    "high": 102.0,
                    "low": 98.0,
                    "close": 100.0,
                    "volume": 100,
                    "timestamp": stamp,
                }]
            start = datetime.combine(
                trading_date,
                datetime.min.time().replace(hour=9, minute=15),
                tzinfo=ist,
            )
            return [
                {
                    **candle,
                    "volume": 100,
                    "timestamp": start + timedelta(minutes=15 * index),
                }
                for index, candle in enumerate(_price_sequence()[:4])
            ]

    def index_row(name, **values):
        return {
            "index": name,
            "last": 100.0,
            "previousClose": 99.0,
            "open": 99.0,
            "high": 102.0,
            "low": 98.0,
            "timestamp": source_timestamp,
            "percentChange": 1.0,
            **values,
        }

    rows = [
        index_row("NIFTY 50", advances=8, declines=2, unchanged=1),
        index_row("NIFTY BANK"),
        index_row("NIFTY FINANCIAL SERVICES"),
        index_row(
            "INDIA VIX",
            last=14.0,
            previousClose=14.5,
            open=14.5,
            high=15.0,
            low=13.0,
            variation=-0.5,
            percentChange=-3.4,
        ),
    ]
    rows.extend(index_row(symbol) for symbol in SECTOR_SYMBOLS)
    nse = SimpleNamespace(
        get_all_indices=lambda: {"data": rows, "timestamp": source_timestamp}
    )
    provider = FakeKiteProvider()
    monkeypatch.setattr(
        stage0_runner,
        "ZerodhaMarketDataProvider",
        lambda client: provider,
    )
    monkeypatch.setattr(
        stage0_runner,
        "Stage0Acquisition",
        lambda active_provider: Stage0Acquisition(active_provider, nse),
    )
    monkeypatch.setattr(
        stage0_runner,
        "evaluate_stage0_preflight",
        lambda run_id, acquisition, session=None: evaluate_stage0_preflight(
            run_id,
            acquisition,
            session=session,
            evaluation_time=evaluation_time,
        ),
    )
    client = _FakeReasoningClient(
        _output_text(analysis_date=trading_date.isoformat())
    )

    result = _run(manager, run, client)
    run_directory = manager.get_run_directory(run.run_id)
    request = json.loads(
        (run_directory / "Stage_0/reasoning-request.json").read_text()
    )
    acquisition = json.loads(
        (run_directory / "Stage_0/acquisition.json").read_text()
    )

    assert result.preflight.outcome == PreflightOutcome.READY_FOR_REASONING
    assert result.run_status == RunStatus.AWAITING_STAGE_1
    assert len(client.calls) == 1
    assert request["analysis_date"] == trading_date.isoformat()
    assert acquisition["raw_inputs"]["nifty"]["data"]["daily_candles"][0][
        "timestamp"
    ].endswith("+05:30")


@pytest.mark.parametrize("error_code", ["openai_timeout", "openai_api_error"])
def test_api_failures_are_sanitized_and_terminal(prepared_run, error_code):
    manager, run, _ = prepared_run

    class FailedClient:
        model = "test-model"

        def create_response(self, request_body):
            raise Stage0ReasoningError(
                error_code,
                response_record={"http_status": 503, "request_id": "req-safe"},
            )

    result = _run(manager, run, FailedClient())
    run_directory = manager.get_run_directory(run.run_id)
    failure = json.loads((run_directory / "Stage_0/failure.json").read_text())
    response = json.loads(
        (run_directory / "Stage_0/reasoning-response.json").read_text()
    )
    validation = json.loads(
        (run_directory / "Stage_0/reasoning-validation.json").read_text()
    )

    assert result.run_status == RunStatus.FAILED
    assert result.failure_code == error_code
    assert failure["code"] == error_code
    assert response["status"] == "FAILED"
    assert response["response"]["request_id"] == "req-safe"
    assert validation["status"] == "NOT_RUN"
    assert manager.get_run(run.run_id).stage_status.STAGE_0 == StageStatus.FAILED


def test_missing_openai_secret_fails_without_api_call_or_secret_artifact(
    prepared_run, monkeypatch
):
    manager, run, _ = prepared_run
    monkeypatch.setattr(
        stage0_runner,
        "settings",
        replace(
            settings,
            openai_api_key="",
            openai_model="test-model",
            openai_timeout_seconds=5,
        ),
    )
    calls = []
    monkeypatch.setattr(
        stage0_reasoning.requests,
        "post",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    result = stage0_runner.run_stage0_analysis(
        manager,
        run.run_id,
        _FakeAuth(),
        context_provider=SopContextProvider(),
    )
    artifacts = json.dumps(
        {
            item.name: manager.read_json_artifact(run.run_id, item.name)
            for item in manager.list_artifacts(run.run_id)
            if item.name.endswith(".json") and item.name != "run-metadata.json"
        }
    )

    assert calls == []
    assert result.failure_code == "openai_api_key_missing"
    assert "Authorization" not in artifacts
    assert "Bearer" not in artifacts
    assert manager.get_run(run.run_id).status == RunStatus.FAILED


@pytest.mark.parametrize(
    "output_text,expected_code",
    [
        ("not-json", "stage0_response_schema_invalid"),
        ('{"stage":"STAGE_1"}', "stage0_response_schema_invalid"),
        (
            _alter_output(_output_text(), lambda value: value.pop("opening_gap_assessment")),
            "stage0_response_schema_invalid",
        ),
        (
            _output_text(
                buyer_score=4,
                factor_buyer_score=2,
            ),
            "stage0_buyer_score_inconsistent",
        ),
        (
            _output_text(
                buyer_score=6,
            ),
            "stage0_response_schema_invalid",
        ),
        (
            _output_text(
                buyer_score=-1,
            ),
            "stage0_response_schema_invalid",
        ),
        (
            _alter_output(
                _output_text(),
                lambda output: output.update(market_type="SELLER DAY"),
            ),
            "stage0_decision_inconsistent",
        ),
    ],
)
def test_malformed_and_inconsistent_outputs_fail_closed(
    prepared_run, output_text, expected_code
):
    manager, run, _ = prepared_run
    client = _FakeReasoningClient(output_text)

    result = _run(manager, run, client)
    run_directory = manager.get_run_directory(run.run_id)

    assert len(client.calls) == 1
    assert result.run_status == RunStatus.FAILED
    assert result.failure_code == expected_code
    assert manager.get_run(run.run_id).stage_status.STAGE_0 == StageStatus.FAILED
    assert (run_directory / "Stage_0/reasoning-response.json").is_file()
    validation = json.loads(
        (run_directory / "Stage_0/reasoning-validation.json").read_text()
    )
    assert validation["status"] == "FAILED"
    assert expected_code not in json.dumps(validation.get("details", {}))


@pytest.mark.parametrize(
    "mode,market_type,buyer,seller,market_score,acceptance,run_status,direction",
    [
        ("buyer", "BUYER DAY", 4, 0, 4, "UPSIDE",
         RunStatus.AWAITING_STAGE_1, "LONG"),
        ("seller", "SELLER DAY", 0, 4, 4, "DOWNSIDE",
         RunStatus.AWAITING_STAGE_1, "SHORT"),
        ("buyer", "BUYER DAY", 4, 0, 4, "None",
         RunStatus.NO_TRADE, "NOT_EVALUATED"),
        ("buyer", "NEUTRAL", 2, 0, None, "None",
         RunStatus.NO_TRADE, "NOT_EVALUATED"),
        ("mixed", "CONFLICTED", 3, 3, None, "None",
         RunStatus.NO_TRADE, "NOT_EVALUATED"),
    ],
)
def test_valid_sop_outcomes_control_handoff_and_run_state(
    prepared_run,
    mode,
    market_type,
    buyer,
    seller,
    market_score,
    acceptance,
    run_status,
    direction,
):
    manager, run, run_config = prepared_run
    raw_inputs = _raw_inputs(mode)
    run_config["acquisition"] = _acquisition(raw_inputs)
    text = _output_text(
        raw_inputs=raw_inputs,
        buyer_score=buyer,
        seller_score=seller,
        market_type=market_type,
        market_score=market_score,
        acceptance=acceptance,
    )
    client = _FakeReasoningClient(text)

    result = _run(manager, run, client)

    assert result.run_status == run_status
    assert result.decision is not None
    assert result.decision.stage1_direction == direction
    assert len(client.calls) == 1
    if run_status == RunStatus.AWAITING_STAGE_1:
        assert manager.get_run(run.run_id).stage_status.STAGE_1 == StageStatus.NOT_STARTED
    else:
        assert manager.get_run(run.run_id).stage_status.STAGE_1 == StageStatus.SKIPPED
        assert manager.get_run(run.run_id).stage_status.STAGE_2 == StageStatus.SKIPPED


def test_preflight_failure_cannot_be_overridden_by_valid_model_pass():
    insufficient = _report("NX-20261116-001", PreflightOutcome.DATA_INSUFFICIENT)

    with pytest.raises(Stage0ReasoningError, match="stage0_preflight_not_ready"):
        validate_stage0_output(
            _output_text(),
            raw_inputs=RAW_INPUTS,
            preflight=insufficient,
        )


@pytest.mark.parametrize(
    "reason,change",
    [
        (
            "opening gap unavailable",
            lambda output: _mark_insufficient(
                output,
                missing=["Opening gap"],
                assessment="opening_gap_assessment",
            ),
        ),
        (
            "opening range unavailable",
            lambda output: _mark_insufficient(
                output,
                missing=["Opening-range behaviour"],
                assessment="opening_range_assessment",
            ),
        ),
        (
            "acceptance unavailable",
            lambda output: _mark_insufficient(
                output,
                missing=["Intraday price acceptance"],
            )
            or output["price_acceptance"].update(
                direction="None",
                evidence=[],
            ),
        ),
        (
            "missing mandatory data",
            lambda output: _mark_insufficient(
                output,
                missing=["opening range"],
            ),
        ),
    ],
)
def test_model_insufficient_evidence_cannot_proceed(reason, change):
    output = _alter_output(_output_text(), change)

    with pytest.raises(
        Stage0EvidenceInsufficient,
        match="stage0_mandatory_data_insufficient",
    ):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_analysis_date_must_match_market_session():
    output = _alter_output(
        _output_text(),
        lambda value: value.update(analysis_date="2026-11-17"),
    )

    with pytest.raises(Stage0ReasoningError, match="stage0_analysis_date_mismatch"):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_missing_factor_explanation_or_evidence_is_rejected():
    output = _alter_output(
        _output_text(),
        lambda value: value["factor_assessments"][0].update(
            buyer_evidence=[],
        ),
    )

    with pytest.raises(Stage0ReasoningError, match="stage0_factor_assessment_incomplete"):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_price_acceptance_cannot_be_supported_by_ltp_alone():
    output = _alter_output(
        _output_text(),
        lambda value: value["price_acceptance"].update(
            evidence=["raw_inputs.nifty.data.ltp"],
        ),
    )

    with pytest.raises(Stage0EvidenceInsufficient):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_single_ohlc_value_cannot_support_price_acceptance():
    output = _alter_output(
        _output_text(),
        lambda value: value["price_acceptance"].update(
            evidence=["raw_inputs.nifty.data.fifteen_minute_candles.0.close"],
        ),
    )

    with pytest.raises(
        Stage0EvidenceInsufficient,
        match="stage0_price_acceptance_unsupported",
    ):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_price_acceptance_requires_a_complete_chronological_sequence():
    output = _output_text()
    raw_inputs = json.loads(json.dumps(RAW_INPUTS))
    raw_inputs["nifty"]["data"]["fifteen_minute_candles"][2][
        "timestamp"
    ] = "2026-11-16T10:00:00+05:30"

    with pytest.raises(
        Stage0EvidenceInsufficient,
        match="stage0_price_acceptance_unsupported",
    ):
        validate_stage0_output(
            output,
            raw_inputs=raw_inputs,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_valid_references_with_contradictory_acceptance_sequence_cannot_pass():
    down_sequence = [
        f"raw_inputs.nifty.data.fifteen_minute_candles.{index}.{field}"
        for index in range(4, 8)
        for field in ("open", "high", "low", "close", "timestamp")
    ]
    output = _alter_output(
        _output_text(),
        lambda value: value["price_acceptance"].update(evidence=down_sequence),
    )

    with pytest.raises(
        Stage0EvidenceInsufficient,
        match="stage0_price_acceptance_unsupported",
    ):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_directional_factor_claim_contradicted_by_acquired_data_cannot_pass():
    raw_inputs = json.loads(json.dumps(RAW_INPUTS))
    raw_inputs["breadth"]["data"]["nifty"].update(advances=2, declines=8)

    with pytest.raises(
        Stage0EvidenceInsufficient,
        match="stage0_factor_evidence_unsupported",
    ):
        validate_stage0_output(
            _output_text(),
            raw_inputs=raw_inputs,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_invalid_price_acceptance_reference_cannot_pass():
    output = _alter_output(
        _output_text(),
        lambda value: value["price_acceptance"].update(
            evidence=[
                "raw_inputs.nifty.data.fifteen_minute_candles.999.close"
            ],
        ),
    )

    with pytest.raises(
        Stage0ReasoningError,
        match="stage0_evidence_reference_invalid",
    ):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_fabricated_evidence_reference_is_rejected():
    output = _alter_output(
        _output_text(),
        lambda value: value["opening_gap_assessment"].update(
            evidence=["raw_inputs.nifty.data.previous_session.close"],
        ),
    )

    with pytest.raises(
        Stage0ReasoningError,
        match="stage0_evidence_reference_invalid",
    ):
        validate_stage0_output(
            output,
            raw_inputs=RAW_INPUTS,
            preflight=_report("NX-20261116-001", PreflightOutcome.READY_FOR_REASONING),
        )


def test_model_reported_insufficient_data_returns_data_insufficient_stop(prepared_run):
    manager, run, _ = prepared_run
    output = _alter_output(
        _output_text(),
        lambda value: _mark_insufficient(
            value,
            missing=["Opening-range behaviour"],
        ),
    )

    result = _run(manager, run, _FakeReasoningClient(output))
    stage_directory = manager.get_run_directory(run.run_id) / "Stage_0"
    decision = json.loads((stage_directory / "decision.json").read_text())
    validation = json.loads(
        (stage_directory / "reasoning-validation.json").read_text()
    )

    assert result.run_status == RunStatus.NO_TRADE
    assert result.decision is not None
    assert result.decision.outcome == "DATA_INSUFFICIENT"
    assert result.decision.stage1_handoff.value == "STOP — DO NOT PROCEED"
    assert decision["blocking_reasons"] == ["stage0_evidence_insufficient"]
    assert validation["status"] == "INSUFFICIENT_EVIDENCE"
    assert manager.get_run(run.run_id).stage_status.STAGE_0 == StageStatus.COMPLETED
    assert manager.get_run(run.run_id).stage_status.STAGE_1 == StageStatus.SKIPPED
    assert not (stage_directory / "reasoning.json").exists()


def test_live_preflight_still_blocks_synthetic_ready_responses(prepared_run, monkeypatch):
    manager, run, run_config = prepared_run
    run_config["acquisition"] = _acquisition()
    monkeypatch.setattr(
        stage0_runner,
        "evaluate_stage0_preflight",
        evaluate_stage0_preflight,
    )
    client = _FakeReasoningClient(_output_text())

    result = _run(manager, run, client)
    unsupported = {
        item.label: item.status
        for item in result.preflight.inputs
        if item.label in {
            "Opening gap",
            "Opening-range behaviour",
            "Intraday price acceptance",
        }
    }

    assert result.preflight.outcome == PreflightOutcome.DATA_INSUFFICIENT
    assert result.preflight.reasoning_allowed is False
    assert unsupported == {
        "Opening gap": ValidationStatus.MISSING,
        "Opening-range behaviour": ValidationStatus.MISSING,
        "Intraday price acceptance": ValidationStatus.MISSING,
    }
    assert client.calls == []


def test_wrong_stage_context_is_rejected_before_openai_call(prepared_run):
    manager, run, _ = prepared_run
    client = _FakeReasoningClient(_output_text())
    stage0_context = SopContextProvider().get_context(Stage.STAGE_0)
    wrong_context = replace(stage0_context, stage=Stage.STAGE_1)

    class WrongContextProvider:
        def get_context(self, stage):
            assert stage == Stage.STAGE_0
            return wrong_context

    result = _run(
        manager,
        run,
        client,
        context_provider=WrongContextProvider(),
    )

    assert result.failure_code == "stage0_context_invalid"
    assert client.calls == []
    assert manager.get_run(run.run_id).status == RunStatus.FAILED


def test_duplicate_concurrent_requests_cannot_duplicate_reasoning_call(prepared_run):
    manager, run, _ = prepared_run
    started = threading.Event()
    release = threading.Event()

    class BlockingClient(_FakeReasoningClient):
        def create_response(self, request_body):
            self.calls.append(request_body)
            started.set()
            assert release.wait(timeout=3)
            return _response_record(self.output_text)

    client = BlockingClient(_output_text())
    with ThreadPoolExecutor(max_workers=2) as executor:
        active = executor.submit(_run, manager, run, client)
        assert started.wait(timeout=2)
        with pytest.raises(RunLockError):
            _run(manager, run, client)
        release.set()
        result = active.result(timeout=5)

    assert len(client.calls) == 1
    assert result.run_status == RunStatus.AWAITING_STAGE_1


def test_openai_client_uses_secret_header_without_persisting_or_logging_it(
    monkeypatch, caplog
):
    secret = "openai-key-secret-marker"
    request = _response_record(_output_text())["body"]
    calls = []

    class Response:
        status_code = 200
        headers = {"x-request-id": "req-test"}
        text = ""

        def json(self):
            return request

    def post(url, *, headers, json, timeout, allow_redirects):
        calls.append((url, headers, json, timeout, allow_redirects))
        return Response()

    monkeypatch.setattr(stage0_reasoning.requests, "post", post)
    client = stage0_reasoning.Stage0OpenAIClient(
        api_key=secret,
        model="test-model",
        timeout_seconds=5,
    )
    with caplog.at_level("DEBUG"):
        record = client.create_response({"model": "test-model"})

    assert len(calls) == 1
    assert calls[0][1]["Authorization"] == f"Bearer {secret}"
    assert calls[0][4] is False
    assert secret not in json.dumps(record)
    assert secret not in caplog.text


@pytest.mark.parametrize(
    "failure,expected_code",
    [
        (requests.Timeout("secret-marker"), "openai_timeout"),
        (requests.RequestException("secret-marker"), "openai_request_failed"),
    ],
)
def test_openai_transport_errors_are_sanitized(monkeypatch, failure, expected_code):
    def post(*args, **kwargs):
        raise failure

    monkeypatch.setattr(stage0_reasoning.requests, "post", post)
    client = stage0_reasoning.Stage0OpenAIClient(
        api_key="key-marker",
        model="test-model",
        timeout_seconds=5,
    )

    with pytest.raises(Stage0ReasoningError) as error:
        client.create_response({"model": "test-model"})

    assert error.value.code == expected_code
    assert "secret-marker" not in str(error.value)
    assert "key-marker" not in str(error.value)


@pytest.mark.parametrize(
    "response,expected_code",
    [
        (SimpleNamespace(status_code=401, headers={}, text="key-marker"), "openai_api_error"),
        (
            SimpleNamespace(
                status_code=200,
                headers={},
                text="key-marker",
                json=lambda: (_ for _ in ()).throw(
                    requests.exceptions.JSONDecodeError("bad", "", 0)
                ),
            ),
            "openai_response_invalid_json",
        ),
    ],
)
def test_openai_http_and_json_errors_do_not_retain_raw_error_bodies(
    monkeypatch, response, expected_code
):
    monkeypatch.setattr(stage0_reasoning.requests, "post", lambda *args, **kwargs: response)
    client = stage0_reasoning.Stage0OpenAIClient(
        api_key="key-marker",
        model="test-model",
        timeout_seconds=5,
    )

    with pytest.raises(Stage0ReasoningError) as error:
        client.create_response({"model": "test-model"})

    assert error.value.code == expected_code
    assert "key-marker" not in json.dumps(error.value.response_record)


def test_api_secret_is_not_persisted_or_logged_during_failed_run(
    prepared_run, monkeypatch, caplog
):
    manager, run, _ = prepared_run
    secret = "openai-runtime-secret-marker"
    monkeypatch.setattr(
        stage0_runner,
        "settings",
        replace(
            settings,
            openai_api_key=secret,
            openai_model="test-model",
            openai_timeout_seconds=5,
        ),
    )

    def post(*args, **kwargs):
        raise requests.RequestException(secret)

    monkeypatch.setattr(stage0_reasoning.requests, "post", post)
    with caplog.at_level("DEBUG"):
        result = stage0_runner.run_stage0_analysis(
            manager,
            run.run_id,
            _FakeAuth(),
            context_provider=SopContextProvider(),
        )
    artifacts = json.dumps(
        {
            item.name: manager.read_json_artifact(run.run_id, item.name)
            for item in manager.list_artifacts(run.run_id)
            if item.name.endswith(".json") and item.name != "run-metadata.json"
        }
    )

    assert result.failure_code == "openai_request_failed"
    assert secret not in artifacts
    assert secret not in caplog.text
