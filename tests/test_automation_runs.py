import hashlib
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.automation import run_manager as run_manager_module
from app.automation.run_manager import (
    ArtifactExistsError,
    InvalidRunIdError,
    RunCreationError,
    RunLockError,
    RunManager,
    RunManagerError,
    RunNotFoundError,
    SopValidationError,
)
from app.automation.schemas import RunStatus, StageStatus
from app.config import settings
from app.main import app
from app.routes.automation import (
    _private_automation_client,
    router as automation_router,
)


ROOT = Path(__file__).resolve().parents[1]
SOP_SOURCE = ROOT / "docs" / "sop" / "v6.0"
SOP_PDF = "Nexus_Institutional_Equity_Trading_Desk_SOP_v6.0.pdf"
FIXED_NOW = datetime(2026, 11, 16, 1, 20, tzinfo=timezone.utc)


def _write_sop(directory: Path, *, valid_checksum: bool = True) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for filename in (SOP_PDF, "sop.yaml", "SHA256.txt"):
        shutil.copyfile(SOP_SOURCE / filename, directory / filename)
    if not valid_checksum:
        for sidecar in ("sop.yaml", "SHA256.txt"):
            path = directory / sidecar
            contents = path.read_text(encoding="utf-8")
            if sidecar == "sop.yaml":
                contents = contents.replace(
                    "792D7A1766AFBD512732AFF7C470D83DA98F716840747BF0B557ADFA52E8EC05",
                    "0" * 64,
                )
            else:
                contents = contents.replace(
                    "792D7A1766AFBD512732AFF7C470D83DA98F716840747BF0B557ADFA52E8EC05",
                    "0" * 64,
                )
            path.write_text(contents, encoding="utf-8")
    return directory


@pytest.fixture
def sop_directory(tmp_path):
    return _write_sop(tmp_path / "source-sop")


@pytest.fixture
def manager(tmp_path, sop_directory):
    return RunManager(
        tmp_path / "analysis" / "runs",
        sop_directory=sop_directory,
        clock=lambda: FIXED_NOW,
    )


def test_run_ids_start_at_one_and_survive_manager_restart(manager):
    first = manager.create_run()
    restarted = RunManager(
        manager.root,
        sop_directory=manager.sop_directory,
        clock=lambda: FIXED_NOW,
    )
    second = restarted.create_run()

    assert first.run_id == "NX-20261116-001"
    assert second.run_id == "NX-20261116-002"


def test_run_id_date_uses_asia_kolkata_timezone(tmp_path, sop_directory):
    clock = lambda: datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc)
    manager = RunManager(tmp_path / "runs", sop_directory=sop_directory, clock=clock)

    assert manager.create_run().run_id == "NX-20261116-001"


def test_concurrent_run_creation_allocates_unique_persistent_ids(manager):
    with ThreadPoolExecutor(max_workers=12) as executor:
        runs = list(executor.map(lambda _: manager.create_run(), range(24)))

    run_ids = [run.run_id for run in runs]
    assert len(set(run_ids)) == 24
    assert set(run_ids) == {
        f"NX-20261116-{sequence:03d}" for sequence in range(1, 25)
    }


def test_failed_creation_does_not_reuse_allocated_sequence(manager, monkeypatch):
    def fail_copy(run_id, sop):
        raise OSError("fixture copy failure")

    monkeypatch.setattr(manager, "_copy_sop_resources", fail_copy)
    with pytest.raises(RunCreationError) as error:
        manager.create_run()
    assert error.value.run_id == "NX-20261116-001"
    failed = manager.get_run(error.value.run_id)
    assert failed.status == RunStatus.FAILED

    monkeypatch.undo()
    next_run = manager.create_run()
    assert next_run.run_id == "NX-20261116-002"


def test_run_layout_and_copied_sop_resources_are_exact(manager):
    metadata = manager.create_run()
    run_directory = manager.get_run_directory(metadata.run_id)

    assert (run_directory / "Stage_0").is_dir()
    assert (run_directory / "Stage_1").is_dir()
    assert (run_directory / "Stage_2").is_dir()
    assert not (run_directory / "final-result.json").exists()
    for filename in (SOP_PDF, "sop.yaml", "SHA256.txt"):
        assert (run_directory / "SOP" / filename).read_bytes() == (
            manager.sop_directory / filename
        ).read_bytes()
    copied_pdf_hash = hashlib.sha256(
        (run_directory / "SOP" / SOP_PDF).read_bytes()
    ).hexdigest()
    assert copied_pdf_hash == metadata.sop_sha256
    assert metadata.sop_id == "nexus_institutional_equity_trading_desk"
    assert metadata.sop_version == "6.0"


def test_approved_sop_pdf_is_accepted(manager):
    resources = manager.validate_sop()
    assert resources.sha256 == (
        "792d7a1766afbd512732aff7c470d83da98f716840747bf0b557adfa52e8ec05"
    )


def test_changed_sop_pdf_is_rejected_with_actionable_error(manager, caplog):
    pdf_path = manager.sop_directory / SOP_PDF
    pdf_path.write_bytes(pdf_path.read_bytes() + b"changed")

    with pytest.raises(SopValidationError, match="independently approved SHA-256"):
        manager.create_run()

    assert "Restore the approved committed SOP resource" in caplog.text
    assert not manager.root.exists()


def test_changed_pdf_and_both_sidecars_are_rejected(manager):
    pdf_path = manager.sop_directory / SOP_PDF
    pdf_path.write_bytes(b"substituted SOP v6.0 content")
    substituted_checksum = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    metadata_path = manager.sop_directory / "sop.yaml"
    metadata_path.write_text(
        metadata_path.read_text(encoding="utf-8").replace(
            "792D7A1766AFBD512732AFF7C470D83DA98F716840747BF0B557ADFA52E8EC05",
            substituted_checksum,
        ),
        encoding="utf-8",
    )
    checksum_path = manager.sop_directory / "SHA256.txt"
    checksum_path.write_text(
        checksum_path.read_text(encoding="utf-8").replace(
            "792D7A1766AFBD512732AFF7C470D83DA98F716840747BF0B557ADFA52E8EC05",
            substituted_checksum,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SopValidationError, match="independently approved SHA-256"):
        manager.create_run()
    assert not manager.root.exists()


def test_default_active_sop_resources_copy_to_temporary_run_root(tmp_path):
    manager = RunManager(tmp_path / "runs", clock=lambda: FIXED_NOW)
    metadata = manager.create_run()
    run_directory = manager.get_run_directory(metadata.run_id)

    assert manager.sop_directory == SOP_SOURCE.resolve()
    for filename in (SOP_PDF, "sop.yaml", "SHA256.txt"):
        assert (run_directory / "SOP" / filename).read_bytes() == (
            SOP_SOURCE / filename
        ).read_bytes()


def test_metadata_is_structured_timezone_aware_and_has_no_unknown_fields(manager):
    metadata = manager.create_run()
    path = manager.get_run_directory(metadata.run_id) / "run-metadata.json"
    content = json.loads(path.read_text(encoding="utf-8"))

    assert content["schema_version"] == "nexus_analysis_run_v1"
    assert content["status"] == "CREATED"
    assert content["current_stage"] is None
    assert content["stage_status"] == {
        "STAGE_0": "NOT_STARTED",
        "STAGE_1": "NOT_STARTED",
        "STAGE_2": "NOT_STARTED",
    }
    assert content["error"] is None
    for key in ("created_at_utc", "created_at_ist", "updated_at_utc", "updated_at_ist"):
        assert datetime.fromisoformat(content[key]).tzinfo is not None
    assert "created" in content["timestamps"]
    with pytest.raises(RunManagerError):
        manager.write_json_artifact(metadata.run_id, "run-metadata.json", {"status": "FAILED"})


def test_metadata_updates_are_atomic_and_preserve_existing_data(manager, monkeypatch):
    metadata = manager.create_run()
    metadata_path = manager.get_run_directory(metadata.run_id) / "run-metadata.json"
    before = metadata_path.read_bytes()

    def fail_replace(source, destination):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(run_manager_module.os, "replace", fail_replace)
    with pytest.raises(OSError):
        manager.update_run_status(metadata.run_id, RunStatus.RUNNING, current_stage="STAGE_0")

    assert metadata_path.read_bytes() == before
    assert not list(metadata_path.parent.glob(".run-metadata.json.tmp-*"))


def test_concurrent_metadata_updates_do_not_lose_status_events(manager):
    metadata = manager.create_run()
    updates = (
        ("STAGE_0", StageStatus.RUNNING),
        ("STAGE_1", StageStatus.SKIPPED),
        ("STAGE_2", StageStatus.COMPLETED),
    )
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(
            executor.map(
                lambda update: manager.update_stage_status(
                    metadata.run_id,
                    update[0],
                    update[1],
                ),
                updates * 8,
            )
        )

    final = manager.get_run(metadata.run_id)
    assert final.status == RunStatus.RUNNING
    assert "updated" in final.timestamps
    assert final.stage_status.STAGE_0 == StageStatus.RUNNING
    assert final.stage_status.STAGE_1 == StageStatus.SKIPPED
    assert final.stage_status.STAGE_2 == StageStatus.COMPLETED


def test_stage_statuses_and_complete_run_require_terminal_stages(manager):
    metadata = manager.create_run()
    for terminal_status in (RunStatus.COMPLETED, RunStatus.NO_TRADE):
        with pytest.raises(RunManagerError):
            manager.complete_run(metadata.run_id, terminal_status)

    manager.update_stage_status(metadata.run_id, "STAGE_0", StageStatus.COMPLETED)
    manager.mark_stage_skipped(metadata.run_id, "STAGE_1")
    manager.update_stage_status(metadata.run_id, "STAGE_2", StageStatus.COMPLETED)
    for terminal_status in (RunStatus.COMPLETED, RunStatus.NO_TRADE):
        completed = manager.complete_run(metadata.run_id, terminal_status)
        assert completed.status == terminal_status
        assert completed.current_stage is None


@pytest.mark.parametrize(
    "terminal_status",
    [RunStatus.COMPLETED, RunStatus.NO_TRADE, "COMPLETED", "NO_TRADE"],
)
def test_generic_run_status_update_rejects_terminal_success(manager, terminal_status):
    metadata = manager.create_run()
    with pytest.raises(ValueError, match="Use complete_run"):
        manager.update_run_status(metadata.run_id, terminal_status)
    assert manager.get_run(metadata.run_id).status == RunStatus.CREATED


def test_failure_and_incomplete_status_transitions_remain_supported(manager):
    metadata = manager.create_run()
    running = manager.update_run_status(
        metadata.run_id, RunStatus.RUNNING, current_stage="STAGE_0"
    )
    assert running.status == RunStatus.RUNNING
    assert running.stage_status.STAGE_0 == StageStatus.NOT_STARTED

    failed = manager.mark_run_failed(metadata.run_id, "test failure")
    assert failed.status == RunStatus.FAILED
    assert failed.error == "test failure"


def test_immutable_artifacts_are_validated_and_cannot_be_overwritten(manager):
    metadata = manager.create_run()
    path = manager.write_json_artifact(
        metadata.run_id, "Stage_0/evidence.json", {"value": 0}
    )
    assert manager.read_json_artifact(metadata.run_id, "Stage_0/evidence.json") == {
        "value": 0
    }
    with pytest.raises(ArtifactExistsError):
        manager.write_json_artifact(
            metadata.run_id, "Stage_0/evidence.json", {"value": 1}
        )
    assert json.loads(path.read_text(encoding="utf-8")) == {"value": 0}
    with pytest.raises(RunManagerError):
        manager.write_json_artifact(metadata.run_id, "bad.json", {"nan": float("nan")})
    assert not (manager.get_run_directory(metadata.run_id) / "bad.json").exists()


@pytest.mark.parametrize(
    "run_id",
    [
        "../outside",
        "NX-20261116-001/../../outside",
        "NX-20260230-001",
        "NX-20261116-1000",
    ],
)
def test_invalid_run_ids_are_rejected(manager, run_id):
    with pytest.raises(InvalidRunIdError):
        manager.get_run_directory(run_id)


def test_artifact_path_traversal_and_unknown_runs_are_rejected(manager):
    metadata = manager.create_run()
    with pytest.raises(RunManagerError):
        manager.write_json_artifact(metadata.run_id, "../outside.json", {})
    with pytest.raises(RunManagerError):
        manager._ensure_inside_root(manager.root.parent / "outside.json")
    with pytest.raises(RunNotFoundError):
        manager.get_run("NX-20261116-099")


def test_run_lock_rejects_a_second_concurrent_execution(manager):
    metadata = manager.create_run()
    with manager.lock_run(metadata.run_id):
        with pytest.raises(RunLockError):
            with manager.lock_run(metadata.run_id):
                pass

    def try_lock():
        with manager.lock_run(metadata.run_id):
            return True

    with manager.lock_run(metadata.run_id):
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(try_lock)
            with pytest.raises(RunLockError):
                future.result()


def test_missing_or_incorrect_sop_checksum_fails_creation_safely(tmp_path):
    root = tmp_path / "runs"
    with pytest.raises(SopValidationError):
        RunManager(root, sop_directory=tmp_path / "missing", clock=lambda: FIXED_NOW)
    assert not root.exists()

    incorrect_sop = _write_sop(tmp_path / "incorrect", valid_checksum=False)
    with pytest.raises(SopValidationError):
        RunManager(root, sop_directory=incorrect_sop, clock=lambda: FIXED_NOW)
    assert not root.exists()


def test_run_listing_filters_status_and_identifies_interrupted_and_incomplete(manager):
    created = manager.create_run()
    manager.update_run_status(created.run_id, RunStatus.RUNNING, current_stage="STAGE_0")
    orphan = manager.root / "NX-20261116-099"
    orphan.mkdir()

    runs = manager.list_runs()
    assert runs[0].run_id == orphan.name
    assert runs[0].incomplete is True
    interrupted = next(run for run in runs if run.run_id == created.run_id)
    assert interrupted.interrupted is True
    assert interrupted.status == RunStatus.RUNNING
    assert manager.list_runs(status=RunStatus.CREATED) == []
    assert [run.run_id for run in manager.list_runs(status=RunStatus.RUNNING)] == [
        created.run_id
    ]


def test_run_listing_does_not_mark_a_locked_running_run_as_interrupted(manager):
    metadata = manager.create_run()
    with manager.lock_run(metadata.run_id):
        manager.update_run_status(
            metadata.run_id, RunStatus.RUNNING, current_stage="STAGE_0"
        )
        listed = manager.list_runs()
        assert listed[0].interrupted is False


def test_artifact_listing_does_not_expose_lock_files(manager):
    metadata = manager.create_run()
    manager.write_json_artifact(metadata.run_id, "Stage_1/raw.json", {"data": []})
    names = {item.name for item in manager.list_artifacts(metadata.run_id)}
    assert "run-metadata.json" in names
    assert "SOP/sop.yaml" in names
    assert "Stage_1/raw.json" in names
    assert not any(name.startswith(".") for name in names)


def test_settings_support_analysis_path_from_environment(monkeypatch, tmp_path):
    from app.config import Settings

    monkeypatch.setenv("ANALYSIS_RUNS_PATH", str(tmp_path / "custom-runs"))
    config = Settings.from_env()
    assert config.analysis_runs_path == (tmp_path / "custom-runs").resolve()


def test_automation_api_create_list_get_artifacts_and_health(monkeypatch, tmp_path):
    test_settings = replace(
        settings,
        analysis_runs_path=tmp_path / "api-runs",
        kite_api_key="",
        kite_api_secret="",
        kite_access_token="",
    )
    monkeypatch.setattr("app.main.settings", test_settings)

    with TestClient(app) as client:
        created_response = client.post("/automation/runs")
        assert created_response.status_code == 201
        created = created_response.json()
        run_id = created["run_id"]

        assert "kite_api_key" not in created
        assert "kite_api_secret" not in created
        assert client.get(f"/automation/runs/{run_id}").json()["status"] == "CREATED"
        listing = client.get("/automation/runs?status=CREATED&limit=5").json()
        assert [run["run_id"] for run in listing] == [run_id]
        artifacts = client.get(f"/automation/runs/{run_id}/artifacts").json()
        assert artifacts["run_id"] == run_id
        assert {item["name"] for item in artifacts["artifacts"]} >= {
            "SOP/sop.yaml",
            "SOP/SHA256.txt",
        }
        assert client.get("/automation/health").json() == {
            "status": "READY",
            "sop_valid": True,
            "storage_available": True,
        }
        assert client.get("/automation/runs/NX-20261116-099").status_code == 404
        assert client.get("/automation/runs/not-a-run").status_code == 422
        assert client.get("/automation/runs?limit=101").status_code == 422


def _automation_request(client_host=None, headers=None):
    encoded_headers = [
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/automation/runs/test/stage0/analyze",
            "headers": encoded_headers,
            "client": (client_host, 50000) if client_host else None,
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "192.168.1.25", "169.254.10.20"],
)
def test_automation_authorization_allows_local_private_and_link_local(
    monkeypatch, host
):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    _private_automation_client(_automation_request(host))


def test_automation_authorization_allows_exact_tailscale_proxy(monkeypatch):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    _private_automation_client(_automation_request("100.77.238.66"))


@pytest.mark.parametrize("host", ["100.77.238.67", "8.8.8.8"])
def test_automation_authorization_rejects_unlisted_cgnat_and_public_ips(
    monkeypatch, host
):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    with pytest.raises(HTTPException) as error:
        _private_automation_client(_automation_request(host))
    assert error.value.status_code == 403


def test_automation_authorization_rejects_malformed_proxy_configuration(
    monkeypatch,
):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66,not-an-ip")
    with pytest.raises(HTTPException) as error:
        _private_automation_client(_automation_request("127.0.0.1"))
    assert error.value.status_code == 503


@pytest.mark.parametrize("host", [None, "not-an-ip"])
def test_automation_authorization_rejects_missing_or_invalid_client_address(
    monkeypatch, host
):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    with pytest.raises(HTTPException) as error:
        _private_automation_client(_automation_request(host))
    assert error.value.status_code == 403


def test_automation_authorization_ignores_forwarded_headers(monkeypatch):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    request = _automation_request(
        "8.8.8.8",
        headers={
            "X-Forwarded-For": "127.0.0.1",
            "X-Real-IP": "127.0.0.1",
            "Forwarded": "for=127.0.0.1",
        },
    )
    with pytest.raises(HTTPException) as error:
        _private_automation_client(request)
    assert error.value.status_code == 403


def test_stage0_analysis_route_enforces_actual_client_authorization(monkeypatch):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    route_app = FastAPI()
    route_app.include_router(automation_router)

    with TestClient(route_app, client=("100.77.238.66", 50000)) as trusted_client:
        trusted_response = trusted_client.post(
            "/automation/runs/NX-20261116-999/stage0/analyze"
        )
    assert trusted_response.status_code == 503
    assert trusted_response.json()["detail"] == "Automation subsystem is unavailable."

    with TestClient(route_app, client=("100.77.238.67", 50000)) as unlisted_client:
        unlisted_response = unlisted_client.post(
            "/automation/runs/NX-20261116-999/stage0/analyze",
            headers={
                "X-Forwarded-For": "127.0.0.1",
                "X-Real-IP": "127.0.0.1",
                "Forwarded": "for=127.0.0.1",
            },
        )
    assert unlisted_response.status_code == 403
