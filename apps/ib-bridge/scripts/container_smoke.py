"""CI smoke for an isolated container with synthetic credentials only."""
import os

from fastapi.testclient import TestClient

AGENT = "synthetic-agent-token-0123456789"
EXECUTE = "synthetic-execute-token-0123456789"
expected = {
    "ENV": "prod", "AUTH_ENABLED": "true", "AUTH_AGENT_TOKEN": AGENT, "AUTH_EXECUTE_TOKEN": EXECUTE,
    "MCP_HTTP_LOCALHOST_AUTH_BYPASS": "false", "MCP_STDIO_AUTH_BYPASS": "false",
    "IB_TARGET_MODE": "paper", "IB_READ_ONLY": "true", "AUTO_CONNECT_ON_STARTUP": "false",
    "ALLOW_PAPER_ORDERS": "false", "ALLOW_LIVE_ORDERS": "false", "ENABLE_PAPER_MARGIN_PREVIEW": "false",
}
if os.geteuid() != 10001 or os.getegid() != 10001 or any(os.environ.get(key) != value for key, value in expected.items()):
    raise RuntimeError("Smoke requires the isolated CI user and synthetic configuration")

if (os.access("/app/app", os.W_OK) or not os.access("/app/data/ib-bridge", os.W_OK)
        or not os.access("/data/ib-bridge", os.W_OK)):
    raise RuntimeError("Image code/data permissions do not match the non-root layout")

from app.app import create_app  # noqa: E402

with TestClient(create_app()) as client:
    read = "/api/v1/trading/instruments/supported"
    assert client.get("/api/v1/health").status_code == 200
    assert client.get(read).status_code == 401
    assert client.get(read, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert client.get(read, headers={"Authorization": f"Bearer {AGENT}"}).status_code == 200
    assert client.post("/api/v1/trading/orders/cancel-all", headers={"Authorization": f"Bearer {AGENT}"}).status_code == 403
print("Isolated non-root container smoke passed")
