#!/usr/bin/env python3
"""Inspect Docker deployment settings without printing credentials or contacting the broker."""
from __future__ import annotations

import argparse
import ipaddress
import json
from pathlib import Path
import re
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
    "ENV", "IB_TARGET_MODE", "IB_READ_ONLY", "ALLOW_PAPER_ORDERS", "RISK_ALLOW_ORDERS_WITHOUT_QUOTE",
    "RISK_BLOCK_DELAYED_MARKET_ORDERS", "RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD",
    "RISK_LIVE_REQUIRE_APPROVAL",
})
_REVISION = re.compile(r"^[0-9a-f]{40}$")
_REVISION_LABEL = "org.opencontainers.image.revision"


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


def assess(bridge: dict[str, Any], broker: dict[str, Any] | None,
           expected_revision: str | None = None) -> dict[str, Any]:
    findings: list[dict[str, str]] = []
    def add(severity: str, code: str, message: str) -> None:
        findings.append({"severity": severity, "code": code, "message": message})

    def ports(container: dict[str, Any], name: str) -> None:
        state = container.get("State") or {}
        if state.get("Running") is not True:
            add("blocker", f"{name}_not_running", f"{name}: container is not confirmed running.")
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
    for key, code, wanted in (
        ("AUTH_ENABLED", "auth", True),
        ("MCP_HTTP_LOCALHOST_AUTH_BYPASS", "mcp_http_bypass", False),
        ("MCP_STDIO_AUTH_BYPASS", "mcp_stdio_bypass", False),
        ("ALLOW_LIVE_ORDERS", "live_orders", False),
        ("ENABLE_PAPER_MARGIN_PREVIEW", "paper_margin_preview", False),
        ("IB_READ_ONLY", "broker_read_only", True),
        ("ALLOW_PAPER_ORDERS", "paper_orders", False),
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

    agent = values.get("AUTH_AGENT_TOKEN", "")
    execute = values.get("AUTH_EXECUTE_TOKEN", "")
    if (agent == execute or not is_plausible_production_bearer(agent)
            or not is_plausible_production_bearer(execute)):
        add("blocker", "tokens_invalid", "Separate bearer-compatible, non-repetitive credentials are required; generate them securely.")
    if values.get("ENV") != "prod":
        add("blocker", "environment_not_prod", "ENV must be explicitly set to prod for production checks.")
    if values.get("IB_TARGET_MODE") not in {"paper", "live"}:
        add("blocker", "target_not_explicit", "IB_TARGET_MODE must explicitly select paper or live.")
    return {"blocker_count": sum(item["severity"] == "blocker" for item in findings),
            "findings": findings,
            "notice": "Configuration inspection only; the image revision label is self-reported metadata, not cryptographic provenance. This does not verify firewall rules, access from container networks, token strength, broker identity, broker-side read-only enforcement, host journal retention/access, order safety, artifact signatures, or production readiness."}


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge", default="etrader-ib-bridge")
    parser.add_argument("--broker", help="TWS or Gateway container name; omit only for an external broker")
    parser.add_argument("--expected-revision", required=True,
                        help="full source commit SHA approved for the bridge image")
    args = parser.parse_args()
    try:
        report = assess(_inspect(args.bridge), _inspect(args.broker) if args.broker else None,
                        args.expected_revision)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["blocker_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
