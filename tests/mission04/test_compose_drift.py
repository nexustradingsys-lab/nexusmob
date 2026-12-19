import json
import subprocess

import pytest

from tools import mission04_compose_drift as diagnostic


SECRET_VALUE = "do-not-print-this-test-secret"
IMAGE_ID = "sha256:" + ("1" * 64)
RUNNING_HASH = "a" * 64
CURRENT_HASH = "b" * 64


def image_config():
    return {
        "Cmd": ["python", "-m", "app"],
        "Entrypoint": None,
        "WorkingDir": "/opt/nexus-mobile",
        "User": "1000:1000",
        "Env": ["IMAGE_DEFAULT=kept", "HOST=0.0.0.0"],
        "Healthcheck": {
            "Test": ["CMD-SHELL", "check service"],
            "Interval": 30_000_000_000,
            "Timeout": 5_000_000_000,
            "StartPeriod": 10_000_000_000,
            "Retries": 3,
        },
    }


def container_inspect():
    return {
        "Id": "c" * 64,
        "Name": "/nexus-mobile",
        "Image": IMAGE_ID,
        "Created": "2026-12-05T18:06:37Z",
        "RestartCount": 0,
        "Config": {
            "Image": "nexus-mobile:candidate-20261205",
            "Cmd": ["python", "-m", "app"],
            "Entrypoint": None,
            "WorkingDir": "/opt/nexus-mobile",
            "User": "1000:1000",
            "Env": [
                "HOST=0.0.0.0",
                "PORT=8000",
                "IMAGE_DEFAULT=kept",
                "KITE_API_SECRET=" + SECRET_VALUE,
            ],
            "Labels": {
                "com.docker.compose.project": "nexus-mobile",
                "com.docker.compose.service": "nexus-mobile",
                "com.docker.compose.project.working_dir": "/opt/nexus-mobile",
                "com.docker.compose.project.config_files": (
                    "/opt/nexus-mobile/compose.option-a.yaml"
                ),
                "com.docker.compose.config-hash": RUNNING_HASH,
                "app.role": "api",
            },
            "Healthcheck": image_config()["Healthcheck"],
        },
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "ReadonlyRootfs": True,
            "CapAdd": [],
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Tmpfs": {"/tmp": "rw,size=64m,mode=1777"},
            "PortBindings": {
                "8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8000"}]
            },
        },
        "Mounts": [
            {
                "Type": "volume",
                "Name": "nexus-data",
                "Source": "/var/lib/docker/volumes/nexus-data/_data",
                "Destination": "/app/data",
                "RW": True,
            },
            {
                "Type": "bind",
                "Source": "/opt/nexus-mobile/archive",
                "Destination": "/app/archive",
                "RW": False,
            },
            {
                "Type": "bind",
                "Source": "/opt/nexus-mobile/private/secret",
                "Destination": "/run/secrets/kite_auth",
                "RW": False,
            },
        ],
        "NetworkSettings": {
            "Networks": {
                "nexus-net": {
                    "Aliases": ["nexus-mobile", "service-alias", "c" * 12]
                }
            }
        },
        "State": {
            "Status": "running",
            "Health": {"Status": "healthy"},
        },
    }


def compose_model():
    return {
        "services": {
            "nexus-mobile": {
                "image": "nexus-mobile:candidate-20261205",
                "environment": {
                    "HOST": "0.0.0.0",
                    "PORT": "8000",
                    "KITE_API_SECRET": SECRET_VALUE,
                },
                "volumes": [
                    {
                        "type": "volume",
                        "source": "nexus-data-volume",
                        "target": "/app/data",
                    },
                    {
                        "type": "bind",
                        "source": "/opt/nexus-mobile/archive",
                        "target": "/app/archive",
                        "read_only": True,
                    },
                ],
                "secrets": [
                    {"source": "kite_auth", "target": "/run/secrets/kite_auth"}
                ],
                "networks": {
                    "nexus_network": {"aliases": ["service-alias"]}
                },
                "ports": [
                    {
                        "target": 8000,
                        "published": "8000",
                        "protocol": "tcp",
                        "host_ip": "0.0.0.0",
                    }
                ],
                "restart": "unless-stopped",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "tmpfs": ["/tmp:size=64m,mode=1777"],
                "labels": {"app.role": "api"},
            }
        },
        "volumes": {"nexus-data-volume": {"name": "nexus-data"}},
        "secrets": {
            "kite_auth": {"file": "/opt/nexus-mobile/private/secret"}
        },
        "networks": {"nexus_network": {"name": "nexus-net"}},
    }


def compare(container=None, model=None, **overrides):
    kwargs = {
        "current_image_config": image_config(),
        "current_image_id": IMAGE_ID,
        "compose_hash": CURRENT_HASH,
        "compose_files": ["/opt/nexus-mobile/compose.option-a.yaml"],
        "project_directory": "/opt/nexus-mobile",
        "project_name": "nexus-mobile",
    }
    kwargs.update(overrides)
    return diagnostic.compare_configuration(
        container or container_inspect(),
        model or compose_model(),
        **kwargs,
    )


def test_image_defaults_and_normalized_runtime_fields_match():
    result = compare(compose_hash=RUNNING_HASH)

    for field in (
        "image_reference",
        "image_id",
        "command",
        "entrypoint",
        "working_directory",
        "user",
        "volumes_and_bind_mounts",
        "secret_mount_paths_targets_read_only",
        "networks_and_aliases",
        "port_bindings",
        "restart_policy",
        "read_only_root_filesystem",
        "cap_add",
        "cap_drop",
        "security_opt",
        "tmpfs",
        "healthcheck",
        "user_defined_labels",
        "compose_project_label",
        "compose_service_label",
        "compose_working_directory_label",
        "compose_file_label_order",
        "compose_config_hash",
    ):
        assert result["fields"][field] == "MATCH", field
    assert result["environment_allowlist"]["HOST"]["status"] == "MATCH"
    assert result["environment_allowlist"]["PORT"]["status"] == "MATCH"
    assert result["image_details"]["running_image_id"] == IMAGE_ID


def test_material_differences_are_reported_without_command_contents():
    container = container_inspect()
    container["Config"]["Env"][0] = "HOST=127.0.0.1"
    container["Mounts"][1]["RW"] = True
    container["HostConfig"]["RestartPolicy"]["Name"] = "no"
    container["Config"]["Cmd"] = ["dangerous", "private-argument"]

    result = compare(container=container)
    assert result["environment_allowlist"]["HOST"]["status"] == "DIFFER"
    assert result["fields"]["volumes_and_bind_mounts"] == "DIFFER"
    assert result["fields"]["restart_policy"] == "DIFFER"
    assert result["fields"]["command"] == "DIFFER"
    assert "private-argument" not in json.dumps(result)


def test_missing_image_is_indeterminate_for_image_defaults():
    result = compare(current_image_config=None, current_image_id=None)

    assert result["fields"]["image_id"] == "INDETERMINATE"
    assert result["fields"]["command"] == "INDETERMINATE"
    assert result["fields"]["working_directory"] == "INDETERMINATE"
    assert result["environment_allowlist"]["HOST"]["status"] == "MATCH"
    assert (
        result["environment_allowlist"]["MISSION04_CALENDAR_PATH"]["status"]
        == "INDETERMINATE"
    )


def test_scalar_compose_command_is_one_argument_not_shell_split():
    assert diagnostic._argv("python -m app") == ("python -m app",)


def test_absent_optional_healthcheck_and_mounts_match_when_absent():
    container = container_inspect()
    container["Config"]["Healthcheck"] = None
    container["Mounts"] = []
    model = compose_model()
    service = model["services"]["nexus-mobile"]
    service.pop("volumes")
    service.pop("secrets")
    model["secrets"] = {}
    image = image_config()
    image["Healthcheck"] = None

    result = compare(container=container, model=model, current_image_config=image)

    assert result["fields"]["healthcheck"] == "MATCH"
    assert result["fields"]["volumes_and_bind_mounts"] == "MATCH"
    assert result["fields"]["secret_mount_paths_targets_read_only"] == "MATCH"


def test_secret_environment_and_healthcheck_contents_are_not_emitted():
    result = compare()
    rendered = json.dumps(result)

    assert SECRET_VALUE not in rendered
    assert "KITE_API_SECRET" not in rendered
    assert "check service" not in rendered
    assert result["environment_outside_allowlist"] == "NOT_COMPARED_OR_REPORTED"
    assert result["healthcheck_command_contents"] == "NOT_REPORTED"
    assert result["secret_mount_details"]["secret_contents"] == "NEVER_READ"


def test_missing_compose_labels_fail_before_render():
    container = container_inspect()
    container["Config"]["Labels"] = {}

    with pytest.raises(diagnostic.DiagnosticError, match="compose_service_label_missing"):
        compare(container=container)


def test_missing_recorded_file_metadata_is_indeterminate():
    container = container_inspect()
    del container["Config"]["Labels"]["com.docker.compose.project.config_files"]
    result = compare(container=container)

    assert result["fields"]["compose_file_label_order"] == "INDETERMINATE"


def test_malformed_json_is_reported_without_echoing_input():
    with pytest.raises(diagnostic.DiagnosticError, match="malformed_json"):
        diagnostic.decode_json('{"secret":"' + SECRET_VALUE)


def test_read_only_collection_handles_missing_local_image():
    container_json = json.dumps([container_inspect()])
    model_json = json.dumps(compose_model())
    calls = []

    def fake_runner(command, *, text, capture_output, check):
        assert text is True and capture_output is True and check is False
        calls.append(tuple(command))
        if command[:3] == ["docker", "inspect", "--type"]:
            return subprocess.CompletedProcess(command, 0, container_json, "")
        if command[-3:] == ["config", "--format", "json"]:
            return subprocess.CompletedProcess(command, 0, model_json, "")
        if command[-3:] == ["config", "--hash", "nexus-mobile"]:
            return subprocess.CompletedProcess(command, 0, "nexus-mobile " + CURRENT_HASH, "")
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 1, "", SECRET_VALUE)
        if command[:3] == ["docker", "compose", "version"]:
            return subprocess.CompletedProcess(command, 0, "2.40.3", "")
        raise AssertionError("unexpected command")

    result = diagnostic.collect_diagnostic(
        container_name="nexus-mobile",
        project_directory="/opt/nexus-mobile",
        project_name="nexus-mobile",
        compose_files=["/opt/nexus-mobile/compose.option-a.yaml"],
        runner=fake_runner,
    )
    serialized = json.dumps(result)

    assert result["fields"]["image_id"] == "INDETERMINATE"
    assert result["render_scope"] == "CURRENT_RESOLVED_MODEL_ONLY"
    assert SECRET_VALUE not in serialized
    assert all(call[0] == "docker" for call in calls)
    assert not any(
        any(operation in call for operation in ("up", "down", "restart", "rm", "pull", "build"))
        for call in calls
    )


def test_collection_rejects_malformed_compose_json():
    def fake_runner(command, *, text, capture_output, check):
        assert text is True and capture_output is True and check is False
        if command[:3] == ["docker", "inspect", "--type"]:
            return subprocess.CompletedProcess(command, 0, json.dumps([container_inspect()]), "")
        return subprocess.CompletedProcess(command, 0, "not json " + SECRET_VALUE, "")

    with pytest.raises(diagnostic.DiagnosticError, match="malformed_json"):
        diagnostic.collect_diagnostic(
            container_name="nexus-mobile",
            project_directory="/opt/nexus-mobile",
            project_name="nexus-mobile",
            compose_files=["/opt/nexus-mobile/compose.option-a.yaml"],
            runner=fake_runner,
        )


def test_acknowledgement_is_required_before_any_command(monkeypatch, capsys):
    def forbidden(**kwargs):
        assert not kwargs
        raise AssertionError("commands must not run without acknowledgement")

    monkeypatch.setattr(diagnostic, "collect_diagnostic", forbidden)
    with pytest.raises(SystemExit) as exc_info:
        diagnostic.main(
            [
                "--container",
                "nexus-mobile",
                "--project-directory",
                "/opt/nexus-mobile",
                "--compose-file",
                "/opt/nexus-mobile/compose.option-a.yaml",
            ]
        )
    assert exc_info.value.code == 2
    assert SECRET_VALUE not in capsys.readouterr().err
