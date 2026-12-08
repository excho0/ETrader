from types import SimpleNamespace

import pytest
from ib_async import Contract

from app.core.errors import TradingValidationError
from app.models.trading import InstrumentContractSpec
from app.services.products.forex import ForexProductAdapter
from app.services.products.stocks import StockProductAdapter


@pytest.mark.parametrize('adapter', [StockProductAdapter(), ForexProductAdapter()])
@pytest.mark.parametrize('defect', ['multiple', 'none', 'bool', 'float', 'zero', 'sentinel', 'type', 'symbol', 'currency'])
async def test_invalid_qualification_is_rejected_without_retry(adapter, defect):
    calls = []
    async def connected(): pass
    async def qualify(contract):
        calls.append(True)
        # The real library may mutate its input, so use it to exercise that path.
        contract.conId = 123
        if defect == 'multiple':
            return [contract, contract]
        if defect == 'none':
            return [None]
        if defect == 'bool':
            contract.conId = True
        if defect == 'float':
            contract.conId = 123.0
        if defect == 'zero':
            contract.conId = 0
        if defect == 'sentinel':
            contract.conId = 2147483647
        if defect == 'type':
            contract.secType = 'BOND'
        if defect == 'symbol':
            contract.symbol = 'WRONG'
        if defect == 'currency':
            contract.currency = 'EUR'
        return [contract]
    client = SimpleNamespace(ib=SimpleNamespace(qualifyContractsAsync=qualify), ensure_connected=connected,
                             is_connected=lambda: True, _session_generation=1)
    with pytest.raises(TradingValidationError, match='qualification returned'):
        await adapter.qualify_contract(client, InstrumentContractSpec(symbol='ABC', currency='USD'))
    assert len(calls) == 1


@pytest.mark.parametrize('adapter,security_type,symbol', [(StockProductAdapter(), 'STK', 'ABC'),
                                                        (ForexProductAdapter(), 'CASH', 'EUR')])
async def test_matching_qualification_is_accepted(adapter, security_type, symbol):
    async def connected(): pass
    async def qualify(contract):
        return [Contract(conId=123, secType=security_type, symbol=symbol.lower(), currency='usd')]
    client = SimpleNamespace(ib=SimpleNamespace(qualifyContractsAsync=qualify), ensure_connected=connected,
                             is_connected=lambda: True, _session_generation=1)
    result = await adapter.qualify_contract(client, InstrumentContractSpec(symbol=symbol, currency='USD'))
    assert result.conId == 123
