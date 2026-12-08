"""Exercise an isolated image's basic auth without a broker connection."""
import os

from fastapi.testclient import TestClient


REQUIRED_SETTINGS = {
    "ENV": "test",
    "AUTH_ENABLED": "true",
    "AUTH_AGENT_TOKEN": "synthetic-agent-token-0123456789",
    "AUTH_EXECUTE_TOKEN": "synthetic-execute-token-0123456789",
    "MCP_HTTP_LOCALHOST_AUTH_BYPASS": "false",
    "MCP_STDIO_AUTH_BYPASS": "false",
    "AUTO_CONNECT_ON_STARTUP": "false",
    "IB_AUTO_RECONNECT": "false",
    "IB_TARGET_MODE": "paper",
    "IB_READ_ONLY": "true",
    "ALLOW_PAPER_ORDERS": "false",
    "ALLOW_LIVE_ORDERS": "false",
}


def main() -> None:
    if any(os.environ.get(key) != expected for key, expected in REQUIRED_SETTINGS.items()):
        raise RuntimeError("Container smoke requires its isolated CI test configuration")
    # Import only after validating the synthetic, nonconnecting configuration.
    from app.main import app

    headers = {"Authorization": "Bearer synthetic-agent-token-0123456789"}
    with TestClient(app) as client:
        results = (
            ("health", client.get("/api/v1/health").status_code, 200),
            ("anonymous read", client.get("/api/v1/trading/instruments/supported").status_code, 401),
            ("agent read", client.get("/api/v1/trading/instruments/supported", headers=headers).status_code, 200),
            ("agent execute", client.post("/api/v1/trading/orders/cancel-all", headers=headers).status_code, 403),
            ("anonymous MCP", client.post("/mcp/", headers={"Accept": "application/json, text/event-stream"}).status_code, 401),
        )
        for name, actual, expected in results:
            if actual != expected:
                raise RuntimeError(f"Container smoke failed: {name} returned {actual}, expected {expected}")
    print("Isolated container authentication smoke passed")


if __name__ == "__main__":
    main()
