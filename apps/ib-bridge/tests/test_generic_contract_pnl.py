from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import GenericContractPnLRequest
from app.services.trading import TradingService


def client_for(sec_type, *, observe=None):
    client = SimpleNamespace(_session_generation=1, connected=True)
    async def accounts(): return ['DU123']
    async def discover(query):
        return [ContractDetails(contract=Contract(conId=123, secType=sec_type, symbol='ABC', currency='USD'))]
    async def pnl(**kwargs): return observe
    client.managed_accounts, client.discover_contracts, client.observe_generic_pnl_single = accounts, discover, pnl
    client.is_connected = lambda: client.connected
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize('sec_type', ['STK', 'OPT', 'FUT', 'FOP', 'BOND', 'CRYPTO', 'EVENT'])
async def test_generic_pnl_supports_contract_types_without_inventing_values(sec_type):
    service = TradingService(Settings(env='test'))
    service._client = client_for(sec_type, observe=(None, None))
    result = await service.get_generic_contract_pnl(GenericContractPnLRequest(con_id=123, exchange='smart'))
    assert result.sec_type == sec_type and result.exchange == 'SMART'
    assert result.position is None and result.value is None and result.observed_at is None
    assert result.value_currency is None and 'not product risk' in result.notice


@pytest.mark.asyncio
async def test_generic_pnl_preserves_callback_zero_and_signed_values():
    service = TradingService(Settings(env='test'))
    pnl = SimpleNamespace(account='DU123', modelCode='', conId=123, position=0, value=-10,
                          dailyPnL=-2, realizedPnL=0, unrealizedPnL=float('nan'))
    service._client = client_for('FUT', observe=(pnl, datetime.now(UTC)))
    result = await service.get_generic_contract_pnl(GenericContractPnLRequest(con_id=123, exchange='CME'))
    assert result.position == 0 and result.value == -10 and result.daily_pnl == -2
    assert result.realized_pnl == 0 and result.unrealized_pnl is None and result.observed_at is not None
    assert result.value_currency is None


@pytest.mark.asyncio
@pytest.mark.parametrize('sec_type', ['BAG', 'CONTFUT'])
async def test_generic_pnl_rejects_ambiguous_contracts(sec_type):
    service = TradingService(Settings(env='test'))
    service._client = client_for(sec_type, observe=(None, None))
    with pytest.raises(TradingValidationError, match='unique non-combination'):
        await service.get_generic_contract_pnl(GenericContractPnLRequest(con_id=123, exchange='SMART'))


@pytest.mark.parametrize('sec_type', ['NEWS', 'FUT+CONTFUT'])
async def test_generic_pnl_rejects_discovery_only_selectors(sec_type):
    service = TradingService(Settings(env='test'))
    service._client = client_for(sec_type, observe=(None, None))
    with pytest.raises(TradingValidationError, match='discovery-only'):
        await service.get_generic_contract_pnl(GenericContractPnLRequest(con_id=123, exchange='SMART'))


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['foreign', 'ambiguous', 'reconnect', 'wrong_callback'])
async def test_generic_pnl_rejects_identity_or_session_mismatch(failure):
    service = TradingService(Settings(env='test'))
    service._client = client = client_for('OPT', observe=(None, None))
    query = GenericContractPnLRequest(con_id=123, exchange='SMART', account='DU999' if failure == 'foreign' else None)
    if failure == 'ambiguous':
        async def discover(query):
            contract = ContractDetails(contract=Contract(conId=123, secType='OPT'))
            return [contract, contract]
        client.discover_contracts = discover
    if failure == 'reconnect':
        async def pnl(**kwargs):
            client._session_generation += 1
            return None, None
        client.observe_generic_pnl_single = pnl
    if failure == 'wrong_callback':
        async def pnl(**kwargs):
            return SimpleNamespace(account='DU123', modelCode='', conId=999), datetime.now(UTC)
        client.observe_generic_pnl_single = pnl
    with pytest.raises(TradingValidationError):
        await service.get_generic_contract_pnl(query)


@pytest.mark.asyncio
async def test_generic_pnl_rejects_mutated_managed_accounts_before_subscribing():
    service = TradingService(Settings(env='test'))
    service._client = client = client_for('OPT', observe=(None, None))
    accounts = ['DU123']
    calls = 0
    async def managed():
        nonlocal calls
        calls += 1
        if calls == 2:
            accounts.append('DU456')
        return accounts
    client.managed_accounts = managed
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_generic_contract_pnl(GenericContractPnLRequest(con_id=123, exchange='SMART'))
