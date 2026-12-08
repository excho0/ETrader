from types import SimpleNamespace

import pytest

from app.core.errors import TradingConnectionError
from app.models.trading import InstrumentContractSpec
from app.services.products.forex import ForexProductAdapter
from app.services.products.stocks import StockProductAdapter


@pytest.mark.parametrize('adapter', [StockProductAdapter(), ForexProductAdapter()])
@pytest.mark.parametrize('change', ['generation', 'object', 'disconnect'])
@pytest.mark.parametrize('failure', [False, True])
async def test_qualification_rejects_session_changes_without_retry(adapter, change, failure):
    calls = []
    async def connected(): pass
    client = SimpleNamespace(_session_generation=1, connected=True, ensure_connected=connected)
    client.is_connected = lambda: client.connected
    async def qualify(contract):
        calls.append(contract)
        if change == 'generation':
            client._session_generation += 1
        elif change == 'object':
            client.ib = SimpleNamespace(qualifyContractsAsync=qualify)
        else:
            client.connected = False
        if failure:
            raise ValueError('private broker error')
        return [contract]
    original = SimpleNamespace(qualifyContractsAsync=qualify)
    client.ib = original
    with pytest.raises(TradingConnectionError, match='session changed') as error:
        await adapter.qualify_contract(client, InstrumentContractSpec(symbol='EUR', currency='USD'))
    assert len(calls) == 1
    assert 'private broker error' not in str(error.value)


@pytest.mark.parametrize('adapter', [StockProductAdapter(), ForexProductAdapter()])
@pytest.mark.parametrize('generation', [0, -1, True])
async def test_qualification_requires_valid_connected_session(adapter, generation):
    calls = []
    async def connected(): pass
    async def qualify(contract):
        calls.append(contract)
        return [contract]
    client = SimpleNamespace(ib=SimpleNamespace(qualifyContractsAsync=qualify),
        ensure_connected=connected, is_connected=lambda: True, _session_generation=generation)
    with pytest.raises(TradingConnectionError, match='connected broker session'):
        await adapter.qualify_contract(client, InstrumentContractSpec(symbol='EUR', currency='USD'))
    assert not calls
