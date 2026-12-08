from types import SimpleNamespace

import pytest


@pytest.fixture
def mock_contract_session(monkeypatch):
    """Give broker-free contract mapping tests a stable synthetic session."""
    from app.services.ib_client import IBGatewayClient
    from app.services.trading import _NullIBGatewayClient
    async def connected(self): pass
    for cls in (IBGatewayClient, _NullIBGatewayClient):
        monkeypatch.setattr(cls, 'ensure_connected', connected)
        monkeypatch.setattr(cls, 'is_connected', lambda self: True)
        monkeypatch.setattr(cls, '_session_generation', 1, raising=False)


@pytest.fixture
def connected_contract_stub():
    def build(**kwargs):
        async def connected(): pass
        return SimpleNamespace(ensure_connected=connected, is_connected=lambda: True,
                               _session_generation=1, **kwargs)
    return build
