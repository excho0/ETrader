"""Exercise MCP bearer, resource and tool scopes over the real HTTP app."""
from fastapi.testclient import TestClient
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from app.core.config import Settings
from app.core.security import (
    EXECUTE_SCOPE,
    READ_SCOPE,
    StaticTokenVerifier,
    require_mcp_scopes,
)

AGENT_TOKEN = "dummy-agent-token-0123456789abcdef"
EXECUTE_TOKEN = "dummy-execute-token-0123456789abcdef"
RESOURCE = "https://etrader.example/mcp/"
ISSUER = "https://etrader.example/"
PROTOCOL_VERSION = "2025-03-26"


def _app(*, wrong_resource: bool = False):
    settings = Settings(
        _env_file=None,
        env="test",
        auth_enabled=True,
        auth_agent_token=AGENT_TOKEN,
        auth_execute_token=EXECUTE_TOKEN,
        mcp_http_resource_server_url=RESOURCE,
    )
    base_verifier = StaticTokenVerifier(settings)
    verifier = base_verifier

    if wrong_resource:
        class WrongResourceVerifier(TokenVerifier):
            async def verify_token(self, token: str):
                result = await base_verifier.verify_token(token)
                return (
                    result.model_copy(update={"resource": "https://other.example/mcp/"})
                    if result
                    else None
                )

        verifier = WrongResourceVerifier()

    server = FastMCP(
        "etrader-auth-test",
        auth=AuthSettings(
            issuer_url=ISSUER,
            resource_server_url=RESOURCE,
            validate_token_resource=True,
            required_scopes=[READ_SCOPE],
        ),
        token_verifier=verifier,
        streamable_http_path="/mcp/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=["testserver"]),
    )

    @server.tool()
    async def read_probe() -> str:
        require_mcp_scopes(READ_SCOPE)
        return "read-ok"

    @server.tool()
    async def execute_probe() -> str:
        require_mcp_scopes(EXECUTE_SCOPE)
        return "execute-ok"

    return server.streamable_http_app()


def _initialize(client: TestClient, token: str | None = None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp/",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "auth-integration-test", "version": "1"},
            },
        },
    )


def _call_tool(client: TestClient, token: str, name: str):
    return client.post(
        "/mcp/",
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        },
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": {}},
        },
    )


def test_mcp_http_rejects_anonymous_and_wrong_resource_tokens():
    with TestClient(_app()) as client:
        anonymous = _initialize(client)
    assert anonymous.status_code == 401
    assert "Bearer" in anonymous.headers.get("www-authenticate", "")

    with TestClient(_app(wrong_resource=True)) as client:
        mismatched = _initialize(client, AGENT_TOKEN)
    assert mismatched.status_code == 401
    assert AGENT_TOKEN not in mismatched.text


def test_mcp_http_enforces_read_and_execute_scopes():
    with TestClient(_app()) as client:
        initialized = _initialize(client, AGENT_TOKEN)
        assert initialized.status_code == 200, initialized.text

        read = _call_tool(client, AGENT_TOKEN, "read_probe")
        assert read.status_code == 200, read.text
        assert "read-ok" in read.text

        denied = _call_tool(client, AGENT_TOKEN, "execute_probe")
        assert denied.status_code == 200, denied.text
        assert "Missing required scopes" in denied.text
        assert "execute-ok" not in denied.text

        execute = _call_tool(client, EXECUTE_TOKEN, "execute_probe")
        assert execute.status_code == 200, execute.text
        assert "execute-ok" in execute.text
