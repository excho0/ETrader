from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails
from pydantic import ValidationError

from app.core.config import Settings
from app.models.trading import BrokerMarginPreviewRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


pytestmark = pytest.mark.usefixtures('mock_contract_session')


def request(**overrides):
    values = dict(con_id=123, exchange="SMART", account="DU123", action="BUY", quantity=1, limit_price=10)
    values.update(overrides)
    return BrokerMarginPreviewRequest(**values)


async def client_with_contract(sec_type="OPT", accounts=("DU123",), exchange="SMART"):
    client = IBGatewayClient(Settings(env="test"))
    seen = []
    async def discover(_):
        return [ContractDetails(contract=Contract(conId=123, secType=sec_type), validExchanges=exchange)]
    async def managed():
        return list(accounts)
    async def what_if(contract, order):
        seen.append((contract, order))
        return SimpleNamespace(initMarginChange="200", commission=1.5)
    client.discover_contracts = discover
    client.managed_accounts = managed
    client._ib = SimpleNamespace(whatIfOrderAsync=what_if)
    return client, seen


async def test_what_if_uses_explicit_account_contract_and_non_executable_flag():
    client, seen = await client_with_contract()
    contract, _ = await client.broker_margin_preview(request())
    assert contract.secType == "OPT"
    assert len(seen) == 1
    order = seen[0][1]
    assert order.whatIf is True and order.transmit is True
    assert order.account == "DU123" and order.orderType == "LMT"
    assert order.action == "BUY" and order.totalQuantity == 1 and order.lmtPrice == 10


@pytest.mark.parametrize("sec_type", ["BAG", "CONTFUT", "IND", "NEWS"])
async def test_nontradable_and_ambiguous_contracts_rejected(sec_type):
    client, seen = await client_with_contract(sec_type=sec_type)
    with pytest.raises(ValueError):
        await client.broker_margin_preview(request())
    assert seen == []


async def test_unmanaged_account_and_invalid_venue_are_rejected():
    client, seen = await client_with_contract(accounts=("DU456",))
    with pytest.raises(ValueError):
        await client.broker_margin_preview(request())
    client, seen = await client_with_contract(exchange="NYSE")
    with pytest.raises(ValueError):
        await client.broker_margin_preview(request())
    assert seen == []


@pytest.mark.parametrize("overrides", [dict(quantity=float("nan")), dict(limit_price=float("nan")), dict(account=""),
                                      dict(action="SHORT"), dict(quantity=float("inf"))])
def test_invalid_request_rejected(overrides):
    with pytest.raises(ValidationError):
        request(**overrides)


@pytest.mark.parametrize("limit_price", [-37.63, 0])
async def test_signed_prices_require_a_broker_resolved_future(limit_price):
    client, seen = await client_with_contract(sec_type="FUT")
    await client.broker_margin_preview(request(limit_price=limit_price))
    assert seen[0][1].lmtPrice == limit_price and seen[0][1].whatIf is True
    for sec_type in ("STK", "OPT", "FOP", "BOND"):
        client, seen = await client_with_contract(sec_type=sec_type)
        with pytest.raises(ValueError, match="only for resolved futures"):
            await client.broker_margin_preview(request(limit_price=limit_price))
        assert not seen


async def test_unavailable_broker_numbers_are_not_presented_as_estimates():
    service = TradingService(Settings(env="test"))
    async def preview(_):
        return (Contract(conId=123, secType="FUT"), SimpleNamespace(
            initMarginChange="1.7976931348623157E308", maintMarginChange="nan", equityWithLoanChange="-12.34",
            commission=1.7976931348623157e308, commissionCurrency="", warningText=""))
    service._client.broker_margin_preview = preview
    async def accounts(): return ['DU123']
    service._client.managed_accounts = accounts
    result = await service.broker_margin_preview(request())
    assert result.initial_margin_change is None and result.maintenance_margin_change is None
    assert result.equity_with_loan_change == "-12.34" and result.commission is None
