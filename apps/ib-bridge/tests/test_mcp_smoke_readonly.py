from types import SimpleNamespace

import pytest

import scripts.mcp_smoke as mcp_smoke
from scripts.mcp_smoke import (REQUIRED_TOOLS, SmokeError, check_session, expected_account_from_args,
                               parse_args, resolve_config, validate_url)


class Session:
    def __init__(self, *, mode='paper', account='DU123', connected=True, optional=True):
        self.mode, self.account, self.connected = mode, account, connected
        self.available = REQUIRED_TOOLS | ({'trading_contract_capabilities', 'trading_search_stock_symbols'} if optional else set())
        self.calls = []
    async def initialize(self): pass
    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in self.available])
    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == 'trading_health_ready':
            data = {'target_mode':self.mode, 'connected_mode':self.mode, 'connected':self.connected,
                    'managed_accounts':[self.account]}
        elif name == 'trading_supported_instrument_types':
            data = {'supported_instrument_types':['stock', 'forex']}
        elif name == 'trading_contract_capabilities':
            data = {'products':[{'sec_type':'STK'}]}
        elif name == 'trading_search_stock_symbols':
            data = {'matches':[{'symbol':'IBKR'}]}
        else:
            raise AssertionError('Unexpected potentially unsafe tool')
        return SimpleNamespace(structuredContent=data, isError=False)


@pytest.mark.asyncio
async def test_smoke_calls_only_explicit_read_tools_after_account_check():
    session = Session()
    result = await check_session(session, 'DU123')
    assert result['orders_sent'] == 0 and result['paper_session_verified']
    assert [name for name, _ in session.calls] == ['trading_health_ready', 'trading_supported_instrument_types', 'trading_contract_capabilities', 'trading_search_stock_symbols']


@pytest.mark.asyncio
async def test_smoke_supports_dev_without_optional_new_tools():
    session = Session(optional=False)
    result = await check_session(session, 'DU123')
    assert result['instrument_type_count'] == 2 and result['capability_count'] == 0
    assert [name for name, _ in session.calls] == ['trading_health_ready', 'trading_supported_instrument_types']


@pytest.mark.asyncio
@pytest.mark.parametrize(('mode','account','connected'), [('live','DU123',True), ('paper','DU999',True), ('paper','DU123',False)])
async def test_smoke_stops_before_market_calls_on_unverified_session(mode, account, connected):
    session = Session(mode=mode, account=account, connected=connected)
    with pytest.raises(SmokeError, match='expected sole Paper account'):
        await check_session(session, 'DU123')
    assert [name for name, _ in session.calls] == ['trading_health_ready']


@pytest.mark.parametrize('url', ['http://example.com:8040/mcp/', 'http://127.0.0.1:8040/mcp/?token=x',
                                 'http://user:pass@127.0.0.1:8040/mcp/', 'http://127.0.0.1/mcp/',
                                 'https://127.0.0.1:8040/mcp/'])
def test_rejects_remote_or_unsafe_url(url):
    with pytest.raises(SmokeError):
        validate_url(url)


def test_requires_explicit_agent_token_and_paper_account(monkeypatch):
    monkeypatch.delenv('AUTH_AGENT_TOKEN', raising=False)
    with pytest.raises(SmokeError, match='agent token'):
        resolve_config({}, 'DU123')
    with pytest.raises(SmokeError, match='independently specified'):
        resolve_config({'AUTH_AGENT_TOKEN':'a','IB_PAPER_ACCOUNT':'DU123'}, None)
    assert resolve_config({'AUTH_AGENT_TOKEN':'a','IB_PAPER_ACCOUNT':'DU999'}, 'DU123') == ('a','DU123')
    with pytest.raises(SmokeError, match='independently specified'):
        resolve_config({'AUTH_AGENT_TOKEN':'a'}, ' DU123 ')
    assert validate_url('http://127.0.0.1:8040/mcp/')


def test_cli_requires_expected_account_even_when_env_file_has_one(monkeypatch):
    monkeypatch.setattr('sys.argv', ['mcp_smoke.py'])
    with pytest.raises(SystemExit) as error:
        parse_args()
    assert error.value.code == 2


def test_cli_can_prompt_for_expected_account_without_echo(monkeypatch):
    monkeypatch.setattr('sys.argv', ['mcp_smoke.py', '--prompt-for-expected-account'])
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    monkeypatch.setattr('sys.stderr.isatty', lambda: True)
    monkeypatch.setattr(mcp_smoke.getpass, 'getpass', lambda prompt: 'DU123')
    args = parse_args()
    assert expected_account_from_args(args) == 'DU123'
    assert args.expected_account is None


def test_cli_hidden_expected_account_prompt_requires_a_terminal(monkeypatch):
    monkeypatch.setattr('sys.argv', ['mcp_smoke.py', '--prompt-for-expected-account'])
    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    monkeypatch.setattr('sys.stderr.isatty', lambda: True)
    args = parse_args()
    with pytest.raises(SmokeError, match='terminal is required'):
        expected_account_from_args(args)


@pytest.mark.asyncio
async def test_run_stops_before_authenticated_session_when_anonymous_initialize_is_accepted(monkeypatch):
    created_clients = []
    requests = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, url, *, headers, json):
            requests.append((url, headers, json))
            return SimpleNamespace(status_code=200)

    def make_client(**kwargs):
        created_clients.append(kwargs)
        return Client()

    monkeypatch.setattr(mcp_smoke.httpx, 'AsyncClient', make_client)

    with pytest.raises(SmokeError, match='did not reject an unauthenticated initialize'):
        await mcp_smoke.run('http://127.0.0.1:8040/mcp/', 'agent-token', 'DU123')

    assert len(created_clients) == 1
    assert requests == [(
        'http://127.0.0.1:8040/mcp/',
        {'Accept': 'application/json, text/event-stream'},
        {
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {
                'protocolVersion': '2025-03-26', 'capabilities': {},
                'clientInfo': {'name': 'etrader-readonly-smoke', 'version': '1'},
            },
        },
    )]


def test_private_prompt_rejects_getpass_echo_fallback(monkeypatch):
    import warnings

    monkeypatch.setattr('sys.argv', ['mcp_smoke.py', '--prompt-for-expected-account'])
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    monkeypatch.setattr('sys.stderr.isatty', lambda: True)

    def fallback(_):
        warnings.warn('No private terminal', mcp_smoke.getpass.GetPassWarning, stacklevel=2)
        pytest.fail('Echo fallback must not read input')

    monkeypatch.setattr(mcp_smoke.getpass, 'getpass', fallback)
    with pytest.raises(mcp_smoke.SmokeError, match='private terminal'):
        mcp_smoke.expected_account_from_args(mcp_smoke.parse_args())
