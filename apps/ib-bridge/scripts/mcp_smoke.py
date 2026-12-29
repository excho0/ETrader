"""Read-only MCP smoke test; never submits, cancels or modifies broker orders."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import ipaddress
import logging
import os
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_URL = 'http://127.0.0.1:8040/mcp/'
DEFAULT_ENV_PATH = Path(__file__).resolve().parents[1] / '.env'
REQUIRED_TOOLS = {'trading_health_ready', 'trading_supported_instrument_types'}


class SmokeError(Exception):
    pass


def load_env_file(path: Path) -> dict[str, str]:
    values = {}
    if not path.exists():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return values


def validate_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        address = ipaddress.ip_address(parsed.hostname or '')
        if (parsed.scheme != 'http' or not address.is_loopback or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path != '/mcp/' or parsed.port is None):
            raise ValueError
    except ValueError as exc:
        raise SmokeError('URL must be a loopback HTTP address with an explicit port and /mcp/ path') from exc
    return url


def resolve_config(env_values: dict[str, str], expected_account: str | None) -> tuple[str, str]:
    token = os.environ.get('AUTH_AGENT_TOKEN') or env_values.get('AUTH_AGENT_TOKEN')
    if not token:
        raise SmokeError('An agent token is required')
    if (not isinstance(expected_account, str) or not expected_account.startswith('DU')
            or expected_account.strip() != expected_account):
        raise SmokeError('An independently specified expected Paper account is required')
    return token, expected_account


def payload(result) -> dict:
    value = getattr(result, 'structuredContent', None)
    if getattr(result, 'isError', False) or not isinstance(value, dict):
        raise SmokeError('A required MCP tool did not return a valid structured result')
    return value


async def check_session(session, expected_account: str) -> dict[str, object]:
    await session.initialize()
    available = {tool.name for tool in (await session.list_tools()).tools}
    if not REQUIRED_TOOLS <= available:
        raise SmokeError('The server is missing a required read-only tool')
    health = payload(await session.call_tool('trading_health_ready', {}))
    if (health.get('target_mode') != 'paper' or health.get('connected_mode') != 'paper'
            or health.get('connected') is not True or health.get('managed_accounts') != [expected_account]):
        raise SmokeError('The broker session does not match the expected sole Paper account')
    supported = payload(await session.call_tool('trading_supported_instrument_types', {}))
    if not isinstance(supported.get('supported_instrument_types'), list) or not supported['supported_instrument_types']:
        raise SmokeError('Supported instrument types were unavailable')
    capability_count = 0
    search_count = 0
    if 'trading_contract_capabilities' in available:
        capabilities = payload(await session.call_tool('trading_contract_capabilities', {}))
        if not isinstance(capabilities.get('products'), list) or not capabilities['products']:
            raise SmokeError('Contract capabilities were unavailable')
        capability_count = len(capabilities['products'])
    if 'trading_search_stock_symbols' in available:
        matches = payload(await session.call_tool('trading_search_stock_symbols',
            {'query': {'pattern': 'IBKR', 'limit': 3}}))
        if not isinstance(matches.get('matches'), list) or not matches['matches']:
            raise SmokeError('Broker stock search returned no results')
        search_count = len(matches['matches'])
    return {'status': 'passed', 'paper_session_verified': True,
            'instrument_type_count': len(supported['supported_instrument_types']),
            'capability_count': capability_count, 'search_match_count': search_count,
            'orders_sent': 0}


async def run(url: str, token: str, expected_account: str) -> dict[str, object]:
    url = validate_url(url)
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=30.0) as client:
        response = await client.post(url, headers={'Accept': 'application/json, text/event-stream'}, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                'protocolVersion': '2025-03-26', 'capabilities': {},
                'clientInfo': {'name': 'etrader-readonly-smoke', 'version': '1'}}})
        if response.status_code != 401:
            raise SmokeError('MCP did not reject an unauthenticated initialize request')
    headers = {'Authorization': f'Bearer {token}'}
    async with httpx.AsyncClient(headers=headers, timeout=30.0, trust_env=False, follow_redirects=False) as client:
        async with streamable_http_client(url, http_client=client) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                return await check_session(session, expected_account)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default=os.environ.get('IB_BRIDGE_MCP_URL', DEFAULT_URL))
    parser.add_argument('--env-file', type=Path, default=DEFAULT_ENV_PATH)
    expected = parser.add_mutually_exclusive_group(required=True)
    expected.add_argument('--expected-account',
                          help='Paper account independently confirmed in IBKR')
    expected.add_argument('--prompt-for-expected-account', action='store_true',
                          help='prompt without echo for the Paper account independently confirmed in IBKR')
    parser.add_argument('--no-execution', action='store_true', help='Retained for compatibility; execution is always disabled')
    return parser.parse_args()


def expected_account_from_args(args: argparse.Namespace) -> str | None:
    if not args.prompt_for_expected_account:
        return args.expected_account
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SmokeError('A terminal is required for the hidden expected-account prompt')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            return getpass.getpass('Paper account independently confirmed in IBKR (input hidden): ')
    except (getpass.GetPassWarning, EOFError) as exc:
        raise SmokeError('A private terminal is required for account input') from exc


def main() -> int:
    logging.disable(logging.CRITICAL)
    args = parse_args()
    try:
        account = expected_account_from_args(args)
        token, account = resolve_config(load_env_file(args.env_file), account)
        result = asyncio.run(run(args.url, token, account))
    except (SmokeError, OSError, ValueError, httpx.HTTPError) as exc:
        print(f'Smoke failed: {exc if isinstance(exc, SmokeError) else "connection or configuration error"}', file=sys.stderr)
        return 1
    except Exception:
        print('Smoke failed: MCP protocol or connection error', file=sys.stderr)
        return 1
    print(f"Read-only Paper smoke passed: {result['instrument_type_count']} instrument types, "
          f"{result['capability_count']} optional capabilities, {result['search_match_count']} optional search results, no orders sent.")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
