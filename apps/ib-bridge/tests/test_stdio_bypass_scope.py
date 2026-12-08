from types import SimpleNamespace

import pytest

from app import mcp_server
from app.core import security
from app.core.config import Settings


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
