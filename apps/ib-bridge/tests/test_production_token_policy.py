import json
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.security import StaticTokenVerifier, build_token_map
from app.core.token_policy import is_plausible_production_bearer
from test_deployment_preflight import AGENT_SECRET, EXEC_SECRET, container
from scripts.deployment_preflight import assess


@pytest.mark.parametrize('token', [
    'AbCdEf0123456789-._~+/qrs',
    'AbCdEf0123456789-._~+/qrs=',
    'AbCdEf0123456789-._~+/qrs==',
])
def test_accepts_supported_bearer_syntax(token):
    assert is_plausible_production_bearer(token)


@pytest.mark.parametrize('token', [
    None, '', 'short', '!' * 32, ' ' * 32, 'a' * 32, 'AbCdEf01' * 4,
    'ABCdef0123456789' * 2, 'AbCdEf0123456789-._~+/qrs===',
    'AbCdEf0123456789-._~+/q=rs', 'AbCdEf0123456789-._~+/qr s',
    'AbCdEf0123456789-._~+/qrש',
    'replace-with-a-unique-random-read-token',
    'replace-with-a-different-random-execution-token',
    'change-me-unique-token-value-0123456789',
    'example-generated-token-value-0123456789',
    'placeholder-generated-token-value-0123456789',
])
def test_rejects_invalid_or_obviously_weak_values(token):
    assert not is_plausible_production_bearer(token)


@pytest.mark.parametrize('field', ['auth_agent_token', 'auth_execute_token'])
@pytest.mark.parametrize('bad', [
    '!' * 32, 'a' * 32, 'AbCdEf01' * 4, ' ' * 32,
    'replace-with-a-unique-random-read-token',
    'replace-with-a-different-random-execution-token',
])
def test_production_validation_preflight_and_runtime_fail_closed(field, bad):
    config = dict(env='prod', auth_enabled=True, ib_target_mode='paper', ib_broker_backend='tws',
                  auth_agent_token=AGENT_SECRET, auth_execute_token=EXEC_SECRET)
    with pytest.raises(ValidationError) as captured:
        Settings(_env_file=None, **(config | {field: bad}))
    assert bad not in str(captured.value)
    assert bad not in captured.value.json()
    assert 'bearer-compatible' in str(captured.value)
    settings = Settings(_env_file=None, **config).model_copy(update={field: bad})
    for operation in (build_token_map, StaticTokenVerifier):
        with pytest.raises(ValueError, match='bearer-compatible') as runtime_error:
            operation(settings)
        assert bad not in str(runtime_error.value)
    result = assess(container({field.upper(): bad}), container())
    assert 'tokens_invalid' in {finding['code'] for finding in result['findings']}
    assert bad not in json.dumps(result)


def test_development_token_format_remains_compatible():
    settings = Settings(_env_file=None, env='test', auth_agent_token='x', auth_execute_token='!')
    assert len(build_token_map(settings)) == 2


def test_production_rejects_order_without_quote_and_preflight_flags_it():
    config = dict(env='prod', auth_enabled=True, ib_target_mode='paper', ib_broker_backend='tws',
                  auth_agent_token=AGENT_SECRET, auth_execute_token=EXEC_SECRET)
    assert Settings(_env_file=None, **config).risk_allow_orders_without_quote is False
    with pytest.raises(ValidationError, match='does not permit orders without a usable quote'):
        Settings(_env_file=None, **(config | {'risk_allow_orders_without_quote': True}))
    result = assess(container({'RISK_ALLOW_ORDERS_WITHOUT_QUOTE': 'true'}), container())
    assert 'orders_without_quote_unsafe' in {finding['code'] for finding in result['findings']}


@pytest.mark.parametrize(('field', 'bad', 'message'), [
    ('ib_read_only', False, 'requires broker API read-only mode unless Paper submissions are explicitly enabled'),
    ('allow_paper_orders', True, 'Paper order submissions require broker API write access'),
    ('allow_live_orders', True, 'disables LIVE order submissions'),
    ('enable_paper_margin_preview', True, 'disables Paper margin preview'),
])
def test_production_requires_read_only_broker_and_disables_order_paths(field, bad, message):
    config = dict(env='prod', auth_enabled=True, ib_target_mode='paper', ib_broker_backend='tws',
                  auth_agent_token=AGENT_SECRET, auth_execute_token=EXEC_SECRET)
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **(config | {field: bad}))


def test_production_allows_explicit_paper_execution_only():
    config = dict(env='prod', auth_enabled=True, ib_target_mode='paper', ib_broker_backend='tws',
                  ib_read_only=False, allow_paper_orders=True,
                  auth_agent_token=AGENT_SECRET, auth_execute_token=EXEC_SECRET)
    assert Settings(_env_file=None, **config).allow_paper_orders is True
    with pytest.raises(ValidationError, match='explicit Paper target'):
        Settings(_env_file=None, **(config | {'ib_target_mode': 'live'}))


def test_direct_preflight_help_without_pythonpath():
    environment = os.environ.copy()
    environment.pop('PYTHONPATH', None)
    result = subprocess.run([sys.executable, 'scripts/deployment_preflight.py', '--help'],
                            env=environment, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
