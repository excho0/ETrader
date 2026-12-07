from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails

from app.core.config import Settings
from app.models.trading import ComboHistoryRequest
from app.services.trading import TradingService


def query():
    return ComboHistoryRequest(symbol='AAA,BBB', currency='USD', exchange='SMART', max_bars=1,
        legs=[{'con_id':1,'ratio':1,'action':'BUY','exchange':'SMART'},
              {'con_id':2,'ratio':2,'action':'SELL','exchange':'SMART'}])


class Client:
    _session_generation = 1
    async def ensure_connected(self): pass
    def is_connected(self): return True
    async def discover_contracts(self, request):
        return [ContractDetails(contract=Contract(conId=request.con_id, secType='STK', symbol=f'S{request.con_id}', currency='USD', exchange='SMART'))]
    async def request_historical_bars(self, contract, **kwargs):
        return [SimpleNamespace(date=f'2027120{i}', open=1, high=2, low=0, close=1, volume=10) for i in (1,2)]


@pytest.mark.asyncio
async def test_leg_history_reports_independent_bars_and_truncation():
    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_combo_leg_history(query())
    assert result.complete and result.session_consistent and result.data_mode == 'unknown'
    assert [leg.leg.con_id for leg in result.legs] == [1, 2]
    assert all(item.total_bars == 2 and item.truncated and len(item.bars) == 1 for item in result.legs)
    assert 'not a combo price' in result.notice


@pytest.mark.asyncio
async def test_partial_result_contains_sanitized_broker_codes():
    service = TradingService(Settings(env='test'))
    client = Client()
    original = client.request_historical_bars
    async def history(contract, **kwargs):
        if contract.conId == 2:
            raise ValueError('Unable to load historical bars: IBKR historical request failed (code 200)')
        return await original(contract, **kwargs)
    client.request_historical_bars = history
    service._client = client
    result = await service.get_combo_leg_history(query())
    assert not result.complete and result.session_consistent
    assert result.legs[0].bars and result.legs[1].broker_error_codes == [200]
    assert result.legs[1].error and not result.legs[1].bars


@pytest.mark.asyncio
async def test_session_change_discards_all_bars():
    service = TradingService(Settings(env='test'))
    client = Client()
    original = client.request_historical_bars
    async def history(contract, **kwargs):
        values = await original(contract, **kwargs)
        if contract.conId == 2:
            client._session_generation += 1
        return values
    client.request_historical_bars = history
    service._client = client
    result = await service.get_combo_leg_history(query())
    assert not result.complete and not result.session_consistent
    assert all(not item.bars and item.error for item in result.legs)
