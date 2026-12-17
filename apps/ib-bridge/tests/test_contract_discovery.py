from dataclasses import fields

import pytest
from ib_async import Contract, ContractDetails, IB
from pydantic import ValidationError

from app.core.config import Settings
from app.models.trading import (
    ContractComboLeg,
    ContractDiscoveryRequest,
    DeltaNeutralFields,
    DiscoveredContract,
)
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
        "lastTradeDate": ("last_trade_date", "last_trade_date"),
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


async def test_contract_discovery_round_trips_every_contract_field():
    leg = ContractComboLeg(
        con_id=321, ratio=2, action="SELL", exchange="SMART", open_close=1,
        short_sale_slot=2, designated_location="NYSE", exempt_code=7,
    )
    delta_neutral = DeltaNeutralFields(con_id=654, delta=0.25, price=123.45)
    query = ContractDiscoveryRequest(
        sec_type="BAG", con_id=987, symbol="XYZ", expiry="202701", last_trade_date="20270115", strike=123.5,
        right="C", multiplier="100", exchange="SMART", primary_exchange="NYSE",
        currency="USD", local_symbol="XYZ270101C00123500", trading_class="XYZ",
        include_expired=True, sec_id_type="ISIN", sec_id="US0378331005",
        description="sample contract", issuer_id="issuer-1",
        combo_legs_description="2*321 SELL", combo_legs=[leg], delta_neutral=delta_neutral,
    )
    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    requested = []

    async def broker_discovery(contract):
        requested.append(contract)
        return [ContractDetails(contract=contract)]

    broker.reqContractDetailsAsync = broker_discovery
    service = TradingService(Settings(env="test"))
    service._client = client
    result = await service.discover_contracts(query)

    assert len(requested) == 1 and len(result.results) == 1
    sent = requested[0]
    observed = result.results[0]
    field_mapping = {
        "secType": ("sec_type", "BAG"),
        "conId": ("con_id", 987),
        "symbol": ("symbol", "XYZ"),
        "lastTradeDateOrContractMonth": ("expiry", "202701"),
        "lastTradeDate": ("last_trade_date", "20270115"),
        "strike": ("strike", 123.5),
        "right": ("right", "C"),
        "multiplier": ("multiplier", "100"),
        "exchange": ("exchange", "SMART"),
        "primaryExchange": ("primary_exchange", "NYSE"),
        "currency": ("currency", "USD"),
        "localSymbol": ("local_symbol", "XYZ270101C00123500"),
        "tradingClass": ("trading_class", "XYZ"),
        "includeExpired": ("include_expired", True),
        "secIdType": ("sec_id_type", "ISIN"),
        "secId": ("sec_id", "US0378331005"),
        "description": ("description", "sample contract"),
        "issuerId": ("issuer_id", "issuer-1"),
        "comboLegsDescrip": ("combo_legs_description", "2*321 SELL"),
    }
    for broker_field, (model_field, expected) in field_mapping.items():
        assert getattr(sent, broker_field) == expected
        assert getattr(observed, model_field) == expected

    sent_leg = sent.comboLegs[0]
    observed_leg = observed.combo_legs[0]
    expected_leg = (321, 2, "SELL", "SMART", 1, 2, "NYSE", 7)
    assert (sent_leg.conId, sent_leg.ratio, sent_leg.action, sent_leg.exchange,
            sent_leg.openClose, sent_leg.shortSaleSlot, sent_leg.designatedLocation,
            sent_leg.exemptCode) == expected_leg
    assert (observed_leg.con_id, observed_leg.ratio, observed_leg.action, observed_leg.exchange,
            observed_leg.open_close, observed_leg.short_sale_slot, observed_leg.designated_location,
            observed_leg.exempt_code) == expected_leg

    sent_delta = sent.deltaNeutralContract
    observed_delta = observed.delta_neutral
    assert (sent_delta.conId, sent_delta.delta, sent_delta.price) == (654, 0.25, 123.45)
    assert (observed_delta.con_id, observed_delta.delta, observed_delta.price) == (654, 0.25, 123.45)


@pytest.mark.parametrize("sec_type", [
    "STK", "CASH", "OPT", "FUT", "FOP", "CONTFUT", "IND", "CFD", "BOND",
    "CMDTY", "FUND", "WAR", "IOPT", "BAG", "CRYPTO", "NEWS",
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
        aggGroup=3,
    )

    async def discover(query): return [item]
    service._client.discover_contracts = discover
    response = await service.discover_contracts(ContractDiscoveryRequest(con_id=123))
    result = response.results[0]
    assert (result.industry, result.category, result.subcategory) == (
        "Futures", "Equity Index", "US Large Cap",
    )
    assert result.md_size_multiplier is None
    assert result.agg_group == 3


async def test_event_and_fund_metadata_from_ib_async_are_preserved():
    contract = Contract(secType="OPT", conId=778, symbol="ELECTION", currency="USD", exchange="FORECASTX")
    detail = ContractDetails(
        contract=contract, minAlgoSize=1.0, lastPricePrecision=2, lastSizePrecision=0,
        fundName="Example fund", fundFamily="Example family", fundType="ETF",
        fundFrontLoad="0.0", fundBackLoad="0.0", fundBackLoadTimeInterval="None",
        fundManagementFee="0.1", fundClosed=True, fundClosedForNewInvestors=False,
        fundClosedForNewMoney=True, fundNotifyAmount="1000", fundMinimumInitialPurchase="500",
        fundSubsequentMinimumPurchase="100", fundBlueSkyStates="CA,NY", fundBlueSkyTerritories="",
        fundDistributionPolicyIndicator="Reinvest", fundAssetType="Equity",
        ineligibilityReasonList=["Region restricted"], eventContract1="event-778",
        eventContractDescription1="Will candidate A win?",
        eventContractDescription2="Settlement by official result", settlementMethod="Cash",
    )
    service = TradingService(Settings(env="test"))

    async def discover(_query):
        return [detail]

    service._client.discover_contracts = discover
    result = await service.discover_contracts(ContractDiscoveryRequest(sec_type="OPT", con_id=778))
    observed = result.results[0]
    assert (observed.event_contract_id, observed.event_contract_description,
            observed.event_contract_description_secondary, observed.settlement_method) == (
        "event-778", "Will candidate A win?", "Settlement by official result", "Cash")
    assert observed.ineligibility_reasons == ["Region restricted"]
    assert (observed.fund_name, observed.fund_family, observed.fund_type) == (
        "Example fund", "Example family", "ETF")
    assert observed.fund_closed is True and observed.fund_closed_for_new_money is True
    assert (observed.min_algo_size, observed.last_price_precision, observed.last_size_precision) == (1.0, 2, 0)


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
        sec_type="FOP", con_id=778, exchange="CME", trading_class="ECES",
    ))
    assert seen[1].secType == "FOP" and seen[1].conId == 778 and seen[1].exchange == "CME"
    assert seen[1].tradingClass == "ECES"
    await client.discover_contracts(ContractDiscoveryRequest(
        sec_type="BAG", exchange="SMART", combo_legs_description="1*101 BUY + 2*102 SELL",
        combo_legs=[
        ContractComboLeg(con_id=101, ratio=1, action="BUY", exchange="SMART"),
        ContractComboLeg(con_id=102, ratio=2, action="SELL", exchange="SMART"),
    ]))
    assert [(leg.conId, leg.ratio, leg.action) for leg in seen[2].comboLegs] == [(101, 1, "BUY"), (102, 2, "SELL")]
    assert seen[2].comboLegsDescrip == "1*101 BUY + 2*102 SELL"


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


def test_news_provider_catalog_can_be_discovered_without_a_symbol():
    query = ContractDiscoveryRequest(sec_type='NEWS', exchange='BRF', limit=10)
    assert query.symbol == '' and query.exchange == 'BRF'
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest(sec_type='NEWS')


async def test_news_provider_catalog_uses_exchange_scoped_contract_details():
    client = IBGatewayClient(Settings(env='test'))
    broker = _connected_client(client)
    requested = []
    async def broker_discovery(contract):
        requested.append(contract)
        return [ContractDetails(contract=contract)]
    broker.reqContractDetailsAsync = broker_discovery
    result = await client.discover_contracts(ContractDiscoveryRequest(sec_type='NEWS', exchange='BRF'))
    assert len(requested) == 1
    assert requested[0].secType == 'NEWS' and requested[0].exchange == 'BRF'
    assert requested[0].symbol == ''
    assert result[0].contract.secType == 'NEWS'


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
    import asyncio
    from app.core.errors import TradingConnectionError
    from ib_async._requests import ReqIdKey

    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    original_details = broker.wrapper.contractDetails
    loop = asyncio.get_running_loop()

    def request(contract):
        pending = broker.wrapper.requests.open(ReqIdKey(88), contract=contract)
        loop.call_soon(broker.wrapper.contractDetails, 88, fields[-1])
        loop.call_soon(broker.wrapper.contractDetailsEnd, 88)
        return pending.future

    broker.reqContractDetailsAsync = request
    with pytest.raises(TradingConnectionError, match="malformed contract-details"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    assert "PRIVATE_MALFORMED" not in caplog.text
    assert broker.wrapper.contractDetails == original_details


async def test_contract_details_callbacks_accept_zero_request_identity():
    import asyncio
    from ib_async._requests import ReqIdKey

    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    loop = asyncio.get_running_loop()

    def request(contract):
        pending = broker.wrapper.requests.open(ReqIdKey(0), contract=contract)
        loop.call_soon(broker.wrapper.contractDetails, 0, ContractDetails(contract=Contract(conId=123)))
        loop.call_soon(broker.wrapper.contractDetailsEnd, 0)
        return pending.future

    broker.reqContractDetailsAsync = request

    results = await client.discover_contracts(ContractDiscoveryRequest(con_id=123))

    assert len(results) == 1
    assert results[0].contract.conId == 123


async def test_contract_details_callback_collection_stops_at_hard_cap():
    import asyncio
    from app.core.errors import TradingValidationError
    from app.services.ib_client import _MAX_CONTRACT_DETAILS_CALLBACKS
    from ib_async._requests import ReqIdKey

    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    loop = asyncio.get_running_loop()
    contract_rows = []

    def request(contract):
        pending = broker.wrapper.requests.open(ReqIdKey(88), contract=contract)
        contract_rows.append(pending)
        for index in range(_MAX_CONTRACT_DETAILS_CALLBACKS + 1):
            loop.call_soon(broker.wrapper.contractDetails, 88, ContractDetails(contract=Contract(conId=index + 1)))
        loop.call_soon(broker.wrapper.contractDetailsEnd, 88)
        return pending.future

    broker.reqContractDetailsAsync = request
    with pytest.raises(TradingValidationError, match="more than 512"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    assert len(contract_rows[0].container) == _MAX_CONTRACT_DETAILS_CALLBACKS


async def test_oversized_contract_details_frame_is_rejected_before_decoder():
    import asyncio
    from app.core.errors import TradingConnectionError
    from ib_async._requests import ReqIdKey

    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_client(client)
    decoder = broker.client.decoder
    original = decoder.processProtoBuf
    loop = asyncio.get_running_loop()

    def request(contract):
        pending = broker.wrapper.requests.open(ReqIdKey(88), contract=contract)
        loop.call_soon(decoder.processProtoBuf, 10, b"x" * 16_385)
        loop.call_soon(broker.wrapper.contractDetailsEnd, 88)
        return pending.future

    broker.reqContractDetailsAsync = request
    with pytest.raises(TradingConnectionError, match="malformed contract-details"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    assert decoder.processProtoBuf == original


async def test_timed_out_contract_details_request_keeps_guard_until_future_drains():
    import asyncio
    from app.core.errors import TradingConnectionError
    from ib_async._requests import ReqIdKey

    settings = Settings(env="test").model_copy(update={"ib_request_timeout_seconds": 0.01})
    client = IBGatewayClient(settings)
    broker = _connected_client(client)
    decoder = broker.client.decoder
    original_process = decoder.processProtoBuf
    futures = []

    def request(contract):
        pending = broker.wrapper.requests.open(ReqIdKey(88), contract=contract)
        futures.append(pending.future)
        return pending.future

    broker.reqContractDetailsAsync = request
    with pytest.raises(TradingConnectionError, match="timed out"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))
    assert client._session_generation in client._contract_details_pending_generations
    assert decoder.processProtoBuf is not original_process
    with pytest.raises(TradingConnectionError, match="still draining"):
        await client.discover_contracts(ContractDiscoveryRequest(con_id=123))

    futures[0].set_result([])
    await asyncio.sleep(0)
    assert decoder.processProtoBuf == original_process
    assert client._session_generation not in client._contract_details_pending_generations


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
