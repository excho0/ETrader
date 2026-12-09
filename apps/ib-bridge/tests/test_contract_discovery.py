from dataclasses import fields

import pytest
from ib_async import Contract, ContractDetails, IB
from pydantic import ValidationError

from app.core.config import Settings
from app.models.trading import ContractComboLeg, ContractDiscoveryRequest, DiscoveredContract
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def _connected_client(client):
    broker = IB()
    broker.isConnected = lambda: True
    client._ib = broker
    client._session_generation = 1
    async def connected(): pass
    client.ensure_connected = connected
    return broker


def test_contract_discovery_request_and_response_cover_ib_async_contract_fields():
    # Keep the generic discovery surface aligned with the pinned ib_async
    # Contract shape. A library upgrade that adds a field must make an
    # explicit schema decision here instead of silently dropping it.
    field_mapping = {
        "secType": ("sec_type", "sec_type"),
        "conId": ("con_id", "con_id"),
        "symbol": ("symbol", "symbol"),
        "lastTradeDateOrContractMonth": ("expiry", "expiry"),
        "strike": ("strike", "strike"),
        "right": ("right", "right"),
        "multiplier": ("multiplier", "multiplier"),
        "exchange": ("exchange", "exchange"),
        "primaryExchange": ("primary_exchange", "primary_exchange"),
        "currency": ("currency", "currency"),
        "localSymbol": ("local_symbol", "local_symbol"),
        "tradingClass": ("trading_class", "trading_class"),
        "includeExpired": ("include_expired", "include_expired"),
        "secIdType": ("sec_id_type", "sec_id_type"),
        "secId": ("sec_id", "sec_id"),
        "description": ("description", "description"),
        "issuerId": ("issuer_id", "issuer_id"),
        "comboLegsDescrip": ("combo_legs_description", "combo_legs_description"),
        "comboLegs": ("combo_legs", "combo_legs"),
        "deltaNeutralContract": ("delta_neutral", "delta_neutral"),
    }
    library_fields = {field.name for field in fields(Contract)}
    assert set(field_mapping) == library_fields
    for request_field, response_field in field_mapping.values():
        assert request_field in ContractDiscoveryRequest.model_fields
        assert response_field in DiscoveredContract.model_fields


@pytest.mark.parametrize("sec_type", [
    "STK", "CASH", "OPT", "FUT", "FOP", "CONTFUT", "IND", "CFD", "BOND",
    "CMDTY", "FUND", "WAR", "IOPT", "BAG", "CRYPTO", "NEWS", "EVENT", "EC",
])
async def test_discovery_preserves_security_type_and_contract_fields(sec_type):
    service = TradingService(Settings(env="test"))
    contract = Contract(secType=sec_type, conId=123, symbol="XYZ", exchange="SMART", currency="USD",
                        lastTradeDateOrContractMonth="202712", strike=100, right="C", multiplier="100")
    item = ContractDetails(contract=contract, minTick=0.01, minSize=1, sizeIncrement=1, underConId=456)

    async def discover(query): return [item, item]
    service._client.discover_contracts = discover
    response = await service.discover_contracts(ContractDiscoveryRequest(con_id=123, limit=1))
    assert response.total_matches == 2 and response.truncated
    assert response.results[0].sec_type == sec_type
    assert response.results[0].multiplier == "100"
    assert response.results[0].underlying_con_id == 456


async def test_discovery_preserves_contract_details_taxonomy_and_size_metadata():
    service = TradingService(Settings(env="test"))
    contract = Contract(secType="FUT", conId=123, symbol="ES", exchange="CME", currency="USD")
    item = ContractDetails(
        contract=contract, industry="Futures", category="Equity Index", subcategory="US Large Cap",
        mdSizeMultiplier=50, aggGroup=3,
    )

    async def discover(query): return [item]
    service._client.discover_contracts = discover
    response = await service.discover_contracts(ContractDiscoveryRequest(con_id=123))
    result = response.results[0]
    assert (result.industry, result.category, result.subcategory) == (
        "Futures", "Equity Index", "US Large Cap",
    )
    assert result.md_size_multiplier == 50
    assert result.agg_group == 3


async def test_client_forwards_contract_identity_to_broker():
    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    seen = []
    async def request(contract):
        seen.append(contract)
        return []
    broker.reqContractDetailsAsync = request
    await client.discover_contracts(ContractDiscoveryRequest(sec_type="OPT", symbol="SPY", expiry="20271217",
                                                              right="C", strike=500, exchange="SMART"))
    assert seen[0].secType == "OPT" and seen[0].lastTradeDateOrContractMonth == "20271217"
    assert seen[0].strike == 500 and seen[0].right == "C"
    await client.discover_contracts(ContractDiscoveryRequest(
        sec_type="BAG", exchange="SMART", combo_legs_description="1*101 BUY + 2*102 SELL",
        combo_legs=[
        ContractComboLeg(con_id=101, ratio=1, action="BUY", exchange="SMART"),
        ContractComboLeg(con_id=102, ratio=2, action="SELL", exchange="SMART"),
    ]))
    assert [(leg.conId, leg.ratio, leg.action) for leg in seen[1].comboLegs] == [(101, 1, "BUY"), (102, 2, "SELL")]
    assert seen[1].comboLegsDescrip == "1*101 BUY + 2*102 SELL"


async def test_discovery_rejects_results_after_reconnect():
    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    async def request(contract):
        client._session_generation += 1
        return []
    broker.reqContractDetailsAsync = request
    from app.core.errors import TradingConnectionError
    with pytest.raises(TradingConnectionError, match="session changed"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))


def test_discovery_rejects_unbounded_derivative_search():
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest(sec_type="OPT", symbol="SPY")
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest()


@pytest.mark.parametrize('sec_type', ['IOPT', 'iopt'])
@pytest.mark.parametrize('extra', [
    {'expiry': '20271217'},
    {'sec_id_type': 'ISIN', 'sec_id': 'DE000EXAMPLE'},
    {'expiry': '20271217', 'sec_id_type': 'ISIN', 'sec_id': 'DE000EXAMPLE'},
])
def test_iopt_rejects_broad_lookups_even_with_expiry_or_security_id(sec_type, extra):
    with pytest.raises(ValidationError, match='IOPT discovery requires'):
        ContractDiscoveryRequest(sec_type=sec_type, symbol='XYZ', exchange='SMART', **extra)


@pytest.mark.parametrize('identity', [
    {'con_id': 123}, {'local_symbol': 'ABC123', 'sec_type': 'IOPT'},
    {'local_symbol': 'ABC123', 'sec_type': 'iopt', 'sec_id_type': 'ISIN', 'sec_id': 'DE000EXAMPLE'},
])
def test_iopt_accepts_contract_or_local_symbol(identity):
    query = ContractDiscoveryRequest(**identity)
    assert query.con_id == 123 or query.local_symbol == 'ABC123'


def test_other_derivative_discovery_still_accepts_expiry_and_notice_explains_limit():
    from app.models.trading import ContractDiscoveryResponse
    assert ContractDiscoveryRequest(sec_type='OPT', symbol='SPY', expiry='20271217').expiry == '20271217'
    response = ContractDiscoveryResponse(results=[], returned_count=0, total_matches=0, truncated=False)
    assert 'does not limit the upstream broker response' in response.notice


async def test_discovery_redacts_broker_exception():
    from app.core.errors import TradingConnectionError

    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    async def request(contract): raise RuntimeError("dummy-secret-from-broker")
    broker.reqContractDetailsAsync = request
    with pytest.raises(TradingConnectionError) as exc:
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    assert "dummy-secret-from-broker" not in str(exc.value)


@pytest.mark.parametrize("message_id,fields", [
    (10, ["10", "88", "PRIVATE_MALFORMED_CONTRACT_ROW"]),
    (18, ["18", "1", "88", "PRIVATE_MALFORMED_BOND_ROW"]),
])
async def test_malformed_contract_details_callback_fails_closed(message_id, fields, caplog):
    from app.core.errors import TradingConnectionError

    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    decoder = broker.client.decoder

    async def request(contract):
        # ib_async normally catches and logs exceptions thrown by decoder handlers.
        decoder.interpret(fields)
        return []

    broker.reqContractDetailsAsync = request
    with pytest.raises(TradingConnectionError, match="malformed contract-details"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    assert "PRIVATE_MALFORMED" not in caplog.text
    assert decoder.handlers[message_id] is not None


async def test_null_client_reports_discovery_unavailable():
    from app.core.errors import TradingConnectionError

    service = TradingService(Settings(_env_file=None, env="test"))
    with pytest.raises(TradingConnectionError, match="not available"):
        await service.discover_contracts(ContractDiscoveryRequest(con_id=123))


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), 301])
async def test_discovery_rejects_unbounded_timeout_before_connecting(timeout):
    from unittest.mock import AsyncMock
    from app.core.errors import TradingValidationError

    client = IBGatewayClient(Settings(env="test").model_copy(update={"ib_request_timeout_seconds": timeout}))
    client.ensure_connected = AsyncMock()
    with pytest.raises(TradingValidationError, match="finite timeout"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    client.ensure_connected.assert_not_awaited()


@pytest.mark.parametrize('identity', [
    {'sec_type': 'IOPT', 'con_id': 123},
    {'sec_type': 'iopt', 'local_symbol': 'ABC123'},
])
def test_iopt_accepts_specific_identifiers(identity):
    query = ContractDiscoveryRequest(**identity)
    assert query.con_id == 123 or query.local_symbol == 'ABC123'
