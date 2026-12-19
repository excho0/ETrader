import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        ("tws", [("tws", "ib-tws", 7499)]),
        ("gateway", [("gateway", "ib-gateway", 4002)]),
        ("auto", [("gateway", "ib-gateway", 4002), ("tws", "ib-tws", 7499)]),
    ],
)
def test_connection_candidates_follow_selected_backend(backend, expected):
    client = IBGatewayClient(Settings(
        _env_file=None,
        env="test",
        ib_broker_backend=backend,
        ib_gateway_host="ib-gateway",
        ib_tws_host="ib-tws",
        ib_tws_paper_port=7499,
    ))

    candidates = client.connection_candidates()

    assert [(item["backend"], item["host"], item["port"]) for item in candidates] == expected


def test_production_requires_one_explicit_broker_backend():
    with pytest.raises(ValueError, match="Production requires an explicit TWS or Gateway backend"):
        Settings(
            _env_file=None,
            env="prod",
            auth_enabled=True,
            auth_agent_token="agent-token-0123456789abcdef0123456789",
            auth_execute_token="execute-token-fedcba9876543210fedcba98",
            ib_target_mode="paper",
            ib_broker_backend="auto",
        )


def test_unknown_broker_backend_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, env="test", ib_broker_backend="invalid")
