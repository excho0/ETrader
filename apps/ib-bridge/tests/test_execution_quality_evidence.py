from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def fill(exec_id='a.01', quantity=2, price=10, account='DU1', client_id=1, perm_id=100,
         security='STK', revision=False, side='BOT'):
    contract = SimpleNamespace(conId=123, secType=security, symbol='ABC')
    execution = SimpleNamespace(orderId=10, acctNumber=account, clientId=client_id, permId=perm_id,
        execId=exec_id, shares=quantity, price=price, side=side, pendingPriceRevision=revision)
    return SimpleNamespace(contract=contract, execution=execution)


def service_for(fills, accounts=('DU1',)):
    async def managed(): return list(accounts)
    async def cached(): return fills
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=managed, fills=cached,
                                      _session_generation=1, is_connected=lambda: True, execution_price_revision_supported=True)
    return service


@pytest.mark.asyncio
async def test_observed_fill_vwap_never_claims_quality_or_slippage():
    service = service_for([fill('a.01',2,10), fill('b.01',3,20)])
    result = await service.get_execution_quality('10')
    assert result.account == 'DU1' and result.client_id == 1 and result.perm_id == 100
    assert result.observed_fill_count == 2 and result.observed_fill_quantity == 5
    assert result.fill_price == pytest.approx(16) and result.coverage == 'cached_session_only'
    assert result.quality == 'unknown' and result.estimated_slippage is None and result.reference_price is None
    assert result.order_type is None and result.quantity is None and result.submitted_limit_price is None
    assert 'incomplete' in result.notes[0]


@pytest.mark.asyncio
async def test_account_and_client_collisions_cannot_mix():
    service = service_for([fill('a.01'), fill('b.01',client_id=2), fill('c.01',account='DU2')], ('DU1','DU2'))
    with pytest.raises(TradingValidationError, match='Select an account'):
        await service.get_execution_quality('10')
    with pytest.raises(TradingValidationError, match='ambiguous'):
        await service.get_execution_quality('10', requested_account='DU1')
    result = await service.get_execution_quality('10', requested_account='DU1', client_id=2)
    assert result.execution_ids == ['b.01'] and result.account == 'DU1'


@pytest.mark.asyncio
@pytest.mark.parametrize(('fills','match'), [
    ([fill('a.01'), fill('a.01')], 'duplicated'),
    ([fill('a.01'), fill('a.02')], 'corrections'),
    ([fill(revision=True)], 'revision'),
    ([fill(perm_id=0)], 'ambiguous'),
    ([fill(security='BAG')], 'ambiguous'),
    ([fill(price=float('nan'))], 'invalid'),
    ([fill(side='UNKNOWN')], 'invalid'),
])
async def test_ambiguous_or_unusable_fills_fail_closed(fills, match):
    with pytest.raises(TradingValidationError, match=match):
        await service_for(fills).get_execution_quality('10')


@pytest.mark.asyncio
async def test_futures_negative_prices_and_session_change():
    result = await service_for([fill(security='FUT',price=-5)]).get_execution_quality('10')
    assert result.sec_type == 'FUT' and result.instrument_type is None and result.fill_price == -5
    service = service_for([])
    async def reconnect():
        service._client._session_generation += 1
        return [fill()]
    service._client.fills = reconnect
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_execution_quality('10')


@pytest.mark.asyncio
async def test_execution_observation_rejects_mutated_account_list():
    service = service_for([fill()])
    accounts = ['DU1']
    calls = 0

    async def managed():
        nonlocal calls
        calls += 1
        if calls == 2:
            accounts.append('DU2')
        return accounts

    service._client.managed_accounts = managed
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_execution_quality('10')


@pytest.mark.asyncio
async def test_protocol_without_revision_field_fails_closed():
    service = service_for([fill(revision=False)])
    service._client.execution_price_revision_supported = False
    with pytest.raises(TradingValidationError, match='revision state is unavailable'):
        await service.get_execution_quality('10')
