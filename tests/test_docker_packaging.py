from pathlib import Path
import tomllib

import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_container_packages_canonical_scanner_and_persistent_storage():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    service = compose["services"]["nexus-mobile"]
    build = service["build"]
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert build["additional_contexts"]["kite_scanner"] == (
        "${KITE_SCANNER_BUILD_CONTEXT:-../kite-scanner}"
    )
    assert "COPY --from=kite_scanner kite_scanner/ ./kite_scanner/" in dockerfile
    assert "kite_scanner*" in project["tool"]["setuptools"]["packages"]["find"]["include"]
    assert "stocks.json" in project["tool"]["setuptools"]["package-data"]["kite_scanner"]
    assert "USER 10001:10001" in dockerfile
    assert service["read_only"] is True
    assert any(entry.startswith("/tmp:") for entry in service["tmpfs"])
    assert any(
        "/var/lib/nexus-mobile/analysis/runs" in volume
        for volume in service["volumes"]
    )
    assert len(service["ports"]) == 1


def test_production_compose_preserves_stage0_reasoning_secret():
    compose = yaml.safe_load(
        (ROOT / "deploy" / "compose.production.yaml").read_text(encoding="utf-8")
    )
    service = compose["services"]["nexus-mobile"]

    assert "openai_api_key" in service["secrets"]
    assert compose["secrets"]["openai_api_key"]["file"] == (
        "/opt/nexus-mobile/secrets/openai_api_key.txt"
    )
