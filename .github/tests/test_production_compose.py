import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_checked_in_broker_examples_default_to_read_only():
    gateway = {
        key: value.split("#", 1)[0].strip()
        for line in (ROOT / "ib-gateway.env.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    }
    tws = {
        key: value.split("#", 1)[0].strip()
        for line in (ROOT / "ib-tws.env.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    }

    assert gateway["TRADING_MODE"] == "paper"
    assert gateway["TWS_READ_ONLY_API"] == "yes"
    production = {
        key: value.split("#", 1)[0].strip()
        for line in (ROOT / ".env.production.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    }
    assert tws["READ_ONLY_API"] == "yes"
    assert tws["RDP_PASSWORD"] == "change-me"
    assert "PASSWD" not in tws
    assert production["IB_EXECUTION_OBSERVER_CLIENT_ID"] != production["IB_CLIENT_ID"]


def _resolved_config(broker_profile: str, compose_env_file: Path | None = None) -> dict:
    with tempfile.TemporaryDirectory() as temp_dir:
        runtime_env = Path(temp_dir) / "bridge.env"
        tws_env = Path(temp_dir) / "ib-tws.env"
        gateway_env = Path(temp_dir) / "ib-gateway.env"
        runtime_env.write_text("ENV=prod\n", encoding="utf-8")
        environment = os.environ.copy()
        environment["IB_BROKER_BACKEND"] = "tws" if broker_profile == "tws" else "gateway"
        environment["IB_BRIDGE_ENV_FILE"] = str(runtime_env)
        if broker_profile == "tws":
            tws_env.write_text(
                "TRADING_MODE=paper\nRDP_PASSWORD=rdp-test-sentinel\nTWS_ENV_FILE_SENTINEL=tws-only\n",
                encoding="utf-8",
            )
            environment["IB_TWS_ENV_FILE"] = str(tws_env)
            environment.pop("IB_GATEWAY_ENV_FILE", None)
        else:
            gateway_env.write_text("TRADING_MODE=paper\nGATEWAY_ENV_FILE_SENTINEL=gateway-only\n", encoding="utf-8")
            environment["IB_GATEWAY_ENV_FILE"] = str(gateway_env)
            environment.pop("IB_TWS_ENV_FILE", None)
        result = subprocess.run(
            [
                "docker", "compose", "--project-directory", str(ROOT),
                "--env-file", str(compose_env_file or ROOT / ".env.production.example"),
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


def test_production_compose_requires_execution_observer_client_id(tmp_path):
    template = (ROOT / ".env.production.example").read_text(encoding="utf-8")
    without_observer = "\n".join(
        line for line in template.splitlines()
        if not line.startswith("IB_EXECUTION_OBSERVER_CLIENT_ID=")
    ) + "\n"
    env_file = tmp_path / "production.env"
    env_file.write_text(without_observer, encoding="utf-8")

    try:
        _resolved_config("tws", env_file)
    except AssertionError as exc:
        assert "Production Compose model did not validate" in str(exc)
    else:
        raise AssertionError("Production Compose accepted a missing execution observer client ID")


def test_production_broker_credentials_must_be_provided_outside_the_checkout(tmp_path):
    bridge_env = tmp_path / "bridge.env"
    tws_env = tmp_path / "ib-tws.env"
    gateway_env = tmp_path / "ib-gateway.env"
    bridge_env.write_text("ENV=prod\n", encoding="utf-8")
    tws_env.write_text("TRADING_MODE=paper\n", encoding="utf-8")
    gateway_env.write_text("TRADING_MODE=paper\n", encoding="utf-8")

    for profile, missing_env, missing_variable in (
        ("tws", tws_env, "IB_TWS_ENV_FILE"),
        ("gw", gateway_env, "IB_GATEWAY_ENV_FILE"),
    ):
        original = missing_env.read_text(encoding="utf-8")
        missing_env.unlink()
        environment = os.environ.copy()
        environment.update({
            "IB_BRIDGE_ENV_FILE": str(bridge_env),
            "IB_TWS_ENV_FILE": str(tws_env),
            "IB_GATEWAY_ENV_FILE": str(gateway_env),
        })
        result = subprocess.run(
            [
                "docker", "compose", "--project-directory", str(ROOT),
                "--env-file", str(ROOT / ".env.production.example"),
                "-f", str(ROOT / "docker-compose.yml"),
                "-f", str(ROOT / "docker-compose.production.yml"),
                "--profile", "mcp", "--profile", profile, "config", "--format", "json",
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode != 0, f"Compose accepted missing {missing_variable} credentials"
        missing_env.write_text(original, encoding="utf-8")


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
    assert interpolation["IB_BRIDGE_ENV_FILE"] == "/etc/etrader/production.env"
    assert interpolation["IB_TWS_ENV_FILE"] == "/etc/etrader/ib-tws.env"
    data_mount = next(
        volume for volume in bridge["volumes"] if volume["target"] == "/data/ib-bridge"
    )
    assert data_mount["source"] == interpolation["IB_BRIDGE_DATA_DIR"]
    assert data_mount["source"] == "/var/lib/etrader-ib-bridge"
    runbook = (ROOT / "docs/production-runbook.md").read_text()
    assert f"--expected-revision {interpolation['APPROVED_BRIDGE_REVISION']}" in runbook
    assert f"--candidate-image {bridge['image']}" in runbook
    # This runbook command targets the already-running host and must retain its
    # active data path. The example environment's /var/lib path is for new hosts.
    assert "--candidate-data-dir /home/void/.local/share/etrader/ib-bridge" in runbook
    assert [(port["host_ip"], port["published"]) for port in bridge["ports"]] == [
        ("127.0.0.1", "8040")
    ]
    assert all(port["host_ip"] == "127.0.0.1" for port in tws["ports"])
    assert tws["environment"]["READ_ONLY_API"] == "yes"
    assert tws["environment"]["TWS_ACCEPT_INCOMING"] == "accept"
    assert tws["environment"]["TWS_ENV_FILE_SENTINEL"] == "tws-only"
    assert tws["environment"]["RDP_PASSWORD"] == "rdp-test-sentinel"
    assert "TWS_ENV_FILE_SENTINEL" not in bridge["environment"]
    assert tws["logging"] == {
        "driver": "local",
        "options": {"max-size": "10m", "max-file": "5", "compress": "true"},
    }

    environment = bridge["environment"]
    assert environment["IB_BROKER_BACKEND"] == "tws"
    assert {key: environment[key] for key in (
        "ENV", "AUTH_ENABLED", "MCP_HTTP_LOCALHOST_AUTH_BYPASS", "MCP_STDIO_AUTH_BYPASS",
        "IB_BROKER_BACKEND", "IB_TARGET_MODE", "IB_READ_ONLY", "ALLOW_PAPER_ORDERS", "ALLOW_LIVE_ORDERS",
        "ENABLE_PAPER_MARGIN_PREVIEW", "RISK_ALLOW_ORDERS_WITHOUT_QUOTE",
        "RISK_BLOCK_DELAYED_MARKET_ORDERS", "RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD",
        "RISK_LIVE_REQUIRE_APPROVAL", "IB_CLIENT_ID", "IB_EXECUTION_OBSERVER_CLIENT_ID", "IB_PAPER_ACCOUNT",
    )} == {
        "ENV": "prod", "AUTH_ENABLED": "true", "MCP_HTTP_LOCALHOST_AUTH_BYPASS": "false",
        "MCP_STDIO_AUTH_BYPASS": "false", "IB_BROKER_BACKEND": "tws", "IB_TARGET_MODE": "paper", "IB_READ_ONLY": "true",
        "IB_CLIENT_ID": "11",
        "IB_EXECUTION_OBSERVER_CLIENT_ID": interpolation["IB_EXECUTION_OBSERVER_CLIENT_ID"],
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
    bridge = config["services"]["ib-bridge"]
    assert bridge["environment"]["IB_BROKER_BACKEND"] == "gateway"
    assert all(port["host_ip"] == "127.0.0.1" for port in gateway["ports"])
    assert gateway["environment"]["TWS_READ_ONLY_API"] == "yes"
    assert gateway["environment"]["GATEWAY_ENV_FILE_SENTINEL"] == "gateway-only"
    assert gateway["environment"]["GATEWAY_ENV_FILE_SENTINEL"] == "gateway-only"
    assert gateway["logging"] == {
        "driver": "local",
        "options": {"max-size": "10m", "max-file": "5", "compress": "true"},
    }


def test_tws_healthcheck_requires_the_local_paper_api_socket():
    config = _resolved_config("tws")
    healthcheck = config["services"]["ib-tws"]["healthcheck"]
    command = " ".join(healthcheck["test"])

    assert "127.0.0.1/7497" in command
    assert healthcheck["interval"] == "30s"
    assert healthcheck["timeout"] == "5s"
    assert healthcheck["retries"] == 3
