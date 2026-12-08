import pytest
from types import SimpleNamespace

from app import mcp_server
from app.core import security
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
    valid = dict(env="prod", auth_enabled=True, auth_agent_token="a" * 32,
                 auth_execute_token="b" * 32, ib_target_mode="paper",
                 mcp_http_localhost_auth_bypass=False, mcp_stdio_auth_bypass=False)
    assert Settings(_env_file=None, **valid).env == "prod"
    for override in ({"auth_enabled": False}, {"mcp_http_localhost_auth_bypass": True},
                     {"mcp_stdio_auth_bypass": True}, {"auth_execute_token": "a" * 32},
                     {"auth_agent_token": "short"}, {"ib_target_mode": "auto"}):
        with pytest.raises(ValueError):
            Settings(_env_file=None, **(valid | override))


def test_stdio_bypass_requires_explicit_stdio_process_and_request(monkeypatch):
    config = Settings(_env_file=None, env='test', mcp_stdio_auth_bypass=True)
    monkeypatch.setattr(security, 'get_settings', lambda: config)
    monkeypatch.setattr(security, 'get_access_token', lambda: None)
    with pytest.raises(PermissionError):
        security.require_mcp_scopes(security.EXECUTE_SCOPE)
    context = security.request_ctx.set(SimpleNamespace(request=None))
    try:
        with pytest.raises(PermissionError):
            security.require_mcp_scopes(security.EXECUTE_SCOPE)
        with security.stdio_transport_context():
            security.require_mcp_scopes(security.EXECUTE_SCOPE)
            http = security.request_ctx.set(SimpleNamespace(request=object()))
            try:
                with pytest.raises(PermissionError):
                    security.require_mcp_scopes(security.EXECUTE_SCOPE)
            finally:
                security.request_ctx.reset(http)
        with pytest.raises(PermissionError):
            security.require_mcp_scopes(security.EXECUTE_SCOPE)
    finally:
        security.request_ctx.reset(context)


def test_stdio_entrypoint_scopes_bypass_to_server_lifetime(monkeypatch):
    config = Settings(_env_file=None, env='test', mcp_stdio_auth_bypass=True)
    monkeypatch.setattr(security, 'get_settings', lambda: config)
    monkeypatch.setattr(security, 'get_access_token', lambda: None)
    monkeypatch.setattr(mcp_server, 'configure_logging', lambda *args, **kwargs: None)
    called = []
    def run():
        context = security.request_ctx.set(SimpleNamespace(request=None))
        try:
            security.require_mcp_scopes(security.READ_SCOPE)
            called.append(True)
        finally:
            security.request_ctx.reset(context)
    monkeypatch.setattr(mcp_server.mcp, 'run', run)
    mcp_server.main()
    assert called == [True]
    with pytest.raises(PermissionError):
        security.require_mcp_scopes(security.READ_SCOPE)
