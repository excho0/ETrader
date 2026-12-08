from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.models.trading import InstrumentContractSpec
from app.services.products.stocks import StockProductAdapter
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_qualification_error_payload_does_not_reach_quote_availability():
    secret = 'PRIVATE_BROKER_CANARY_0123456789'
    calls = []
    async def qualify(contract):
        calls.append(contract.exchange)
        raise ValueError(secret)
    async def connected(): pass
    client = SimpleNamespace(ib=SimpleNamespace(qualifyContractsAsync=qualify),
                             ensure_connected=connected, is_connected=lambda: True,
                             _session_generation=1)
    adapter = StockProductAdapter()
    async def market_quote(spec): return await adapter.market_quote(client, spec)
    client.market_quote = market_quote
    service = TradingService(Settings(env='test'))
    service._client = client
    async def no_venue_note(_spec): return None
    service._instrument_closed_note = no_venue_note
    result = await service.get_market_quote(InstrumentContractSpec(symbol='ABC'))
    assert calls and not result.quote_available
    assert 'Unable to qualify contract' in result.availability_note
    assert 'broker request failed' in result.availability_note
    assert secret not in result.model_dump_json()


@pytest.mark.asyncio
async def test_later_qualification_candidate_can_succeed():
    calls = []
    async def qualify(contract):
        calls.append(contract)
        if len(calls) == 1:
            raise RuntimeError('private broker payload')
        contract.conId = 123
        return [contract]
    async def connected(): pass
    client = SimpleNamespace(ib=SimpleNamespace(qualifyContractsAsync=qualify), ensure_connected=connected,
                             is_connected=lambda: True, _session_generation=1)
    result = await StockProductAdapter().qualify_contract(client, InstrumentContractSpec(symbol='ABC'))
    assert len(calls) == 2 and result is calls[1]
