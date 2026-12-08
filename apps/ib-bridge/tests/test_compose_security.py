import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


def test_compose_tws_uses_internal_ports_and_host_loopback(tmp_path):
    if shutil.which("docker") is None:
        pytest.skip("Docker Compose CLI is unavailable")
    root = Path(__file__).resolve().parents[3]
    environment = os.environ.copy()
    for name in ("IB_TWS_HOST", "IB_TWS_PAPER_PORT", "IB_TWS_LIVE_PORT"):
        environment.pop(name, None)
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("")
    for name in ("IB_BRIDGE_ENV_FILE", "IB_TWS_ENV_FILE", "IB_GATEWAY_ENV_FILE"):
        environment[name] = str(empty_env)
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(empty_env), "--profile", "tws", "--profile", "mcp",
         "config", "--format", "json"],
        cwd=root, env=environment, capture_output=True, text=True, check=True, timeout=20,
    )
    services = json.loads(result.stdout)["services"]
    bridge = services["ib-bridge"]["environment"]
    assert (bridge["IB_TWS_HOST"], bridge["IB_TWS_PAPER_PORT"], bridge["IB_TWS_LIVE_PORT"]) == ("ib-tws", "7499", "7498")
    for name in ("ib-bridge", "ib-tws"):
        assert services[name]["ports"]
        assert all(port.get("host_ip") == "127.0.0.1" for port in services[name]["ports"])
