import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def test_checked_in_broker_examples_default_to_read_only():
    gateway = dict(
        (key, value.split("#", 1)[0].strip())
        for line in (ROOT / "ib-gateway.env.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    )
    tws = dict(
        (key, value.split("#", 1)[0].strip())
        for line in (ROOT / "ib-tws.env.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    )

    assert gateway["TRADING_MODE"] == "paper"
    assert gateway["TWS_READ_ONLY_API"] == "yes"
    assert tws["READ_ONLY_API"] == "yes"


def _resolved_config(broker_profile: str) -> dict:
    with tempfile.TemporaryDirectory() as temp_dir:
        runtime_env = Path(temp_dir) / "bridge.env"
        runtime_env.write_text("ENV=prod\n", encoding="utf-8")
        environment = os.environ.copy()
        environment["IB_BRIDGE_ENV_FILE"] = str(runtime_env)
        result = subprocess.run(
            [
                "docker", "compose", "--project-directory", str(ROOT),
                "--env-file", str(ROOT / ".env.production.example"),
                "-f", str(ROOT / "docker-compose.yml"),
                "-f", str(ROOT / "docker-compose.production.yml"),
                "--profile", "mcp", "--profile", broker_profile,
                "config", "--format", "json",
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    if result.returncode != 0:
        raise AssertionError("Production Compose model did not validate")
    return json.loads(result.stdout)


def test_tws_production_profile_forces_loopback_and_safe_bridge_policy():
    config = _resolved_config("tws")
    bridge = config["services"]["ib-bridge"]
    tws = config["services"]["ib-tws"]
    interpolation = dict(
        line.split("=", 1)
        for line in (ROOT / ".env.production.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    )

    assert "build" not in bridge
    assert bridge["image"] == interpolation["IB_BRIDGE_IMAGE"]
    assert re.fullmatch(r"ghcr\.io/excho0/etrader/ib-bridge@sha256:[0-9a-f]{64}", bridge["image"])
    assert re.fullmatch(r"[0-9a-f]{40}", interpolation["APPROVED_BRIDGE_REVISION"])
    assert interpolation["IB_BRIDGE_ENV_FILE"] == "/etc/etrader/ib-bridge.env"
    data_mount = next(
        volume for volume in bridge["volumes"] if volume["target"] == "/data/ib-bridge"
    )
    assert data_mount["source"] == interpolation["IB_BRIDGE_DATA_DIR"]
    assert data_mount["source"] == "/var/lib/etrader-ib-bridge"
    runbook = (ROOT / "docs/production-runbook.md").read_text()
    assert f"--expected-revision {interpolation['APPROVED_BRIDGE_REVISION']}" in runbook
    assert f"--candidate-image {bridge['image']}" in runbook
    assert f"--candidate-data-dir {data_mount['source']}" in runbook
    assert [(port["host_ip"], port["published"]) for port in bridge["ports"]] == [
        ("127.0.0.1", "8040")
    ]
    assert all(port["host_ip"] == "127.0.0.1" for port in tws["ports"])
    assert tws["environment"]["READ_ONLY_API"] == "yes"
    assert tws["logging"] == {
        "driver": "local",
        "options": {"max-size": "10m", "max-file": "5", "compress": "true"},
    }

    environment = bridge["environment"]
    assert {key: environment[key] for key in (
        "ENV", "AUTH_ENABLED", "MCP_HTTP_LOCALHOST_AUTH_BYPASS", "MCP_STDIO_AUTH_BYPASS",
        "IB_TARGET_MODE", "IB_READ_ONLY", "ALLOW_PAPER_ORDERS", "ALLOW_LIVE_ORDERS",
        "ENABLE_PAPER_MARGIN_PREVIEW", "RISK_ALLOW_ORDERS_WITHOUT_QUOTE",
        "RISK_BLOCK_DELAYED_MARKET_ORDERS", "RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD",
        "RISK_LIVE_REQUIRE_APPROVAL", "IB_CLIENT_ID", "IB_PAPER_ACCOUNT",
    )} == {
        "ENV": "prod", "AUTH_ENABLED": "true", "MCP_HTTP_LOCALHOST_AUTH_BYPASS": "false",
        "MCP_STDIO_AUTH_BYPASS": "false", "IB_TARGET_MODE": "paper", "IB_READ_ONLY": "true",
        "IB_CLIENT_ID": "11",
        "IB_PAPER_ACCOUNT": interpolation["IB_PAPER_ACCOUNT"],
        "ALLOW_PAPER_ORDERS": "false", "ALLOW_LIVE_ORDERS": "false",
        "ENABLE_PAPER_MARGIN_PREVIEW": "false", "RISK_ALLOW_ORDERS_WITHOUT_QUOTE": "false",
        "RISK_BLOCK_DELAYED_MARKET_ORDERS": "true",
        "RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD": "true",
        "RISK_LIVE_REQUIRE_APPROVAL": "true",
    }
    assert bridge["logging"] == {
        "driver": "local",
        "options": {"max-size": "10m", "max-file": "5", "compress": "true"},
    }
    assert environment["AUTH_AGENT_TOKEN"] and environment["AUTH_EXECUTE_TOKEN"]
    assert environment["AUTH_AGENT_TOKEN"] != environment["AUTH_EXECUTE_TOKEN"]
    assert environment["AUTH_AGENT_TOKEN"] != "change-me-agent-token"
    assert environment["AUTH_EXECUTE_TOKEN"] != "change-me-execute-token"
    assert bridge["pull_policy"] == "always"


def test_gateway_production_ports_are_also_loopback_only():
    config = _resolved_config("gw")
    gateway = config["services"]["ib-gateway"]
    assert all(port["host_ip"] == "127.0.0.1" for port in gateway["ports"])
    assert gateway["environment"]["TWS_READ_ONLY_API"] == "yes"
    assert gateway["logging"] == {
        "driver": "local",
        "options": {"max-size": "10m", "max-file": "5", "compress": "true"},
    }
