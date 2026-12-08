from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import ComboHistoryRequest
from app.services.ib_client import IBGatewayClient
from app.services.products.capabilities import contract_capabilities
from app.services.trading import TradingService


def request():
    return ComboHistoryRequest(symbol='CL', currency='usd', exchange='smart', max_bars=2,
        timeframe='1 hour', duration='2 D', what_to_show='trades', use_rth=False, legs=[
            {'con_id': 101, 'ratio': 1, 'action': 'BUY', 'exchange': 'nymex'},
            {'con_id': 102, 'ratio': 1, 'action': 'SELL', 'exchange': 'nymex'}])


@pytest.mark.asyncio
async def test_combo_history_preserves_legs_and_returns_latest_bars():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    calls = []
    async def history(contract, **kwargs):
        calls.append((contract, kwargs))
        return [SimpleNamespace(date=f'2027120{i}', open=-2, high=0, low=-3, close=-1, volume=10)
                for i in range(1, 4)]
    client.request_historical_bars = history
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_history(request())
    contract, args = calls[0]
    assert contract.secType == 'BAG' and contract.symbol == 'CL' and contract.exchange == 'SMART'
    assert [(leg.conId, leg.action, leg.exchange) for leg in contract.comboLegs] == [
        (101, 'BUY', 'NYMEX'), (102, 'SELL', 'NYMEX')]
    assert args['what_to_show'] == 'TRADES' and not args['use_rth']
    assert result.total_bars == 3 and result.truncated and result.data_mode == 'unknown'
    assert [bar.time for bar in result.bars] == ['20271202', '20271203']
    assert result.bars[0].close == -1 and 'derived from leg data' in result.notice
    assert [leg.con_id for leg in result.legs] == [101, 102]


@pytest.mark.asyncio
async def test_combo_history_propagates_broker_unavailability():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    async def no_data(contract, **kwargs):
        raise ValueError('Broker did not return historical bars')
    client.request_historical_bars = no_data
    service = TradingService(Settings(env='test'))
    service._client = client
    with pytest.raises(TradingValidationError, match='did not return'):
        await service.get_combo_history(request())


def test_capabilities_distinguish_explicit_legs_from_shared_combo_id():
    bag = next(item for item in contract_capabilities().products if item.sec_type == 'BAG')
    assert bag.generic_quote == bag.generic_history == 'unsupported'
    assert bag.explicit_combo_quote == bag.explicit_combo_history == 'conditional'
    assert bag.guarded_paper_execution == 'unsupported'


@pytest.mark.asyncio
async def test_combo_history_rejects_reconnect():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def history(contract, **kwargs):
        client._session_generation += 1
        return []
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.request_historical_bars = history
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.combo_contract_history(request())
