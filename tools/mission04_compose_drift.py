#!/usr/bin/env python3
"""Read-only comparison of a running container and a current Compose render."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any, Callable, Mapping, Sequence


SAFE_ENV_VALUES = frozenset(
    {
        "HOST",
        "PORT",
        "STAGE1_ARCHIVE_PATH",
        "ANALYSIS_RUNS_PATH",
        "MOBILE_AUTH_SESSION_PATH",
        "REQUEST_TIMEOUT_SECONDS",
        "MISSION04_DATABASE_PATH",
        "MISSION04_CALENDAR_PATH",
        "MISSION04_CALENDAR_MAX_AGE_SECONDS",
        "MISSION04_MASTER_MAX_AGE_SECONDS",
        "MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS",
        "MISSION04_PRICE_TICK",
        "MISSION04_QUOTE_CLOCK_SKEW_SECONDS",
        "MISSION04_MAX_HISTORY_RANGE_SECONDS",
        "MISSION04_CANDLE_TIMESTAMP_SEMANTICS",
        "MISSION04_NAIVE_TIMESTAMP_TIMEZONE",
    }
)
SAFE_ENV_NAMES_ONLY = frozenset({"MISSION04_REGULAR_SESSION_SOURCE_REFERENCE"})
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)(ns|us|\u00b5s|ms|s|m|h)$")
_DURATION_SCALE = {
    "ns": 1,
    "us": 1_000,
    "\u00b5s": 1_000,
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
}


class DiagnosticError(RuntimeError):
    """A safe-to-report diagnostic failure without command output."""


def decode_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        raise DiagnosticError("malformed_json") from None


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), default=str)


def _status(live: Any, expected: Any, *, expected_known: bool = True) -> str:
    if not expected_known:
        return "INDETERMINATE"
    return "MATCH" if _canonical(live) == _canonical(expected) else "DIFFER"


def _path(value: Any) -> str:
    if value is None or value == "":
        return ""
    return os.path.normpath(str(value))


def _argv(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    return (str(value),)


def _env_map(value: Any) -> dict[str, str | None]:
    if isinstance(value, Mapping):
        return {
            str(key): None if item is None else str(item)
            for key, item in value.items()
        }
    result: dict[str, str | None] = {}
    for item in value or ():
        key, separator, content = str(item).partition("=")
        result[key] = content if separator else None
    return result


def _volume_name(source: str, definitions: Mapping[str, Any]) -> str:
    definition = definitions.get(source, {})
    if isinstance(definition, Mapping) and definition.get("name"):
        return str(definition["name"])
    return source


def _parse_short_volume(value: str) -> dict[str, Any]:
    parts = value.split(":")
    if len(parts) < 2:
        return {"type": "volume", "source": "", "target": parts[0]}
    source, target, *modes = parts
    mode = modes[-1] if modes else ""
    kind = (
        "bind"
        if source.startswith(("/", "./", "../", "~"))
        else "volume"
    )
    return {
        "type": kind,
        "source": source,
        "target": target,
        "read_only": "ro" in mode.split(","),
    }


def normalize_compose_volumes(
    service: Mapping[str, Any],
    definitions: Mapping[str, Any],
) -> tuple[tuple[str, str, str, bool], ...]:
    result = []
    for raw in service.get("volumes") or ():
        item = raw if isinstance(raw, Mapping) else _parse_short_volume(str(raw))
        kind = str(item.get("type") or "volume")
        source = str(item.get("source") or "")
        if kind == "volume":
            source = _volume_name(source, definitions)
        else:
            source = _path(source)
        target = str(item.get("target") or "")
        read_only = bool(item.get("read_only", False))
        result.append((kind, source, target, read_only))
    return tuple(sorted(result))


def normalize_runtime_volumes(
    mounts: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, str, str, bool], ...]:
    result = []
    for mount in mounts:
        target = str(mount.get("Destination") or "")
        if target.startswith("/run/secrets/"):
            continue
        kind = str(mount.get("Type") or "")
        source = (
            str(mount.get("Name") or "")
            if kind == "volume"
            else _path(mount.get("Source"))
        )
        result.append(
            (kind, source, target, not bool(mount.get("RW", False)))
        )
    return tuple(sorted(result))


def normalize_compose_secrets(
    service: Mapping[str, Any],
    definitions: Mapping[str, Any],
) -> tuple[tuple[str, str, bool], ...]:
    result = []
    for raw in service.get("secrets") or ():
        item = {"source": raw} if isinstance(raw, str) else raw
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("source") or "")
        definition = definitions.get(name, {})
        source = (
            str(definition.get("file") or "")
            if isinstance(definition, Mapping)
            else ""
        )
        target = str(item.get("target") or f"/run/secrets/{name}")
        result.append((_path(source), target, True))
    return tuple(sorted(result))


def normalize_runtime_secrets(
    mounts: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, str, bool], ...]:
    return tuple(
        sorted(
            (
                _path(mount.get("Source")),
                str(mount.get("Destination") or ""),
                not bool(mount.get("RW", False)),
            )
            for mount in mounts
            if str(mount.get("Destination") or "").startswith("/run/secrets/")
        )
    )


def normalize_networks(
    service_name: str,
    service: Mapping[str, Any],
    definitions: Mapping[str, Any],
    container_name: str,
    *,
    implicit_default_name: str | None = None,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    configured = service.get("networks")
    if not configured and implicit_default_name:
        configured = {implicit_default_name: {}}
    result = []
    for key, raw in (configured or {}).items():
        options = raw if isinstance(raw, Mapping) else {}
        definition = definitions.get(key, {})
        actual_name = (
            str(definition.get("name") or key)
            if isinstance(definition, Mapping)
            else str(key)
        )
        aliases = set(str(alias) for alias in (options.get("aliases") or ()))
        aliases.add(service_name)
        if container_name:
            aliases.add(container_name)
        result.append((actual_name, tuple(sorted(aliases))))
    return tuple(sorted(result))


def normalize_runtime_networks(
    networks: Mapping[str, Any],
    *,
    service_name: str,
    container_name: str,
    container_id: str,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    result = []
    for name, options in (networks or {}).items():
        aliases = {
            str(alias)
            for alias in ((options or {}).get("Aliases") or ())
            if str(alias) != container_id[:12]
            and (str(alias) != container_name or str(alias) == service_name)
        }
        result.append((str(name), tuple(sorted(aliases))))
    return tuple(sorted(result))


def _port_number(value: Any) -> str:
    return "" if value is None else str(value)


def normalize_compose_ports(service: Mapping[str, Any]) -> tuple[tuple[str, str, str, str, str], ...]:
    result = []
    for port in service.get("ports") or ():
        if not isinstance(port, Mapping):
            continue
        result.append(
            (
                _port_number(port.get("target")),
                str(port.get("protocol") or "tcp"),
                _port_number(port.get("published")),
                str(port.get("host_ip") or "0.0.0.0"),
                str(port.get("mode") or "ingress"),
            )
        )
    return tuple(sorted(result))


def normalize_runtime_ports(host_config: Mapping[str, Any]) -> tuple[tuple[str, str, str, str, str], ...]:
    result = []
    bindings = host_config.get("PortBindings") or {}
    for target, entries in bindings.items():
        port, separator, protocol = str(target).partition("/")
        for binding in entries or ():
            result.append(
                (
                    port,
                    protocol if separator else "tcp",
                    _port_number((binding or {}).get("HostPort")),
                    str((binding or {}).get("HostIp") or "0.0.0.0"),
                    "ingress",
                )
            )
    return tuple(sorted(result))


def _tmpfs_options(value: Any) -> tuple[tuple[str, str], ...]:
    def normalized_options(raw: Any) -> str:
        options = sorted(
            item
            for item in str(raw or "").split(",")
            if item and item not in {"rw"}
        )
        return ",".join(options)

    if isinstance(value, Mapping):
        return tuple(
            sorted(
                (str(path), normalized_options(options))
                for path, options in value.items()
            )
        )
    result = []
    for item in value or ():
        raw = str(item)
        path, separator, options = raw.partition(":")
        result.append((path, normalized_options(options if separator else "")))
    return tuple(sorted(result))


def _duration_ns(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    match = _DURATION_RE.fullmatch(str(value).strip())
    if not match:
        return None
    return int(float(match.group(1)) * _DURATION_SCALE[match.group(2)])


def normalize_healthcheck(value: Any) -> Any:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return "UNRECOGNIZED"
    if value.get("disable") is True or value.get("Disable") is True:
        return None
    test = value.get("test", value.get("Test"))
    if test == ["NONE"] or test == ("NONE",):
        return None
    durations = {}
    for lower, upper in (
        ("interval", "Interval"),
        ("timeout", "Timeout"),
        ("start_period", "StartPeriod"),
        ("start_interval", "StartInterval"),
    ):
        raw = value.get(lower, value.get(upper))
        durations[lower] = _duration_ns(raw)
    retries = value.get("retries", value.get("Retries"))
    return {
        "test": _argv(test),
        **durations,
        "retries": None if retries is None else int(retries),
    }


def _health_value(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else None


def _healthcheck_public(value: Any) -> dict[str, Any]:
    if value is None:
        return {"enabled": False}
    if not isinstance(value, Mapping):
        return {"enabled": "unknown", "configuration": "UNRECOGNIZED"}
    return {
        "enabled": True,
        "command": "redacted" if value.get("test") is not None else "not_set",
        "interval_ns": value.get("interval"),
        "timeout_ns": value.get("timeout"),
        "start_period_ns": value.get("start_period"),
        "start_interval_ns": value.get("start_interval"),
        "retries": value.get("retries"),
    }


def _service_user(
    service: Mapping[str, Any],
    image_config: Mapping[str, Any] | None,
) -> tuple[str | None, bool]:
    if "user" in service and service.get("user") is not None:
        return str(service["user"]), True
    if image_config is None:
        return None, False
    return str(image_config.get("User") or ""), True


def _effective_service_value(
    service: Mapping[str, Any],
    field: str,
    image_config: Mapping[str, Any] | None,
    image_field: str,
) -> tuple[Any, bool]:
    if field in service and service.get(field) is not None:
        return service[field], True
    if image_config is None:
        return None, False
    return image_config.get(image_field), True


def _compose_labels(service: Mapping[str, Any]) -> dict[str, str]:
    labels = service.get("labels") or {}
    if isinstance(labels, Mapping):
        return {str(key): str(value) for key, value in labels.items()}
    result = {}
    for entry in labels:
        key, separator, value = str(entry).partition("=")
        result[key] = value if separator else ""
    return result


def _labels_from_container(container: Mapping[str, Any]) -> dict[str, str]:
    value = (container.get("Config", {}).get("Labels") or {})
    return {str(key): str(item) for key, item in value.items()}


def _normalized_labels(labels: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (str(key), str(value))
            for key, value in labels.items()
            if not key.startswith("com.docker.compose.")
        )
    )


def _format_path_list(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(_path(item) for item in str(value).split(",") if item)


def compare_configuration(
    container: Mapping[str, Any],
    compose_model: Mapping[str, Any],
    *,
    current_image_config: Mapping[str, Any] | None,
    current_image_id: str | None,
    compose_hash: str | None,
    compose_files: Sequence[str],
    project_directory: str,
    project_name: str,
) -> dict[str, Any]:
    live_config = container.get("Config") or {}
    host = container.get("HostConfig") or {}
    labels = _labels_from_container(container)
    service_name = labels.get("com.docker.compose.service")
    if not service_name:
        raise DiagnosticError("compose_service_label_missing")
    service = (compose_model.get("services") or {}).get(service_name)
    if not isinstance(service, Mapping):
        raise DiagnosticError("compose_service_not_in_current_render")

    volume_defs = compose_model.get("volumes") or {}
    secret_defs = compose_model.get("secrets") or {}
    network_defs = compose_model.get("networks") or {}
    mounts = container.get("Mounts") or ()
    container_name = str(container.get("Name") or "").lstrip("/")
    container_id = str(container.get("Id") or "")

    result: dict[str, Any] = {
        "service": service_name,
        "project": labels.get("com.docker.compose.project"),
        "render_scope": "CURRENT_RESOLVED_MODEL_ONLY",
        "original_env_file_arguments": "NOT_STORED_IN_CONTAINER_LABELS",
        "fields": {},
        "environment_allowlist": {},
    }

    def field(name: str, live: Any, expected: Any, *, known: bool = True) -> None:
        result["fields"][name] = _status(live, expected, expected_known=known)

    field("image_reference", live_config.get("Image"), service.get("image"))
    field(
        "image_id",
        container.get("Image"),
        current_image_id,
        known=current_image_id is not None,
    )
    result["image_details"] = {
        "running_reference": live_config.get("Image"),
        "current_render_reference": service.get("image"),
        "running_image_id": container.get("Image"),
        "current_local_image_id": current_image_id,
    }

    for service_field, runtime_field, image_field in (
        ("command", "Cmd", "Cmd"),
        ("entrypoint", "Entrypoint", "Entrypoint"),
    ):
        expected, known = _effective_service_value(
            service, service_field, current_image_config, image_field
        )
        field(
            service_field,
            _argv(live_config.get(runtime_field)),
            _argv(expected),
            known=known,
        )

    expected_workdir, workdir_known = _effective_service_value(
        service, "working_dir", current_image_config, "WorkingDir"
    )
    field(
        "working_directory",
        str(live_config.get("WorkingDir") or ""),
        str(expected_workdir or ""),
        known=workdir_known,
    )
    expected_user, user_known = _service_user(service, current_image_config)
    field("user", str(live_config.get("User") or ""), expected_user, known=user_known)
    result["execution_context"] = {
        "running_working_directory": str(live_config.get("WorkingDir") or ""),
        "current_render_working_directory": str(expected_workdir or ""),
        "running_user": str(live_config.get("User") or ""),
        "current_render_user": expected_user,
        "command_values": "NOT_REPORTED",
    }

    actual_env = _env_map(live_config.get("Env") or ())
    rendered_env = _env_map((current_image_config or {}).get("Env") or ())
    explicit_env = _env_map(service.get("environment") or {})
    rendered_env.update(explicit_env)
    for key, value in tuple(rendered_env.items()):
        if value is None:
            rendered_env.pop(key)
    env_values_known = current_image_config is not None
    for name in sorted(SAFE_ENV_VALUES | SAFE_ENV_NAMES_ONLY):
        actual, expected = actual_env.get(name), rendered_env.get(name)
        result["environment_allowlist"][name] = {
            "status": _status(
                actual,
                expected,
                expected_known=env_values_known or name in explicit_env,
            ),
            "live": actual if name in SAFE_ENV_VALUES else "value_not_reported",
            "current_render": expected if name in SAFE_ENV_VALUES else "value_not_reported",
        }
    result["environment_outside_allowlist"] = "NOT_COMPARED_OR_REPORTED"

    live_volumes = normalize_runtime_volumes(mounts)
    expected_volumes = normalize_compose_volumes(service, volume_defs)
    field("volumes_and_bind_mounts", live_volumes, expected_volumes)
    result["mount_details"] = {
        "live": live_volumes,
        "current_render": expected_volumes,
    }

    live_secrets = normalize_runtime_secrets(mounts)
    expected_secrets = normalize_compose_secrets(service, secret_defs)
    field("secret_mount_paths_targets_read_only", live_secrets, expected_secrets)
    result["secret_mount_details"] = {
        "live": live_secrets,
        "current_render": expected_secrets,
        "secret_contents": "NEVER_READ",
    }

    explicit_networks = service.get("networks") or {}
    implicit_default = "default" if not explicit_networks and "default" in network_defs else None
    expected_networks = normalize_networks(
        service_name,
        service,
        network_defs,
        str(service.get("container_name") or ""),
        implicit_default_name=implicit_default,
    )
    actual_networks = normalize_runtime_networks(
        container.get("NetworkSettings", {}).get("Networks") or {},
        service_name=service_name,
        container_name=container_name,
        container_id=container_id,
    )
    field("networks_and_aliases", actual_networks, expected_networks)
    result["network_details"] = {
        "live": actual_networks,
        "current_render": expected_networks,
    }

    live_ports = normalize_runtime_ports(host)
    expected_ports = normalize_compose_ports(service)
    field("port_bindings", live_ports, expected_ports)
    field(
        "port_host_ip_bindings",
        tuple(sorted(row[3] for row in live_ports)),
        tuple(sorted(row[3] for row in expected_ports)),
    )
    result["port_details"] = {
        "live": tuple(
            (port, protocol, published, "<redacted>" if host_ip else "", mode)
            for port, protocol, published, host_ip, mode in live_ports
        ),
        "current_render": tuple(
            (port, protocol, published, "<redacted>" if host_ip else "", mode)
            for port, protocol, published, host_ip, mode in expected_ports
        ),
    }

    compose_restart = service.get("restart") or "no"
    deploy_restart = (service.get("deploy") or {}).get("restart_policy")
    if deploy_restart and not service.get("restart"):
        condition = deploy_restart.get("condition", "any")
        compose_restart = {
            "name": {
                "none": "no",
                "on-failure": "on-failure",
                "any": "always",
            }.get(condition, "unknown"),
            "maximum_retry_count": int(deploy_restart.get("max_attempts") or 0),
        }
        runtime_restart = host.get("RestartPolicy") or {}
        live_restart = {
            "name": runtime_restart.get("Name") or "no",
            "maximum_retry_count": int(runtime_restart.get("MaximumRetryCount") or 0),
        }
    else:
        runtime_restart = host.get("RestartPolicy") or {}
        live_restart = runtime_restart.get("Name") or "no"
    field("restart_policy", live_restart, compose_restart)
    result["restart_details"] = {
        "live": live_restart,
        "current_render": compose_restart,
    }

    field("read_only_root_filesystem", bool(host.get("ReadonlyRootfs")), bool(service.get("read_only", False)))
    result.setdefault("security_details", {})["read_only_root_filesystem"] = {
        "live": bool(host.get("ReadonlyRootfs")),
        "current_render": bool(service.get("read_only", False)),
    }
    for service_field, runtime_field in (
        ("cap_add", "CapAdd"),
        ("cap_drop", "CapDrop"),
        ("security_opt", "SecurityOpt"),
    ):
        live = tuple(sorted(str(item) for item in (host.get(runtime_field) or ())))
        expected = tuple(sorted(str(item) for item in (service.get(service_field) or ())))
        field(service_field, live, expected)
        result.setdefault("security_details", {})[service_field] = {
            "live": live,
            "current_render": expected,
        }

    live_tmpfs = _tmpfs_options(host.get("Tmpfs") or {})
    expected_tmpfs = _tmpfs_options(service.get("tmpfs") or {})
    field("tmpfs", live_tmpfs, expected_tmpfs)
    result["tmpfs_details"] = {
        "live": live_tmpfs,
        "current_render": expected_tmpfs,
    }

    expected_health, health_known = _effective_service_value(
        service, "healthcheck", current_image_config, "Healthcheck"
    )
    live_health = normalize_healthcheck(live_config.get("Healthcheck"))
    rendered_health = normalize_healthcheck(expected_health)
    field("healthcheck", live_health, rendered_health, known=health_known)
    field(
        "healthcheck_command",
        _health_value(live_health, "test"),
        _health_value(rendered_health, "test"),
        known=health_known,
    )
    for timing in ("interval", "timeout", "start_period", "start_interval", "retries"):
        field(
            "healthcheck_" + timing,
            _health_value(live_health, timing),
            _health_value(rendered_health, timing),
            known=health_known,
        )
    result["healthcheck_details"] = {
        "live": _healthcheck_public(live_health),
        "current_render": _healthcheck_public(rendered_health),
    }
    result["healthcheck_command_contents"] = "NOT_REPORTED"

    live_user_labels = _normalized_labels(labels)
    expected_user_labels = tuple(sorted(_compose_labels(service).items()))
    field("user_defined_labels", live_user_labels, expected_user_labels)
    result["compose_metadata"] = {
        "project_label": labels.get("com.docker.compose.project"),
        "service_label": labels.get("com.docker.compose.service"),
        "working_directory_label": labels.get("com.docker.compose.project.working_dir"),
        "config_files_label": _format_path_list(
            labels.get("com.docker.compose.project.config_files")
        ),
        "current_project_directory": _path(project_directory),
        "current_compose_files": tuple(_path(item) for item in compose_files),
        "current_config_hash": compose_hash,
        "running_config_hash": labels.get("com.docker.compose.config-hash"),
    }
    expected_files = tuple(_path(item) for item in compose_files)
    recorded_files = _format_path_list(
        labels.get("com.docker.compose.project.config_files")
    )
    field("compose_project_label", labels.get("com.docker.compose.project"), project_name)
    field("compose_service_label", service_name, service_name)
    recorded_working_directory = labels.get("com.docker.compose.project.working_dir")
    field(
        "compose_working_directory_label",
        _path(recorded_working_directory),
        _path(project_directory),
        known=bool(recorded_working_directory),
    )
    field(
        "compose_file_label_order",
        recorded_files,
        expected_files,
        known=bool(labels.get("com.docker.compose.project.config_files")),
    )
    field(
        "compose_config_hash",
        labels.get("com.docker.compose.config-hash"),
        compose_hash,
        known=compose_hash is not None,
    )

    state = container.get("State") or {}
    result["runtime_state"] = {
        "status": state.get("Status"),
        "health": (state.get("Health") or {}).get("Status"),
        "restart_count": container.get("RestartCount"),
        "created": container.get("Created"),
    }
    return result


def _run_read_only_command(
    command: Sequence[str],
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    try:
        completed = runner(
            list(command),
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        raise DiagnosticError("command_unavailable") from None
    if completed.returncode != 0:
        raise DiagnosticError("read_only_command_failed")
    return completed.stdout


def _parse_compose_hash(text: str) -> str | None:
    matches = re.findall(r"\b[0-9a-fA-F]{64}\b", text)
    return matches[-1].lower() if matches else None


def collect_diagnostic(
    *,
    container_name: str,
    project_directory: str,
    project_name: str | None,
    compose_files: Sequence[str],
    env_files: Sequence[str] = (),
    profiles: Sequence[str] = (),
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    inspect_output = _run_read_only_command(
        ("docker", "inspect", "--type", "container", container_name), runner
    )
    inspected = decode_json(inspect_output)
    if not isinstance(inspected, list) or len(inspected) != 1:
        raise DiagnosticError("container_inspect_shape_invalid")
    container = inspected[0]
    labels = _labels_from_container(container)
    service_name = labels.get("com.docker.compose.service")
    resolved_project = project_name or labels.get("com.docker.compose.project")
    if not service_name or not resolved_project:
        raise DiagnosticError("compose_labels_missing")

    compose_command = [
        "docker",
        "compose",
        "--project-directory",
        project_directory,
        "--project-name",
        resolved_project,
    ]
    for env_file in env_files:
        compose_command.extend(("--env-file", env_file))
    for compose_file in compose_files:
        compose_command.extend(("-f", compose_file))
    for profile in profiles:
        compose_command.extend(("--profile", profile))

    model = decode_json(
        _run_read_only_command(
            (*compose_command, "config", "--format", "json"), runner
        )
    )
    hash_text = _run_read_only_command(
        (*compose_command, "config", "--hash", service_name), runner
    )
    current_hash = _parse_compose_hash(hash_text)

    current_image_config = None
    current_image_id = None
    rendered_service = (model.get("services") or {}).get(service_name)
    if not isinstance(rendered_service, Mapping):
        raise DiagnosticError("rendered_service_missing")
    image_reference = rendered_service.get("image")
    if image_reference:
        try:
            image_data = decode_json(
                _run_read_only_command(
                    ("docker", "image", "inspect", str(image_reference)), runner
                )
            )
            if isinstance(image_data, list) and image_data:
                current_image = image_data[0]
                current_image_id = current_image.get("Id")
                current_image_config = current_image.get("Config")
        except DiagnosticError as exc:
            if str(exc) != "read_only_command_failed":
                raise
            # Missing local image leaves image defaults and ID unresolved.
            current_image_config = None
            current_image_id = None

    try:
        compose_version = _run_read_only_command(
            ("docker", "compose", "version", "--short"), runner
        ).strip()
    except DiagnosticError:
        compose_version = "unavailable"

    result = compare_configuration(
        container,
        model,
        current_image_config=current_image_config,
        current_image_id=current_image_id,
        compose_hash=current_hash,
        compose_files=compose_files,
        project_directory=project_directory,
        project_name=resolved_project,
    )
    result["compose_version"] = compose_version
    result["current_env_file_arguments"] = tuple(_path(item) for item in env_files)
    result["launch_env_file_arguments"] = "NOT_STORED_IN_DOCKER_LABELS"
    result["commands_executed"] = [
        "docker inspect",
        "docker compose config --format json",
        "docker compose config --hash",
        "docker image inspect",
        "docker compose version",
    ]
    result["mutating_commands_executed"] = []
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--project-directory", required=True)
    parser.add_argument("--project-name")
    parser.add_argument("--compose-file", action="append", required=True)
    parser.add_argument("--env-file", action="append", default=[])
    parser.add_argument("--profile", action="append", default=[])
    parser.add_argument("--confirm-current-render", action="store_true")
    args = parser.parse_args(argv)
    if not args.confirm_current_render:
        parser.error("current Compose rendering requires --confirm-current-render")
    try:
        result = collect_diagnostic(
            container_name=args.container,
            project_directory=args.project_directory,
            project_name=args.project_name,
            compose_files=args.compose_file,
            env_files=args.env_file,
            profiles=args.profile,
        )
    except DiagnosticError as exc:
        print(json.dumps({"status": "FAILED", "category": str(exc)}))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
