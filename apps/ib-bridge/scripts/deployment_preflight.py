#!/usr/bin/env python3
"""Inspect Docker deployment settings without printing credentials or contacting the broker."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from typing import Any, Callable

# Preserve direct-script invocation as well as ``python -m scripts...``.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.token_policy import is_plausible_production_bearer  # noqa: E402


def _bool(value: str | None) -> bool | None:
    if value is None:
        return None
    value = value.lower()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    return None


# Pydantic settings uses case-insensitive environment names. Preflight requires
# one canonical uppercase entry for every security-relevant key it inspects.
_RELEVANT_ENV = frozenset({
    "AUTH_ENABLED", "MCP_HTTP_LOCALHOST_AUTH_BYPASS", "MCP_STDIO_AUTH_BYPASS",
    "ALLOW_LIVE_ORDERS", "ENABLE_PAPER_MARGIN_PREVIEW", "AUTH_AGENT_TOKEN", "AUTH_EXECUTE_TOKEN",
    "ENV", "IB_TARGET_MODE", "IB_BROKER_BACKEND", "IB_CLIENT_ID", "IB_PAPER_ACCOUNT", "IB_READ_ONLY",
    "ALLOW_PAPER_ORDERS", "IB_EXECUTION_OBSERVER_CLIENT_ID", "RISK_ALLOW_ORDERS_WITHOUT_QUOTE",
    "RISK_BLOCK_DELAYED_MARKET_ORDERS", "RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD",
    "RISK_LIVE_REQUIRE_APPROVAL", "READ_ONLY_API", "TWS_READ_ONLY_API",
})
_REVISION = re.compile(r"^[0-9a-f]{40}$")
_IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_PAPER_ACCOUNT = re.compile(r"DU[A-Za-z0-9]{4,62}")
_REVISION_LABEL = "org.opencontainers.image.revision"
_RESTART_STABILITY_SECONDS = 120


def _protected_runtime_env_file(path: str) -> bool:
    """Require credential env files to be regular root-owned 0600 files in /etc/etrader."""
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.parent != Path("/etc/etrader"):
        return False
    try:
        metadata = candidate.lstat()
    except OSError:
        return False
    return (stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0
            and stat.S_IMODE(metadata.st_mode) == 0o600)


def _restart_unstable(container: dict[str, Any]) -> bool | None:
    """Return whether a container is restarting or has not stabilized after a restart."""
    state = container.get("State")
    if not isinstance(state, dict):
        return None
    if state.get("Status") == "restarting":
        return True
    if state.get("Running") is not True:
        return False
    if state.get("Status") != "running":
        return None

    count = container.get("RestartCount")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if count == 0:
        return False

    started_at = state.get("StartedAt")
    if not isinstance(started_at, str):
        return None
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        return None
    uptime = (datetime.now(timezone.utc) - started).total_seconds()
    return uptime < _RESTART_STABILITY_SECONDS
_DATA_ACCESS_CHECK = """import os, stat, sys
def reject(reason):
    print("ETRADER_DATA_ACCESS:" + reason)
    sys.exit(1)

stack = [(\"/candidate\", 0)]
visited = 0
while stack:
    path, depth = stack.pop()
    if depth > 16:
        reject("depth_limit")
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        reject("root_access" if path == "/candidate" else "entry_access")
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                visited += 1
                if visited > 10000 or entry.is_symlink():
                    reject("unsafe_entry")
                if entry.is_dir(follow_symlinks=False):
                    stack.append((entry.path, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    if not os.access(entry.path, os.R_OK | os.W_OK):
                        reject("entry_access")
                else:
                    reject("unsafe_entry")
    except OSError:
        reject("root_access" if path == "/candidate" else "entry_access")
"""
_DATA_COPY_CHECK = r'''import hashlib, os, sys

def manifest(root):
    if os.path.islink(root) or not os.path.isdir(root):
        raise ValueError
    result = {}
    stack = [(root, "")]
    while stack:
        current, relative = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise ValueError
                name = os.path.join(relative, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    result[name] = ("directory",)
                    stack.append((entry.path, name))
                elif entry.is_file(follow_symlinks=False):
                    digest = hashlib.sha256()
                    with open(entry.path, "rb") as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest.update(chunk)
                    result[name] = ("file", entry.stat(follow_symlinks=False).st_size, digest.digest())
                else:
                    raise ValueError
    return result

try:
    if manifest(os.environ["ETRADER_SOURCE_DIR"]) != manifest(os.environ["ETRADER_CANDIDATE_DIR"]):
        sys.exit(1)
except (OSError, ValueError, KeyError):
    sys.exit(1)
'''


def _env(container: dict[str, Any]) -> tuple[dict[str, str], bool]:
    config = container.get("Config")
    if not isinstance(config, dict) or not isinstance(config.get("Env"), list):
        return {}, True
    relevant = {key.lower(): key for key in _RELEVANT_ENV}
    result: dict[str, str] = {}
    seen: set[str] = set()
    ambiguous: set[str] = set()
    malformed = False
    for item in config["Env"]:
        if not isinstance(item, str):
            malformed = True
            continue
        key, sep, value = item.partition("=")
        if not sep or not key or "\x00" in item:
            malformed = True
            continue
        canonical = relevant.get(key.lower())
        if canonical is None:
            continue
        if canonical in seen or key != canonical:
            ambiguous.add(canonical)
        seen.add(canonical)
        result[canonical] = value
    for key in ambiguous:
        result.pop(key, None)
    return result, malformed or bool(ambiguous)


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _logging(container: dict[str, Any], name: str,
             add: Callable[[str, str, str], None]) -> None:
    """Require the bounded local log policy used by the production overlay."""
    host_config = container.get("HostConfig")
    log_config = host_config.get("LogConfig") if isinstance(host_config, dict) else None
    if not isinstance(log_config, dict):
        add("blocker", f"{name}_logging_unknown",
            f"{name}: Docker logging configuration is unavailable.")
        return
    if log_config.get("Type") != "local":
        add("blocker", f"{name}_logging_driver_unsafe",
            f"{name}: Docker local logging driver is required.")
        return
    options = log_config.get("Config")
    if not isinstance(options, dict):
        add("blocker", f"{name}_logging_bounds_unknown",
            f"{name}: bounded log rotation settings are unavailable.")
        return
    expected = {"max-size": "10m", "max-file": "5", "compress": "true"}
    if any(options.get(key) != value for key, value in expected.items()):
        add("blocker", f"{name}_logging_bounds_unsafe",
            f"{name}: bounded local log rotation must match the production policy.")


def _broker_api_read_only(container: dict[str, Any], add: Callable[[str, str, str], None],
                          expected_read_only: bool = True) -> None:
    """Check the selected broker image's API access against bridge order mode."""
    config = container.get("Config")
    image = config.get("Image") if isinstance(config, dict) else None
    if not isinstance(image, str):
        add("blocker", "broker_api_read_only_unknown",
            "Broker image identity is unavailable; broker API read-only setting cannot be selected.")
        return
    image = image.lower()
    if "gateway" in image:
        key, other = "TWS_READ_ONLY_API", "READ_ONLY_API"
    elif "tws" in image:
        key, other = "READ_ONLY_API", "TWS_READ_ONLY_API"
    else:
        add("blocker", "broker_api_read_only_unknown",
            "Broker image type is unknown; broker API read-only setting cannot be selected.")
        return
    values, ambiguous = _env(container)
    if ambiguous:
        add("blocker", "broker_environment_ambiguous",
            "Broker environment has malformed records or ambiguous security-setting names.")
        return
    observed = _bool(values.get(key))
    if observed is None:
        add("blocker", "broker_api_read_only_unknown",
            f"{key}: explicit broker-side API read-only setting is unavailable or invalid.")
    elif observed is not expected_read_only or (
            values.get(other) is not None and _bool(values.get(other)) is not True):
        add("blocker", "broker_api_read_only_unsafe",
            f"{key}: broker-side API read-only setting is inconsistent with the selected order mode.")


def assess(bridge: dict[str, Any], broker: dict[str, Any] | None,
           expected_revision: str | None = None, expected_backend: str | None = None) -> dict[str, Any]:
    findings: list[dict[str, str]] = []
    def add(severity: str, code: str, message: str) -> None:
        findings.append({"severity": severity, "code": code, "message": message})

    def ports(container: dict[str, Any], name: str) -> None:
        state = container.get("State") or {}
        restart_unstable = _restart_unstable(container)
        if restart_unstable is True:
            add("blocker", f"{name}_restarting",
                f"{name}: container is restarting or has not stayed up after a restart.")
        elif state.get("Running") is not True:
            add("blocker", f"{name}_not_running", f"{name}: container is not confirmed running.")
        elif restart_unstable is None:
            add("blocker", f"{name}_restart_state_unknown",
                f"{name}: container restart stability cannot be confirmed.")
        health = (state.get("Health") or {}).get("Status")
        if health is not None and health != "healthy":
            add("blocker", f"{name}_unhealthy", f"{name}: container health is not healthy.")
        network_mode = container.get("HostConfig", {}).get("NetworkMode")
        if not isinstance(network_mode, str) or not network_mode.strip():
            add("blocker", f"{name}_network_unknown", f"{name}: container network mode is unavailable.")
        elif network_mode == "host":
            add("blocker", f"{name}_host_network", f"{name}: host networking bypasses Docker port isolation.")
        elif network_mode.startswith("container:"):
            add("blocker", f"{name}_shared_network", f"{name}: shared container networking requires separate namespace and port inspection.")
        mappings = container.get("NetworkSettings", {}).get("Ports")
        if mappings is None:
            add("blocker", f"{name}_ports_unknown", f"{name}: published port information is unavailable.")
            return
        for container_port, bindings in mappings.items():
            if any(not _is_loopback(binding.get("HostIp", "")) for binding in bindings or []):
                add("blocker", f"{name}_port_exposed", f"{name}: {container_port} is published beyond loopback.")

    ports(bridge, "bridge")
    _logging(bridge, "bridge", add)
    if broker is not None:
        ports(broker, "broker")
        _logging(broker, "broker", add)
    else:
        add("blocker", "broker_not_inspected", "Broker container not inspected; verify broker desktop and API access separately.")

    image_revision = bridge.get("_ImageRevision")
    if not isinstance(expected_revision, str) or not _REVISION.fullmatch(expected_revision):
        add("blocker", "expected_revision_invalid", "Supply the full 40-character source revision approved for this deployment.")
    elif not isinstance(image_revision, str) or not _REVISION.fullmatch(image_revision):
        add("blocker", "bridge_image_revision_unknown", "Bridge image has no valid source revision label.")
    elif image_revision != expected_revision:
        add("blocker", "bridge_image_revision_mismatch", "Running bridge image does not match the approved source revision.")

    values, environment_ambiguous = _env(bridge)
    if environment_ambiguous:
        add("blocker", "environment_ambiguous",
            "Container environment has malformed records or ambiguous security-setting names.")
    paper_orders = _bool(values.get("ALLOW_PAPER_ORDERS"))
    target_mode = values.get("IB_TARGET_MODE")
    if paper_orders is True and target_mode != "paper":
        add("blocker", "paper_orders_target_unsafe", "Paper submissions require an explicit Paper target.")
    for key, code, wanted in (
        ("AUTH_ENABLED", "auth", True),
        ("MCP_HTTP_LOCALHOST_AUTH_BYPASS", "mcp_http_bypass", False),
        ("MCP_STDIO_AUTH_BYPASS", "mcp_stdio_bypass", False),
        ("ALLOW_LIVE_ORDERS", "live_orders", False),
        ("ENABLE_PAPER_MARGIN_PREVIEW", "paper_margin_preview", False),
        ("RISK_ALLOW_ORDERS_WITHOUT_QUOTE", "orders_without_quote", False),
        ("RISK_BLOCK_DELAYED_MARKET_ORDERS", "delayed_market_orders", True),
        ("RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD", "wide_spread_limit", True),
        ("RISK_LIVE_REQUIRE_APPROVAL", "live_approval", True),
    ):
        observed = _bool(values.get(key))
        if observed is None:
            add("blocker", code + "_unknown", f"{key}: explicit effective setting is unavailable or invalid.")
        elif observed != wanted:
            add("blocker", code + "_unsafe", f"{key}: setting fails the conservative deployment check.")

    if paper_orders is None:
        add("blocker", "paper_orders_unknown", "ALLOW_PAPER_ORDERS: explicit effective setting is unavailable or invalid.")
    else:
        bridge_read_only = _bool(values.get("IB_READ_ONLY"))
        if bridge_read_only is None:
            add("blocker", "broker_read_only_unknown", "IB_READ_ONLY: explicit effective setting is unavailable or invalid.")
        elif bridge_read_only is not (not paper_orders):
            add("blocker", "broker_read_only_unsafe", "IB_READ_ONLY must match the explicit Paper order mode.")
    if broker is not None:
        _broker_api_read_only(broker, add, expected_read_only=not paper_orders)

    agent = values.get("AUTH_AGENT_TOKEN", "")
    execute = values.get("AUTH_EXECUTE_TOKEN", "")
    if (agent == execute or not is_plausible_production_bearer(agent)
            or not is_plausible_production_bearer(execute)):
        add("blocker", "tokens_invalid", "Separate bearer-compatible, non-repetitive credentials are required; generate them securely.")
    if values.get("ENV") != "prod":
        add("blocker", "environment_not_prod", "ENV must be explicitly set to prod for production checks.")
    if values.get("IB_TARGET_MODE") not in {"paper", "live"}:
        add("blocker", "target_not_explicit", "IB_TARGET_MODE must explicitly select paper or live.")
    elif values["IB_TARGET_MODE"] == "paper":
        account = values.get("IB_PAPER_ACCOUNT", "")
        if not isinstance(account, str) or not _PAPER_ACCOUNT.fullmatch(account):
            add("blocker", "paper_account_unknown",
                "IB_PAPER_ACCOUNT must contain the expected Paper account ID; its value is never reported.")
    if values.get("IB_BROKER_BACKEND") not in {"gateway", "tws"}:
        add("blocker", "broker_backend_unknown", "IB_BROKER_BACKEND must explicitly select TWS or Gateway.")
    elif expected_backend in {"gateway", "tws"} and values["IB_BROKER_BACKEND"] != expected_backend:
        add("blocker", "broker_backend_mismatch", "Running bridge backend does not match the selected broker profile.")
    client_id = values.get("IB_CLIENT_ID", "")
    if (not isinstance(client_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", client_id)
            or int(client_id) > 2147483647):
        add("blocker", "client_id_unknown",
            "IB_CLIENT_ID must be an explicit positive numeric API client ID.")
    observer_id = values.get("IB_EXECUTION_OBSERVER_CLIENT_ID", "")
    if (not isinstance(observer_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", observer_id)
            or int(observer_id) > 2147483647):
        add("blocker", "observer_client_id_unknown",
            "IB_EXECUTION_OBSERVER_CLIENT_ID must be an explicit positive numeric API client ID.")
    elif isinstance(client_id, str) and re.fullmatch(r"[1-9][0-9]{0,9}", client_id) and observer_id == client_id:
        add("blocker", "observer_client_id_collision",
            "IB_EXECUTION_OBSERVER_CLIENT_ID must differ from IB_CLIENT_ID.")
    return {"blocker_count": sum(item["severity"] == "blocker" for item in findings),
            "findings": findings,
            "notice": "Configuration inspection only; the image revision label is self-reported metadata, not cryptographic provenance. Broker read-only is checked from the container environment, not independently from the TWS/Gateway UI or broker behavior. This does not verify firewall rules, access from container networks, token strength, broker identity, host journal retention/access, order safety, artifact signatures, or production readiness."}


def _active_data_mount(container: dict[str, Any]) -> str | None:
    """Return the single active bind source used by the bridge data mount."""
    mounts = container.get("Mounts")
    if not isinstance(mounts, list):
        return None
    matching = [item for item in mounts
                if isinstance(item, dict) and item.get("Destination") == "/data/ib-bridge"]
    if len(matching) != 1:
        return None
    mount = matching[0]
    source = mount.get("Source")
    if (mount.get("Type") != "bind" or not isinstance(source, str)
            or not Path(source).is_absolute() or "," in source):
        return None
    return source


def _inspect(name: str) -> dict[str, Any]:
    try:
        result = subprocess.run(["docker", "inspect", "--", name], capture_output=True, text=True, check=True, timeout=15)
        data = json.loads(result.stdout)
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise ValueError("unexpected inspection response")
        container = data[0]
        image_id = container.get("Image")
        if not isinstance(image_id, str) or not image_id.startswith("sha256:"):
            container["_ImageRevision"] = None
            return container
        image_result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", "--", image_id],
            capture_output=True, text=True, check=True, timeout=15,
        )
        labels = json.loads(image_result.stdout)
        container["_ImageRevision"] = labels.get(_REVISION_LABEL) if isinstance(labels, dict) else None
        return container
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        # Docker inspect includes secrets; never print stdout, stderr or the exception.
        raise RuntimeError("Container inspection failed; check Docker access and the container name.") from exc


def _inspect_candidate(image: str) -> tuple[str | None, str | None]:
    """Read only the candidate image's configured user and source revision."""
    try:
        user_result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.User}}", "--", image],
            capture_output=True, text=True, check=True, timeout=15,
        )
        revision_result = subprocess.run(
            ["docker", "image", "inspect", "--format",
             f"{{{{json (index .Config.Labels \"{_REVISION_LABEL}\")}}}}", "--", image],
            capture_output=True, text=True, check=True, timeout=15,
        )
        user = json.loads(user_result.stdout)
        revision = json.loads(revision_result.stdout)
        return (user if isinstance(user, str) else None,
                revision if isinstance(revision, str) else None)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        # Docker errors can contain environment data; never echo them.
        raise RuntimeError("Candidate image inspection failed; pull and verify the approved image first.") from exc


def _candidate_findings(image: str | None, data_dir: str | None,
                        expected_revision: str | None,
                        active_data_dir: str | None = None, *,
                        migration_source_dir: str | None = None,
                        bridge_stopped: bool = False) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []

    def add(code: str, message: str, *, severity: str = "blocker") -> None:
        findings.append({"severity": severity, "code": code, "message": message})

    if not isinstance(image, str) or not _IMAGE_DIGEST.search(image):
        add("candidate_image_not_pinned", "Candidate image must be identified by an immutable sha256 digest.")
        return findings
    if not isinstance(expected_revision, str) or not _REVISION.fullmatch(expected_revision):
        add("candidate_expected_revision_invalid", "Candidate image requires the approved full source revision.")
        return findings
    candidate_user, candidate_revision = _inspect_candidate(image)
    if not isinstance(candidate_revision, str) or not _REVISION.fullmatch(candidate_revision):
        add("candidate_image_revision_unknown", "Candidate image has no valid source revision label.")
    elif candidate_revision != expected_revision:
        add("candidate_image_revision_mismatch", "Candidate image does not match the approved source revision.")
    if findings:
        return findings

    match = re.fullmatch(r"([0-9]+)(?::([0-9]+))?", candidate_user or "")
    if match is None or int(match.group(1)) == 0:
        add("candidate_image_user_unsafe", "Candidate image must run as an explicit non-root numeric UID/GID.")
        return findings
    uid = int(match.group(1))
    gid = int(match.group(2)) if match.group(2) is not None else uid
    if not isinstance(data_dir, str) or not Path(data_dir).is_absolute():
        add("candidate_data_dir_unknown", "Supply the absolute host path mounted at /data/ib-bridge.")
        return findings
    if "," in data_dir:
        add("candidate_data_dir_unsupported", "Candidate data directory contains a path character Docker cannot safely mount here.")
        return findings

    migration_source = None
    if migration_source_dir is not None:
        if (not isinstance(migration_source_dir, str) or not Path(migration_source_dir).is_absolute()
                or "," in migration_source_dir):
            add("data_migration_source_invalid", "Migration source must be an absolute path Docker can safely mount.")
        else:
            try:
                requested_source = Path(migration_source_dir).resolve()
                active_source = Path(active_data_dir).resolve() if active_data_dir is not None else None
                candidate_target = Path(data_dir).resolve()
            except (OSError, RuntimeError):
                add("data_migration_path_invalid", "Migration paths could not be resolved safely.")
            else:
                if active_source is None or requested_source != active_source:
                    add("data_migration_source_not_active", "Migration source must match the active bridge data mount.")
                elif requested_source == candidate_target:
                    add("data_migration_target_not_distinct", "Migration target must be separate from the active data directory.")
                elif not bridge_stopped:
                    add("data_migration_source_running", "Stop the bridge before verifying a data-directory copy.")
                else:
                    migration_source = migration_source_dir

    # Exercise kernel permission checks on the directory and its contents using
    # the candidate identity and actual bind mount. The disposable probe has no
    # network and a read-only container root; it performs access checks only.
    def check_access(source: str, code: str, message: str) -> None:
        if "," in source:
            add(code + "_unknown", "Data directory uses a path that cannot be safely checked as a Docker bind mount.")
            return
        try:
            result = subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "--read-only", "--user", f"{uid}:{gid}",
                 "--mount", f"type=bind,source={source},target=/candidate",
                 "--entrypoint", "/usr/local/bin/python", image, "-c", _DATA_ACCESS_CHECK],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            add(code + "_unknown", message)
        else:
            if result.returncode != 0:
                diagnostic = (getattr(result, "stdout", "") or "").strip()
                docker_error = (getattr(result, "stderr", "") or "").lower()
                if "bind source path does not exist" in docker_error:
                    add(code + "_missing", "Configured data directory does not exist on the Docker host.")
                elif diagnostic == "ETRADER_DATA_ACCESS:root_access":
                    add(code + "_unsafe", "Candidate UID/GID cannot access the data-directory root; make the mount root traversable by the service identity.")
                elif diagnostic == "ETRADER_DATA_ACCESS:entry_access":
                    add(code + "_unsafe", "Candidate UID/GID cannot read and write every regular file and directory under the data mount.")
                else:
                    add(code + "_unsafe", message)

    check_access(data_dir, "candidate_data_dir_access",
                 "Candidate UID/GID cannot read and write the configured bridge data directory.")
    if migration_source is not None:
        try:
            result = subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "--read-only", "--user", "0:0",
                 "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "ETRADER_SOURCE_DIR=/source",
                 "--env", "ETRADER_CANDIDATE_DIR=/candidate",
                 "--mount", f"type=bind,source={migration_source},target=/source,readonly",
                 "--mount", f"type=bind,source={data_dir},target=/candidate,readonly",
                 "--entrypoint", "/usr/local/bin/python", image, "-c", _DATA_COPY_CHECK],
                capture_output=True, text=True, timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            add("data_migration_copy_unverified", "Could not verify the stopped-source data copy.")
        else:
            if result.returncode != 0:
                add("data_migration_copy_unverified", "The candidate data directory is not an exact, regular-file copy of the stopped active directory.")
            else:
                add("data_migration_copy_verified", "The stopped active data directory and candidate copy have matching paths and file contents.",
                    severity="notice")
    elif active_data_dir is not None and active_data_dir != data_dir:
        check_access(active_data_dir, "active_data_mount_access",
                     "Candidate UID/GID cannot read and write the active bridge data mount.")
    return findings


def _deployment_config_findings(env_file: str, broker_profile: str,
                                expected_revision: str,
                                candidate_image: str, deployment_root: Path | None = None) -> list[dict[str, str]]:
    """Resolve the proposed production Compose model and inspect safety settings.

    Compose's resolved model contains credentials. Keep it in memory and only
    return fixed, non-sensitive finding messages.
    """
    root = deployment_root or Path(__file__).resolve().parents[3]
    try:
        result = subprocess.run(
            ["docker", "compose", "--project-directory", str(root),
             "--env-file", env_file,
             "-f", str(root / "docker-compose.yml"),
             "-f", str(root / "docker-compose.production.yml"),
             "--profile", "mcp", "--profile", broker_profile,
             "config", "--format", "json"],
            cwd=root, capture_output=True, text=True, check=False, timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError("Production Compose configuration could not be resolved; check the protected interpolation file.")
        config = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        raise RuntimeError("Production Compose configuration could not be resolved; check the protected interpolation file.") from exc

    findings: list[dict[str, str]] = []

    def add(code: str, message: str) -> None:
        if any(item["code"] == code for item in findings):
            return
        findings.append({"severity": "blocker", "code": code, "message": message})

    if not _protected_runtime_env_file(env_file):
        add("deployment_interpolation_file_unsafe",
            "Protected Compose interpolation file must be root-owned mode 0600 under /etc/etrader.")

    services = config.get("services") if isinstance(config, dict) else None
    bridge = services.get("ib-bridge") if isinstance(services, dict) else None
    broker_name = "ib-tws" if broker_profile == "tws" else "ib-gateway"
    broker = services.get(broker_name) if isinstance(services, dict) else None
    if not isinstance(bridge, dict):
        add("deployment_bridge_unknown", "Resolved production Compose model has no bridge service.")
    if not isinstance(broker, dict):
        add("deployment_broker_unknown", "Resolved production Compose model has no selected broker service.")
    if not isinstance(bridge, dict) or not isinstance(broker, dict):
        return findings

    def environment(service: dict[str, Any], name: str) -> dict[str, str]:
        raw = service.get("environment")
        if not isinstance(raw, dict):
            add(f"deployment_{name}_environment_unknown", f"Resolved {name} environment is unavailable.")
            return {}
        return {key: value for key, value in raw.items()
                if isinstance(key, str) and isinstance(value, str)}

    bridge_env = environment(bridge, "bridge")
    broker_env = environment(broker, "broker")
    for key, code, wanted in (
        ("ENV", "environment", "prod"),
        ("AUTH_ENABLED", "auth", "true"),
        ("MCP_HTTP_LOCALHOST_AUTH_BYPASS", "mcp_http_bypass", "false"),
        ("MCP_STDIO_AUTH_BYPASS", "mcp_stdio_bypass", "false"),
        ("IB_TARGET_MODE", "target_mode", "paper"),
        ("ALLOW_LIVE_ORDERS", "live_orders", "false"),
        ("ENABLE_PAPER_MARGIN_PREVIEW", "paper_margin_preview", "false"),
        ("RISK_ALLOW_ORDERS_WITHOUT_QUOTE", "orders_without_quote", "false"),
        ("RISK_BLOCK_DELAYED_MARKET_ORDERS", "delayed_market_orders", "true"),
        ("RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD", "wide_spread_limit", "true"),
        ("RISK_LIVE_REQUIRE_APPROVAL", "live_approval", "true"),
    ):
        if bridge_env.get(key, "").lower() != wanted:
            add(f"deployment_{code}_unsafe", f"Resolved Compose setting {key} does not meet the production policy.")

    expected_backend = "gateway" if broker_profile == "gw" else "tws"
    if bridge_env.get("IB_BROKER_BACKEND") != expected_backend:
        add("deployment_broker_backend_mismatch",
            "Resolved bridge backend must match the selected TWS or Gateway Compose profile.")

    paper_orders = _bool(bridge_env.get("ALLOW_PAPER_ORDERS"))
    bridge_read_only = _bool(bridge_env.get("IB_READ_ONLY"))
    if paper_orders is None:
        add("deployment_paper_orders_unknown", "Resolved Paper order setting must be explicit.")
    elif bridge_read_only is not (not paper_orders):
        add("deployment_broker_read_only_unsafe", "Bridge read-only setting must match the Paper order mode.")
    if paper_orders and bridge_env.get("IB_TARGET_MODE") != "paper":
        add("deployment_paper_orders_target_unsafe", "Paper order submission requires an explicit Paper target.")

    if bridge.get("image") != candidate_image or not _IMAGE_DIGEST.search(str(bridge.get("image", ""))):
        add("deployment_image_mismatch", "Resolved bridge image must match the approved digest-pinned candidate.")
    if "build" in bridge:
        add("deployment_build_enabled", "Production bridge service must use the published image without a local build.")
    try:
        env_lines = Path(env_file).read_text(encoding="utf-8").splitlines()
        approved_revisions = [line.partition("=")[2] for line in env_lines
                              if line.startswith("APPROVED_BRIDGE_REVISION=")]
        configured_images = [line.partition("=")[2] for line in env_lines
                             if line.startswith("IB_BRIDGE_IMAGE=")]
    except (OSError, UnicodeError):
        env_lines, approved_revisions, configured_images = [], [], []
    broker_env_variable = "IB_TWS_ENV_FILE" if broker_profile == "tws" else "IB_GATEWAY_ENV_FILE"
    broker_env_default = ("/etc/etrader/ib-tws.env" if broker_profile == "tws"
                          else "/etc/etrader/ib-gateway.env")
    for variable, name in (("IB_BRIDGE_ENV_FILE", "bridge"), (broker_env_variable, "broker")):
        configured_paths = [line.partition("=")[2] for line in env_lines
                            if line.startswith(f"{variable}=")]
        if not configured_paths and variable == broker_env_variable:
            configured_paths = [broker_env_default]
        if len(configured_paths) != 1 or not _protected_runtime_env_file(configured_paths[0]):
            add(f"deployment_{name}_env_file_unsafe",
                f"Protected {name} runtime env file must be root-owned mode 0600 under /etc/etrader.")
    if len(approved_revisions) != 1 or approved_revisions[0] != expected_revision:
        add("deployment_revision_mismatch", "Protected interpolation file must contain the approved source revision exactly once.")
    if len(configured_images) != 1 or configured_images[0] != candidate_image:
        add("deployment_image_mismatch", "Protected interpolation file must contain the approved image digest exactly once.")
    if not _REVISION.fullmatch(expected_revision):
        if not any(item["code"] == "deployment_revision_invalid" for item in findings):
            add("deployment_revision_invalid", "Production deployment requires the approved full source revision.")

    agent = bridge_env.get("AUTH_AGENT_TOKEN", "")
    execute = bridge_env.get("AUTH_EXECUTE_TOKEN", "")
    if (agent == execute or not is_plausible_production_bearer(agent)
            or not is_plausible_production_bearer(execute)):
        add("deployment_tokens_invalid", "Resolved Compose credentials must be distinct valid production bearer tokens.")
    if not _PAPER_ACCOUNT.fullmatch(bridge_env.get("IB_PAPER_ACCOUNT", "")):
        add("deployment_paper_account_unknown", "Resolved Paper account must be set to the expected DU account ID.")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", bridge_env.get("IB_CLIENT_ID", "")):
        add("deployment_client_id_unknown", "Resolved API client ID must be a positive numeric value.")
    observer_id = bridge_env.get("IB_EXECUTION_OBSERVER_CLIENT_ID", "")
    if (not re.fullmatch(r"[1-9][0-9]{0,9}", observer_id)
            or int(observer_id) > 2147483647):
        add("deployment_observer_client_id_unknown",
            "Resolved observer API client ID must be a positive numeric value.")
    elif observer_id == bridge_env.get("IB_CLIENT_ID"):
        add("deployment_observer_client_id_collision",
            "Resolved observer API client ID must differ from the primary API client ID.")

    expected_read_only = "READ_ONLY_API" if broker_profile == "tws" else "TWS_READ_ONLY_API"
    other_read_only = "TWS_READ_ONLY_API" if broker_profile == "tws" else "READ_ONLY_API"
    expected_broker_read_only = not paper_orders
    if _bool(broker_env.get(expected_read_only)) is not expected_broker_read_only or (
            other_read_only in broker_env and _bool(broker_env.get(other_read_only)) is not True):
        add("deployment_broker_read_only_unsafe", "Selected broker API access must match the bridge Paper order mode.")
    other_service_name = "ib-gateway" if broker_profile == "tws" else "ib-tws"
    other_service = services.get(other_service_name)
    if isinstance(other_service, dict):
        other_env = environment(other_service, other_service_name)
        other_key = "TWS_READ_ONLY_API" if broker_profile == "tws" else "READ_ONLY_API"
        if _bool(other_env.get(other_key)) is not True:
            add("deployment_inactive_broker_read_only_unsafe", "Inactive broker service must remain read-only.")

    def safe_logs(service: dict[str, Any]) -> bool:
        logging = service.get("logging")
        options = logging.get("options") if isinstance(logging, dict) else None
        return (isinstance(logging, dict) and logging.get("driver") == "local"
                and isinstance(options, dict)
                and options.get("max-size") == "10m"
                and options.get("max-file") == "5"
                and options.get("compress") == "true")

    if not safe_logs(bridge):
        add("deployment_bridge_logging_unsafe", "Resolved bridge logging must use bounded compressed local rotation.")
    if not safe_logs(broker):
        add("deployment_broker_logging_unsafe", "Resolved broker logging must use bounded compressed local rotation.")
    for service, name in ((bridge, "bridge"), (broker, "broker")):
        ports = service.get("ports")
        if not isinstance(ports, list) or any(
                not isinstance(port, dict) or not _is_loopback(str(port.get("host_ip", "")))
                for port in ports):
            add(f"deployment_{name}_ports_unsafe", f"Resolved {name} ports must be bound to loopback.")
    return findings


def _systemd_launch_findings(unit: str, env_file: str,
                             broker_profile: str, deployment_root: Path | None = None) -> list[dict[str, str]]:
    """Verify a loaded systemd unit launches the protected production Compose model.

    This inspects systemd properties and, for generated NixOS units, reads the
    immutable wrapper script. It never executes the wrapper or reports raw unit
    output, which can contain credentials when an operator uses inline values.
    """
    findings: list[dict[str, str]] = []

    def add(code: str, message: str) -> None:
        if not any(item["code"] == code for item in findings):
            findings.append({"severity": "blocker", "code": code, "message": message})

    properties: dict[str, str] = {}
    for name in ("WorkingDirectory", "EnvironmentFiles", "ExecStart"):
        try:
            result = subprocess.run(
                ["systemctl", "show", "--no-pager", f"--property={name}", "--value", unit],
                capture_output=True, text=True, check=False, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            add("systemd_unit_unknown", "Could not inspect the selected systemd service safely.")
            return findings
        if result.returncode != 0:
            add("systemd_unit_unknown", "Could not inspect the selected systemd service safely.")
            return findings
        properties[name] = (result.stdout or "").strip()

    root = deployment_root or Path(__file__).resolve().parents[3]
    working_directory = properties.get("WorkingDirectory", "")
    if not working_directory or Path(working_directory).resolve() != root:
        add("systemd_working_directory_mismatch",
            "Systemd working directory does not match the preflight Compose checkout.")

    environment_paths = set()
    for line in properties.get("EnvironmentFiles", "").splitlines():
        path = line.strip().split(" (", 1)[0].lstrip("-")
        if path:
            environment_paths.add(os.path.normpath(path))

    exec_start = properties.get("ExecStart", "")
    tokens: list[str] = []
    try:
        argv_match = re.search(r"\bargv\[\]=(.*?)(?:\s+;\s+[a-z_]+=|\s*\})", exec_start)
        if argv_match:
            tokens = shlex.split(argv_match.group(1))
        elif exec_start:
            tokens = shlex.split(exec_start)
    except ValueError:
        tokens = []
    if not tokens:
        add("systemd_execstart_unknown", "Systemd start command could not be parsed safely.")
        return findings

    # NixOS emits a small immutable shell wrapper as ExecStart. Read, but never
    # execute, that wrapper and extract its single Docker Compose invocation.
    if len(tokens) == 1 and Path(tokens[0]).name == "etrader-compose-up":
        try:
            wrapper = Path(tokens[0])
            metadata = wrapper.stat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 131072:
                raise OSError
            lines = wrapper.read_text(encoding="utf-8").splitlines()
            commands = [line.strip()[len("exec "):]
                        for line in lines
                        if line.strip().startswith("exec ") and "compose" in line]
            if len(commands) != 1:
                raise ValueError
            # Nix wrappers may change directory before invoking Compose.
            # Resolve relative file arguments against that actual directory.
            directories = [shlex.split(line.strip()) for line in lines if line.strip().startswith("cd ")]
            if len(directories) > 1 or any(len(parts) != 2 or not Path(parts[1]).is_absolute()
                                           for parts in directories):
                raise ValueError
            if directories:
                working_directory = directories[0][1]
                if Path(working_directory).resolve() != root:
                    add("systemd_wrapper_directory_mismatch",
                        "Generated Compose wrapper changes to a different deployment directory.")
            tokens = shlex.split(commands[0])
        except (OSError, UnicodeError, ValueError):
            add("systemd_execstart_unknown", "Generated systemd Compose wrapper could not be inspected safely.")
            return findings

    compose_index = next((index for index, token in enumerate(tokens)
                          if token == "compose" and index > 0
                          and Path(tokens[index - 1]).name == "docker"), None)
    if compose_index is None and tokens and Path(tokens[0]).name == "podman-compose":
        compose_index = -1
    if compose_index is None:
        add("systemd_compose_command_unknown", "Systemd does not launch a recognized Compose command.")
        return findings
    compose_args = tokens[1:] if compose_index == -1 else tokens[compose_index + 1:]

    project_directory = working_directory
    compose_files: list[str] = []
    command_env_files: list[str] = []
    profiles: set[str] = set()
    pull_policy: str | None = None
    index = 0
    action: str | None = None
    action_args: list[str] = []
    while index < len(compose_args):
        token = compose_args[index]
        if token in ("--project-directory", "--env-file", "-f", "--file", "--profile",
                     "--project-name", "-p", "--pull"):
            if index + 1 >= len(compose_args):
                break
            value = compose_args[index + 1]
            if token == "--project-directory":
                project_directory = value
            elif token == "--env-file":
                command_env_files.append(value)
            elif token in ("-f", "--file"):
                compose_files.append(value)
            elif token == "--profile":
                profiles.add(value)
            elif token == "--pull":
                pull_policy = value
            index += 2
            continue
        for option, target in (("--project-directory=", "project"),
                               ("--env-file=", "env"), ("--file=", "file"),
                               ("--profile=", "profile"), ("--project-name=", "project-name"),
                               ("-p=", "project-name"), ("--pull=", "pull")):
            if token.startswith(option):
                value = token[len(option):]
                if target == "project":
                    project_directory = value
                elif target == "env":
                    command_env_files.append(value)
                elif target == "file":
                    compose_files.append(value)
                elif target == "profile":
                    profiles.add(value)
                elif target == "pull":
                    pull_policy = value
                break
        else:
            if token.startswith("-"):
                add("systemd_compose_args_unknown",
                    "Systemd Compose options could not be validated safely.")
                return findings
            action = token
            action_args = compose_args[index + 1:]
            break
        index += 1

    project_path = Path(project_directory).resolve()
    if project_path != root:
        add("systemd_project_directory_mismatch",
            "Systemd Compose project directory does not match the preflight checkout.")

    resolved_files = {str((project_path / value).resolve()) for value in compose_files}
    expected_files = {str(root / "docker-compose.yml"),
                      str(root / "docker-compose.production.yml")}
    if expected_files != resolved_files:
        add("systemd_production_overlay_missing",
            "Systemd must launch exactly the base Compose file and the Production overlay.")

    expected_env = os.path.normpath(env_file)
    command_env_paths = {os.path.normpath(value) for value in command_env_files}
    all_env_paths = environment_paths | command_env_paths
    if (expected_env not in all_env_paths or len(all_env_paths) != 1
            or (command_env_paths and command_env_paths != {expected_env})):
        add("systemd_interpolation_file_mismatch",
            "Systemd must load only the approved protected Compose interpolation file.")

    expected_profile = "tws" if broker_profile == "tws" else "gw"
    if profiles != {"mcp", expected_profile}:
        add("systemd_profiles_mismatch",
            "Systemd must enable only MCP and the selected Paper broker profile.")
    if action != "up" or not ({"-d", "--detach"} & set(action_args)):
        add("systemd_start_mode_unknown", "Systemd Compose command must start the stack in detached mode.")
    for index, token in enumerate(action_args):
        if token == "--pull" and index + 1 < len(action_args):
            pull_policy = action_args[index + 1]
        elif token.startswith("--pull="):
            pull_policy = token.split("=", 1)[1]
    if pull_policy != "always":
        add("systemd_image_pull_policy_unsafe",
            "Systemd must pull the digest-pinned production image on every start.")
    if "--build" in action_args:
        add("systemd_local_build_enabled", "Systemd must use the published candidate image without a local build.")

    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment-root", type=Path,
                        help="Absolute deployment checkout to inspect; defaults to this script's checkout")
    parser.add_argument("--bridge", default="etrader-ib-bridge")
    parser.add_argument("--broker", help="TWS or Gateway container name; omit only for an external broker")
    parser.add_argument("--expected-revision", required=True,
                        help="full source commit SHA approved for the bridge image")
    parser.add_argument("--candidate-image", required=True,
                        help="digest-pinned bridge image to deploy; it must already be available to Docker")
    parser.add_argument("--candidate-data-dir", required=True,
                        help="absolute host directory that Compose will mount at /data/ib-bridge")
    parser.add_argument("--migration-source-dir",
                        help="verify an exact data copy from the stopped active bridge directory")
    parser.add_argument("--deployment-env-file", required=True,
                        help="protected Compose interpolation file; its resolved secrets are never printed")
    parser.add_argument("--broker-profile", choices=("tws", "gw"), required=True,
                        help="production Compose broker profile to validate")
    parser.add_argument("--systemd-unit",
                        help="also verify the loaded systemd launch configuration, e.g. etrader-compose.service")
    args = parser.parse_args()
    if args.deployment_root is not None:
        if (not args.deployment_root.is_absolute() or not args.deployment_root.is_dir()
                or not all((args.deployment_root / name).is_file() for name in
                           ("docker-compose.yml", "docker-compose.production.yml"))):
            parser.error("--deployment-root must be an absolute checkout with both Compose files")
        args.deployment_root = args.deployment_root.resolve()
    root_options = ({"deployment_root": args.deployment_root} if args.deployment_root else {})
    try:
        bridge = _inspect(args.bridge)
        broker = _inspect(args.broker) if args.broker else None
        expected_backend = "gateway" if args.broker_profile == "gw" else "tws"
        report = assess(bridge, broker, args.expected_revision, expected_backend=expected_backend)
        runtime_findings = report["findings"]
        active_data_dir = _active_data_mount(bridge)
        candidate_findings = _candidate_findings(args.candidate_image, args.candidate_data_dir,
                                                 args.expected_revision,
                                                 active_data_dir,
                                                 migration_source_dir=args.migration_source_dir,
                                                 bridge_stopped=(bridge.get("State") or {}).get("Status") == "exited")
        try:
            deployment_findings = _deployment_config_findings(
                args.deployment_env_file, args.broker_profile,
                args.expected_revision, args.candidate_image, **root_options)
            deployment_config_resolved = True
        except RuntimeError:
            # Keep the runtime and candidate findings useful when the protected
            # interpolation file is absent or Compose cannot resolve it. Never
            # surface Compose stderr here because it may contain interpolated data.
            deployment_findings = [{
                "severity": "blocker",
                "code": "deployment_compose_unresolved",
                "message": "Production Compose configuration could not be resolved; verify the protected interpolation file.",
            }]
            deployment_config_resolved = False
        systemd_findings = (_systemd_launch_findings(
            args.systemd_unit, args.deployment_env_file, args.broker_profile, **root_options)
            if args.systemd_unit else [])
        if active_data_dir is None:
            candidate_findings.append({"severity": "blocker", "code": "active_data_mount_unknown",
                                       "message": "The active bridge data bind mount could not be identified for access verification."})
        report["current_runtime"] = {
            "bridge_container": args.bridge,
            "broker_container": args.broker,
            "findings": runtime_findings,
            "blocker_count": sum(item["severity"] == "blocker" for item in runtime_findings),
        }
        report["candidate"] = {
            "image": args.candidate_image,
            "expected_revision": args.expected_revision,
            "migration_copy_check_requested": args.migration_source_dir is not None,
            "findings": candidate_findings,
            "blocker_count": sum(item["severity"] == "blocker" for item in candidate_findings),
            "started": False,
        }
        report["deployment_candidate"] = {
            "broker_profile": args.broker_profile,
            "findings": deployment_findings,
            "blocker_count": sum(item["severity"] == "blocker" for item in deployment_findings),
            "compose_model_resolved": deployment_config_resolved,
        }
        report["systemd_launch"] = {
            "unit": args.systemd_unit,
            "checked": args.systemd_unit is not None,
            "findings": systemd_findings,
            "blocker_count": sum(item["severity"] == "blocker" for item in systemd_findings),
        }
        report["findings"] = runtime_findings + candidate_findings + deployment_findings + systemd_findings
        report["blocker_count"] = sum(
            item["severity"] == "blocker" for item in report["findings"])
        report["notice"] = (
            "current_runtime findings inspect the existing bridge and broker containers, "
            "including their current environment. deployment_candidate findings separately "
            "validate the proposed production Compose configuration without printing its "
            "credentials. Candidate findings check the pinned image metadata and test "
            "data-directory access with a temporary no-network container; the candidate "
            "is not started. The loaded systemd launch configuration is checked only when "
            "--systemd-unit is supplied. This does not verify broker identity or behavior, entitlements, "
            "account values, order safety, firewall rules, host log retention, artifact "
            "signatures, or production readiness."
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["blocker_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
