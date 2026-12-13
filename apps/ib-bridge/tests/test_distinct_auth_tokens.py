import json
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.security import (
    DIAGNOSTICS_SCOPE,
    EXECUTE_SCOPE,
    PREVIEW_SCOPE,
    READ_SCOPE,
    StaticTokenVerifier,
    build_token_map,
)

AGENT = "dummy-agent-canary-0123456789abcdef"
EXECUTE = "dummy-execute-canary-0123456789ab"


def test_default_mcp_resource_uri_matches_mounted_http_endpoint():
    settings = Settings(_env_file=None, env="test")
    resource = urlsplit(settings.mcp_http_resource_server_url)
    assert resource.path == "/mcp/"
    assert resource.hostname == settings.mcp_http_host == "127.0.0.1"
    assert resource.port == settings.mcp_http_port


@pytest.mark.parametrize("environment", ["dev", "test", "prod"])
@pytest.mark.parametrize("auth_enabled", [True, False])
def test_duplicate_credentials_rejected_without_revealing_token(environment, auth_enabled):
    with pytest.raises(ValidationError) as captured:
        Settings(
            _env_file=None,
            env=environment,
            auth_enabled=auth_enabled,
            auth_agent_token=AGENT,
            auth_execute_token=AGENT,
            ib_target_mode="paper",
        )
    error = captured.value
    assert (
        AGENT not in str(error) and AGENT not in error.json() and AGENT not in repr(error.errors())
    )
    assert "tokens must be distinct" in str(error)


def test_runtime_mutation_or_unvalidated_copy_cannot_escalate_agent_scope():
    settings = Settings(
        _env_file=None,
        env="test",
        auth_enabled=True,
        auth_agent_token=AGENT,
        auth_execute_token=EXECUTE,
    )
    copied = settings.model_copy(update={"auth_execute_token": AGENT})
    for invalid in (copied,):
        with pytest.raises(ValueError, match="tokens must be distinct") as captured:
            build_token_map(invalid)
        assert AGENT not in str(captured.value)
        with pytest.raises(ValueError, match="tokens must be distinct"):
            StaticTokenVerifier(invalid)
    settings.auth_execute_token = AGENT
    with pytest.raises(ValueError, match="tokens must be distinct"):
        build_token_map(settings)


async def test_distinct_tokens_keep_read_and_execute_scopes_separate():
    settings = Settings(
        _env_file=None,
        env="test",
        auth_enabled=True,
        auth_agent_token=AGENT,
        auth_execute_token=EXECUTE,
    )
    principals = build_token_map(settings)
    assert principals[AGENT].scopes == {READ_SCOPE, DIAGNOSTICS_SCOPE, PREVIEW_SCOPE}
    assert principals[EXECUTE].scopes == {
        READ_SCOPE,
        DIAGNOSTICS_SCOPE,
        PREVIEW_SCOPE,
        EXECUTE_SCOPE,
    }
    verifier = StaticTokenVerifier(settings)
    agent_token = await verifier.verify_token(AGENT)
    execute_token = await verifier.verify_token(EXECUTE)
    assert EXECUTE_SCOPE not in agent_token.scopes
    assert EXECUTE_SCOPE in execute_token.scopes
    assert agent_token.resource == execute_token.resource == settings.mcp_http_resource_server_url


async def test_mcp_auth_requires_token_resource_to_match_configured_server():
    from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
    from mcp.server.auth.provider import AccessToken
    from pydantic import AnyHttpUrl

    settings = Settings(
        _env_file=None,
        env="test",
        auth_enabled=True,
        auth_agent_token=AGENT,
        auth_execute_token=EXECUTE,
        mcp_http_resource_server_url="https://etrader.example/mcp",
    )
    verifier = StaticTokenVerifier(settings)
    backend = BearerAuthBackend(verifier, resource_server_url=AnyHttpUrl(settings.mcp_http_resource_server_url))
    valid = await verifier.verify_token(AGENT)
    wrong_resource = AccessToken(
        token=AGENT,
        client_id="etrader-static-client",
        scopes=[READ_SCOPE],
        resource="https://other.example/mcp",
    )
    assert backend._issued_for_this_resource(valid.resource)
    assert not backend._issued_for_this_resource(wrong_resource.resource)


def test_http_access_remains_scoped_and_mutated_collision_fails_closed():
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.core.security import require_http_scopes

    settings = Settings(
        _env_file=None,
        env="test",
        auth_enabled=True,
        auth_agent_token=AGENT,
        auth_execute_token=EXECUTE,
    )
    app = FastAPI()
    app.dependency_overrides[get_settings] = lambda: settings

    @app.get("/execute", dependencies=[Depends(require_http_scopes(EXECUTE_SCOPE))])
    def execute():
        return {"ok": True}

    with TestClient(app, raise_server_exceptions=False) as http:
        assert http.get("/execute", headers={"Authorization": "Bearer " + AGENT}).status_code == 403
        assert (
            http.get("/execute", headers={"Authorization": "Bearer " + EXECUTE}).status_code == 200
        )
        settings.auth_execute_token = AGENT
        response = http.get("/execute", headers={"Authorization": "Bearer " + AGENT})
        assert response.status_code == 500 and AGENT not in response.text
        assert AGENT not in json.dumps({"status": response.status_code, "body": response.text})


def test_application_revalidates_unchecked_copy_before_startup(tmp_path):
    from app.app import create_app

    settings = Settings(
        _env_file=None,
        env="test",
        auth_enabled=True,
        auth_agent_token=AGENT,
        auth_execute_token=EXECUTE,
        data_dir=str(tmp_path),
        log_dir=str(tmp_path),
    )
    unchecked = settings.model_copy(update={"auth_execute_token": AGENT})
    with pytest.raises(ValidationError) as captured:
        create_app(unchecked)
    assert "tokens must be distinct" in str(captured.value)
    assert AGENT not in str(captured.value) and AGENT not in captured.value.json()
    assert not list(tmp_path.iterdir())
