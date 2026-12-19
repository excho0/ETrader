import pytest

from app import mcp_server
from app.core.config import Settings
from app.mcp_server import LocalhostMCPAuthBypassApp


@pytest.mark.parametrize("host, trusted", [
    ("127.0.0.1", True), ("::1", True), ("192.168.1.10", False),
    ("172.18.0.1", False), ("8.8.8.8", False), (None, False),
])
def test_only_loopback_is_trusted(host, trusted):
    assert LocalhostMCPAuthBypassApp._is_trusted_local_client(host) is trusted


@pytest.mark.asyncio
async def test_agent_bypass_never_falls_back_to_execute_token(monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "mcp_http_localhost_auth_bypass", True)
    monkeypatch.setattr(mcp_server.settings, "mcp_http_localhost_bypass_scope", "agent")
    monkeypatch.setattr(mcp_server.settings, "auth_agent_token", None)
    monkeypatch.setattr(mcp_server.settings, "auth_execute_token", "execute-secret")
    captured = []

    async def app(scope, receive, send):
        captured.extend(scope["headers"])

    await LocalhostMCPAuthBypassApp(app)(
        {"type": "http", "client": ("127.0.0.1", 1234), "headers": []}, None, None
    )
    assert not captured


def test_production_rejects_unsafe_configuration():
    valid = dict(env="prod", auth_enabled=True, auth_agent_token="dummy-agent-token-0123456789abcdef",
                 auth_execute_token="dummy-execute-token-0123456789abcd", ib_target_mode="paper",
                 ib_broker_backend="tws",
                 mcp_http_localhost_auth_bypass=False, mcp_stdio_auth_bypass=False)
    assert Settings(_env_file=None, **valid).env == "prod"
    for override in ({"auth_enabled": False}, {"mcp_http_localhost_auth_bypass": True},
                     {"mcp_stdio_auth_bypass": True}, {"auth_execute_token": "dummy-agent-token-0123456789abcdef"},
                     {"auth_agent_token": "short"}, {"ib_target_mode": "auto"}):
        with pytest.raises(ValueError):
            Settings(_env_file=None, **(valid | override))
