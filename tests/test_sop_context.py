import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.automation import sop_context as sop_context_module
from app.automation.sop_context import (
    APPROVED_SOP_V6_SHA256,
    RESOURCE_FILES,
    SOP_VERSION,
    SopContextError,
    SopContextProvider,
    Stage,
)
from app.config import settings
from app.main import app


ROOT = Path(__file__).resolve().parents[1]
CONTEXT_SOURCE = ROOT / "docs" / "sop" / "v6.0" / "stages"


def _copy_context_resources(directory: Path) -> Path:
    shutil.copytree(CONTEXT_SOURCE, directory)
    return directory


def test_context_selects_only_requested_stage_and_shared_safety():
    provider = SopContextProvider()
    stage0 = provider.get_context(Stage.STAGE_0)
    stage1 = provider.get_context(Stage.STAGE_1)
    stage2 = provider.get_context(Stage.STAGE_2)

    stage0_text = stage0.render()
    stage1_text = stage1.render()
    stage2_text = stage2.render()

    assert "Evidence overrides opinion." in stage0_text
    assert "Evidence overrides opinion." in stage1_text
    assert "Evidence overrides opinion." in stage2_text
    assert stage0.global_safety_rules == stage1.global_safety_rules == stage2.global_safety_rules

    assert "Long Build-up" not in stage0_text
    assert "Top F&O Gainers" not in stage0_text
    assert "Daily chart" not in stage0_text
    assert "option chain" not in stage0_text.lower()
    assert "Above 20 EMA" not in stage1_text
    assert "Current option chain" not in stage1_text
    assert "Long Build-up" not in stage2_text
    assert "OI Spurts" not in stage2_text

    with pytest.raises(SopContextError, match="explicit supported"):
        provider.get_context("STAGE_0")
    with pytest.raises(TypeError):
        SopContextProvider(resources_directory=CONTEXT_SOURCE)


def test_resources_record_sop_version_checksum_and_page_references():
    provider = SopContextProvider()
    stage0 = provider.get_context(Stage.STAGE_0)
    stage1 = provider.get_context(Stage.STAGE_1)
    stage2 = provider.get_context(Stage.STAGE_2)

    assert {stage0.sop_version, stage1.sop_version, stage2.sop_version} == {SOP_VERSION}
    assert {stage0.sop_sha256, stage1.sop_sha256, stage2.sop_sha256} == {
        APPROVED_SOP_V6_SHA256.lower()
    }
    assert any(reference.pdf_pages == (3, 4) for reference in stage0.stage_references)
    assert any(reference.pdf_pages == (12, 13) for reference in stage1.stage_references)
    assert any(reference.pdf_pages == (15, 16) for reference in stage2.stage_references)
    assert all(stage.context_version == "1.0.0" for stage in (stage0, stage1, stage2))


def test_stage0_context_contains_required_regime_rules_and_inputs():
    context = SopContextProvider().get_context(Stage.STAGE_0)
    instructions = context.instructions

    for required in (
        "Nifty",
        "BankNifty",
        "FinNifty",
        "India VIX",
        "Opening gap",
        "Opening-range behaviour",
        "Intraday price acceptance",
        "DATA INSUFFICIENT → STOP.",
        "Buyer Score",
        "Seller Score",
        "Price / Opening Structure",
        "Breadth",
        "VIX Confirmation",
        "BankNifty Confirmation",
        "Sector Participation",
        "Buyer Day requires evidence of upside price acceptance.",
        "Seller Day requires evidence of downside price acceptance.",
        "Market Score: N/A",
        "PROCEED TO STAGE 1",
        "STOP — DO NOT PROCEED",
    ):
        assert required in instructions


def test_stage1_and_stage2_preserve_applicable_sop_requirements():
    provider = SopContextProvider()
    stage1_text = provider.get_context(Stage.STAGE_1).instructions
    stage2 = provider.get_context(Stage.STAGE_2)
    stage2_text = stage2.instructions

    for required in (
        "If Stage 0 = BUYER DAY",
        "If Stage 0 = SELLER DAY",
        "Rank exactly the Top 5 candidates.",
        "Institutional evidence",
        "Confidence score",
        "No charts",
        "No trade recommendation",
    ):
        assert required in stage1_text

    for required in (
        "Analyse only the Top 5 from Stage 1.",
        "Daily chart",
        "1-hour chart",
        "15-minute chart",
        "LONG STRUCTURE",
        "SHORT STRUCTURE",
        "Current option chain",
        "The option chain does not determine the trade.",
        "Structure Score must be ≥8/10.",
        "Stage 2 structure <8/10.",
        "No trade yet.",
        "Analyse only the Top 2 candidates.",
    ):
        assert required in stage2_text

    assert stage2.source_gaps == (
        "SOP v6.0 requests a Stage 2 Structure Score out of 10 but does not define how points are allocated or aggregated across Daily, 1-hour, and 15-minute criteria.",
    )
    assert "do not produce a calculated numeric Stage 2 Structure Score" in (
        stage2.implementation_guardrails[0]
    )
    assert "do not qualify a trade based on an invented score" in (
        stage2.implementation_guardrails[0]
    )
    assert "IMPLEMENTATION GUARDRAILS — NOT SOP EXCERPTS" in stage2.render()


def test_context_provider_reads_only_json_resources(monkeypatch):
    read_paths = []
    original_read_bytes = Path.read_bytes

    def track_read_bytes(path: Path) -> bytes:
        read_paths.append(path.resolve())
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", track_read_bytes)
    provider = SopContextProvider()
    expected_startup_reads = {
        (CONTEXT_SOURCE / filename).resolve()
        for filename in RESOURCE_FILES.values()
    }
    assert set(read_paths) == expected_startup_reads

    for stage, stage_filename in (
        (Stage.STAGE_0, "stage0.json"),
        (Stage.STAGE_1, "stage1.json"),
        (Stage.STAGE_2, "stage2.json"),
    ):
        read_paths.clear()
        context = provider.get_context(stage)
        assert read_paths == [
            (CONTEXT_SOURCE / "global_safety.json").resolve(),
            (CONTEXT_SOURCE / stage_filename).resolve(),
        ]
        assert ".pdf" not in context.render().lower()
        assert "application/pdf" not in context.render().lower()

    assert set(vars(provider)) == {"_resources_directory", "_sop_sha256"}
    assert provider._resources_directory == CONTEXT_SOURCE
    assert not hasattr(provider, "_stage_resources")
    assert not hasattr(provider, "_global_resource")


def test_missing_stage_resource_fails_closed(tmp_path, monkeypatch):
    resources = _copy_context_resources(tmp_path / "resources")
    (resources / "stage1.json").unlink()
    monkeypatch.setattr(sop_context_module, "DEFAULT_CONTEXT_DIRECTORY", resources)

    with pytest.raises(SopContextError, match="unavailable: stage1.json"):
        SopContextProvider()


def test_corrupt_stage_resource_fails_checksum_validation(tmp_path, monkeypatch):
    resources = _copy_context_resources(tmp_path / "resources")
    path = resources / "stage0.json"
    path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(sop_context_module, "DEFAULT_CONTEXT_DIRECTORY", resources)

    with pytest.raises(SopContextError, match="checksum validation failed: stage0.json"):
        SopContextProvider()


def test_checksum_mismatched_stage_resource_fails_closed(tmp_path, monkeypatch):
    resources = _copy_context_resources(tmp_path / "resources")
    path = resources / "stage2.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "Analyse only the Top 5 from Stage 1.",
            "Analyse only the Top 4 from Stage 1.",
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sop_context_module, "DEFAULT_CONTEXT_DIRECTORY", resources)

    with pytest.raises(SopContextError, match="checksum validation failed: stage2.json"):
        SopContextProvider()


def test_sop_checksum_mismatch_fails_closed():
    with pytest.raises(SopContextError, match="does not match approved SOP"):
        SopContextProvider(sop_sha256="0" * 64)


def test_application_startup_validates_stage_context_resources(monkeypatch, tmp_path):
    test_settings = replace(
        settings,
        analysis_runs_path=tmp_path / "runs",
        kite_api_key="",
        kite_api_secret="",
        kite_access_token="",
    )
    monkeypatch.setattr("app.main.settings", test_settings)

    with TestClient(app):
        assert app.state.sop_context_provider.get_context(Stage.STAGE_0).stage == Stage.STAGE_0


@pytest.mark.parametrize(
    ("resource_name", "tamper"),
    [
        ("stage1.json", False),
        ("stage2.json", True),
    ],
)
def test_application_lifespan_fails_for_missing_or_invalid_stage_resources(
    monkeypatch,
    tmp_path,
    resource_name,
    tamper,
):
    resources = _copy_context_resources(tmp_path / "startup-resources")
    resource_path = resources / resource_name
    if tamper:
        resource_path.write_text("{", encoding="utf-8")
    else:
        resource_path.unlink()
    monkeypatch.setattr(
        sop_context_module,
        "DEFAULT_CONTEXT_DIRECTORY",
        resources,
    )
    test_settings = replace(
        settings,
        analysis_runs_path=tmp_path / "startup-runs",
        kite_api_key="",
        kite_api_secret="",
        kite_access_token="",
    )
    monkeypatch.setattr("app.main.settings", test_settings)

    with pytest.raises(SopContextError):
        with TestClient(app):
            pytest.fail("Application lifespan unexpectedly started.")
