from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services.trading import TradingService


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['stable', 'disconnect', 'reconnect', 'account_error', 'empty', 'duplicate', 'blank', 'unknown_mode', 'wrong_mode', 'market_data_guard_failed'])
async def test_readiness_does_not_combine_sessions_or_claim_trading_readiness(state):
    service = TradingService(Settings(env='test', build_revision='0123456789abcdef0123456789abcdef01234567'))
    client = SimpleNamespace(_session_generation=1, connected=True, connected_mode='paper',
                             connected_host='127.0.0.1', connected_port=7497,
                             market_data_observation_healthy=(state != 'market_data_guard_failed'),
                             market_data_decoder_failure_message_id=(1 if state == 'market_data_guard_failed' else None))
    if state == 'unknown_mode':
        client.connected_mode = None
    if state == 'wrong_mode':
        client.connected_mode = 'live'
    client.is_connected = lambda: client.connected
    client.connection_candidates = lambda: [{'host': '127.0.0.1', 'port': 7497}]
    async def managed():
        if state == 'disconnect':
            client.connected = False
        if state == 'reconnect':
            client._session_generation += 1
        if state == 'account_error':
            raise RuntimeError('synthetic error')
        if state == 'empty':
            return []
        if state == 'duplicate':
            return ['DU_TEST', 'DU_TEST']
        if state == 'blank':
            return ['DU_TEST', ' ']
        return ['DU_TEST']
    client.managed_accounts = managed
    service._client = client
    service._approval_queue_count = lambda: 0
    result = await service.readiness()
    assert result.build_revision == '0123456789abcdef0123456789abcdef01234567'
    assert 'does not establish' in result.notice
    if state == 'stable':
        assert result.status == 'ready' and result.connected_mode == 'paper' and result.managed_accounts == ['DU_TEST']
    elif state == 'market_data_guard_failed':
        assert result.status == 'degraded' and result.connected_mode == 'paper'
        assert result.managed_accounts == ['DU_TEST']
        assert result.market_data_observation_healthy is False
        assert result.market_data_decoder_failure_message_id == 1
    else:
        assert result.status == 'degraded' and result.connected_mode is None and result.managed_accounts == []
