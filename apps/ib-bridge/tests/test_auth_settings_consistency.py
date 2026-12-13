import os
import subprocess
import sys

import pytest

from app import mcp_server
from app.app import create_app
from app.core.config import get_settings


def test_explicit_auth_mismatch_fails_before_application_starts(tmp_path):
    base = get_settings()
    altered = base.model_copy(update={'auth_enabled': not base.auth_enabled, 'log_dir': str(tmp_path)})
    with pytest.raises(ValueError, match='security settings differ') as exc:
        create_app(altered)
    assert str(base.auth_agent_token or 'unlikely-secret-token') not in str(exc.value)
    assert not list(tmp_path.iterdir())


def test_initialized_mcp_rejects_later_global_security_mutation(monkeypatch):
    original = mcp_server.settings.model_copy(deep=True)
    monkeypatch.setattr(mcp_server.settings, 'auth_agent_token', 'different-token')
    with pytest.raises(ValueError, match='security settings differ'):
        mcp_server._verify_mcp_security_settings(original)


def test_app_revalidates_production_and_copies_caller_settings(tmp_path):
    original = get_settings()
    unsafe = original.model_copy(update={'env': 'prod', 'auth_enabled': False})
    with pytest.raises(ValueError, match='Production requires authentication'):
        create_app(unsafe)
    config = original.model_copy(update={'env': 'test', 'data_dir': str(tmp_path), 'log_dir': str(tmp_path)})
    app = create_app(config)
    expected = config.auth_enabled
    config.auth_enabled = not expected
    assert app.dependency_overrides[get_settings]().auth_enabled == expected


def test_http_dependencies_use_explicit_app_settings_in_isolated_process(tmp_path):
    script = '''
import json
from fastapi.testclient import TestClient
from app.app import create_app
from app.core.config import get_settings
settings = get_settings().model_copy(update={'app_name': 'configured-instance', 'env': 'test'})
app = create_app(settings)
with TestClient(app, base_url='http://127.0.0.1:8041') as client:
    url = '/api/v1/trading/instruments/supported'
    assert client.get(url).status_code == 401
    assert client.get(url, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert client.get(url, headers={'Authorization': 'Bearer agent-test-token'}).status_code == 200
    info = client.get('/api/v1/').json()
    assert info['name'] == 'configured-instance' and info['environment'] == 'test'

    mcp_url = '/mcp/'
    mcp_headers = {'accept': 'application/json, text/event-stream', 'content-type': 'application/json'}
    initialize = {
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                   'clientInfo': {'name': 'auth-integration-test', 'version': '1'}},
    }
    assert client.post(mcp_url, json=initialize, headers=mcp_headers).status_code == 401
    assert client.post(mcp_url, json=initialize,
                       headers={**mcp_headers, 'Authorization': 'Bearer wrong'}).status_code == 401
    initialized = client.post(mcp_url, json=initialize,
                              headers={**mcp_headers, 'Authorization': 'Bearer agent-test-token'})
    assert initialized.status_code == 200
    session_id = initialized.headers.get('mcp-session-id')
    assert session_id
    session_headers = {**mcp_headers, 'Authorization': 'Bearer agent-test-token',
                       'mcp-session-id': session_id, 'mcp-protocol-version': '2025-03-26'}

    def response_document(response):
        for line in response.text.splitlines():
            if line.startswith('data: '):
                return json.loads(line[6:])
        raise AssertionError('MCP response did not contain a JSON-RPC message')

    read_call = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                 'params': {'name': 'trading_contract_capabilities', 'arguments': {'sec_type': 'STK'}}}
    read_response = client.post(mcp_url, json=read_call, headers=session_headers)
    read_document = response_document(read_response)
    assert read_response.status_code == 200
    assert not read_document['result'].get('isError', False)
    assert 'Stock or ETF' in read_document['result']['content'][0]['text']

    execute_call = {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                    'params': {'name': 'trading_recover_pre_effect_guard',
                               'arguments': {'request': {'guard_id': 'a' * 24, 'actor': 'test'}}}}
    execute_response = client.post(mcp_url, json=execute_call, headers=session_headers)
    execute_document = response_document(execute_response)
    assert execute_response.status_code == 200
    assert execute_document['result']['isError']
    assert 'Missing required scopes' in execute_document['result']['content'][0]['text']
'''
    env = dict(os.environ, ENV='test', AUTH_ENABLED='true', AUTH_AGENT_TOKEN='agent-test-token',
               AUTH_EXECUTE_TOKEN='execute-test-token', AUTO_CONNECT_ON_STARTUP='false',
               MCP_HTTP_LOCALHOST_AUTH_BYPASS='false', MCP_STDIO_AUTH_BYPASS='false',
               MCP_HTTP_RESOURCE_SERVER_URL='http://127.0.0.1:8041/mcp/',
               DATA_DIR=str(tmp_path), LOG_DIR=str(tmp_path))
    subprocess.run([sys.executable, '-c', script], check=True, env=env, capture_output=True, text=True, timeout=30)
