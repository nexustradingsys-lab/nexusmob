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

    assert build["context"] == "."
    assert "additional_contexts" not in build
    assert "COPY kite_scanner ./kite_scanner" in dockerfile
    assert (ROOT / "kite_scanner" / "intraday_scanner.py").is_file()
    assert (ROOT / "kite_scanner" / "intraday_archive.py").is_file()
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

    assert service["user"] == "10001:10001"
    assert service["read_only"] is True
    assert any(entry.startswith("/tmp:") for entry in service["tmpfs"])
    assert {"kite_api_key", "kite_api_secret"} <= set(service["secrets"])
    assert "openai_api_key" in service["secrets"]
    assert compose["secrets"]["openai_api_key"]["file"] == (
        "/opt/nexus-mobile/secrets/openai_api_key.txt"
    )
    assert "mission04_diagnostic_operator_token" in service["secrets"]
    assert compose["secrets"]["mission04_diagnostic_operator_token"]["file"] == (
        "/opt/nexus-mobile/secrets/mission04_diagnostic_operator_token.txt"
    )
    assert any(volume.startswith("kite-auth:") for volume in service["volumes"])
    assert compose["volumes"]["kite-auth"]["name"] == "nexus-mobile-kite-auth"


def test_image_includes_only_the_mission04_calendar_files():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    calendar_paths = (
        "data/mission04/nse_equity_derivatives_calendar_2026.json",
        "data/mission04/nse_trading_calendar_2027.json",
    )

    assert "data/**" in dockerignore
    assert "!data/mission04/" in dockerignore
    assert "data/mission04/**" in dockerignore
    for path in calendar_paths:
        assert f"!{path}" in dockerignore
        assert path in dockerfile


def test_image_uses_an_immutable_python_base_image():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM python:3.12-slim@sha256:" in dockerfile


def test_mission04_diagnostic_override_adds_only_diagnostic_and_telegram_secrets():
    compose = yaml.safe_load(
        (ROOT / "deploy" / "compose.mission04-diagnostic.override.yaml").read_text(
            encoding="utf-8"
        )
    )

    assert set(compose) == {"services", "secrets"}
    assert compose["services"]["nexus-mobile"] == {
        "secrets": [
            "mission04_diagnostic_operator_token",
            "telegram_bot_token",
            "telegram_chat_id",
        ]
    }
    assert compose["secrets"]["mission04_diagnostic_operator_token"]["file"] == (
        "/opt/nexus-mobile/secrets/mission04_diagnostic_operator_token.txt"
    )
    assert compose["secrets"]["telegram_bot_token"]["file"] == (
        "/opt/nexus-mobile/secrets/telegram_bot_token.txt"
    )
    assert compose["secrets"]["telegram_chat_id"]["file"] == (
        "/opt/nexus-mobile/secrets/telegram_chat_id.txt"
    )


def test_mission04_production_override_requires_an_explicit_release_image():
    compose = yaml.safe_load(
        (ROOT / "deploy" / "compose.option-a.mission04.override.yaml").read_text(
            encoding="utf-8"
        )
    )
    service = compose["services"]["nexus-mobile"]

    assert service["image"] == (
        "${MISSION04_IMAGE:?Set the reviewed Mission 04 image}"
    )
    assert service["environment"]["MISSION04_CALENDAR_PATH"] == (
        "/opt/nexus-mobile/data/mission04/nse_equity_derivatives_calendar_2026.json"
    )
    assert {
        "type": "bind",
        "source": "/opt/nexus-mobile/calendars",
        "target": "/opt/nexus-mobile/data/mission04",
        "read_only": True,
    } in service["volumes"]


def test_mission04_worker_compose_service_starts_on_boot_and_is_paper_only():
    compose = yaml.safe_load(
        (
            ROOT
            / "deploy"
            / "compose.option-a.mission04.worker.override.yaml"
        ).read_text(encoding="utf-8")
    )
    service = compose["services"]["mission04-paper-worker"]

    assert "profiles" not in service
    assert service["restart"] == "unless-stopped"
    assert service["stop_grace_period"] == "5m"
    assert service["command"] == ["python", "-m", "app.mission04", "worker"]
    assert service["read_only"] is True
    assert "env_file" not in service
    assert service["healthcheck"] == {"disable": True}
    assert set(service["secrets"]) == {"kite_api_key", "kite_api_secret"}
    assert service["volumes"] == [
        {
            "type": "volume",
            "source": "kite-auth",
            "target": "/var/lib/nexus-mobile/auth",
            "read_only": True,
        },
        {
            "type": "volume",
            "source": "analysis-runs",
            "target": "/var/lib/nexus-mobile/analysis/runs",
        },
        {
            "type": "bind",
            "source": "/opt/nexus-mobile/calendars",
            "target": "/opt/nexus-mobile/data/mission04",
            "read_only": True,
        },
    ]


def test_mission05_worker_has_separate_ledger_and_shared_rate_limit():
    def worker(mission):
        path = ROOT / "deploy" / f"compose.option-a.mission{mission}.worker.override.yaml"
        return yaml.safe_load(path.read_text(encoding="utf-8"))["services"][f"mission{mission}-paper-worker"]

    mission04 = worker("04")
    mission05 = worker("05")
    assert mission05["restart"] == "unless-stopped"
    assert "profiles" not in mission05
    assert mission05["command"] == ["python", "-m", "app.mission05", "worker"]
    assert mission05["environment"]["MISSION05_DATABASE_PATH"] != mission04["environment"]["MISSION04_DATABASE_PATH"]
    assert mission05["environment"]["MISSION_KITE_QUOTE_LIMITER_PATH"] == mission04["environment"]["MISSION_KITE_QUOTE_LIMITER_PATH"]
    assert mission05["read_only"] is True
    assert mission05["volumes"] == mission04["volumes"]
