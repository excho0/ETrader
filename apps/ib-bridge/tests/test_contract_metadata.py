import pytest
from ib_async import Contract, ContractDetails, DeltaNeutralContract, IB, TagValue
from pydantic import ValidationError

from app.core.config import Settings
from app.models.trading import ContractComboLeg, ContractDiscoveryRequest, DeltaNeutralFields
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def _connected_broker(client):
    broker = IB()
    broker.isConnected = lambda: True
    client._ib = broker
    client._session_generation = 1
    async def connected(): pass
    client.ensure_connected = connected
    return broker


async def test_bond_details_preserve_identifiers_and_mark_defaults_unknown():
    service = TradingService(Settings(env="test"))
    item = ContractDetails(
        contract=Contract(secType="BOND", conId=123, symbol="US0000000001", issuerId="issuer-1"),
        marketName="BOND-MKT", secIdList=[TagValue("ISIN", "US0000000001")],
        cusip="123456789", bondType="CORP", maturity="20300101", coupon=0,
        callable=False, putable=True, convertible=False, priceMagnifier=100,
        suggestedSizeIncrement=1000, underSymbol="XYZ", underSecType="STK",
        realExpirationDate="20300101", lastTradeTime="160000", evRule="rate", evMultiplier=2,
    )
    async def discover(query): return [item]
    service._client.discover_contracts = discover
    result = (await service.discover_contracts(ContractDiscoveryRequest(con_id=123))).results[0]
    assert result.issuer_id == "issuer-1" and result.market_name == "BOND-MKT"
    assert result.security_identifiers[0].type == "ISIN" and result.security_identifiers[0].value == "US0000000001"
    assert result.bond.cusip == "123456789" and result.bond.maturity == "20300101"
    assert result.bond.coupon is None and result.bond.callable_reported is None
    assert result.bond.putable_reported is True and result.bond.convertible_reported is None
    assert result.price_magnifier == 100 and result.suggested_size_increment == 1000
    assert result.underlying_symbol == "XYZ" and result.real_expiration_date == "20300101"
    assert result.economic_value_rule == "rate" and result.economic_value_multiplier == 2


async def test_discovery_response_preserves_include_expired_contract_identity():
    service = TradingService(Settings(env="test"))
    item = ContractDetails(contract=Contract(secType="FUT", conId=123, symbol="ES",
                                             includeExpired=True))
    async def discover(query): return [item]
    service._client.discover_contracts = discover

    result = (await service.discover_contracts(ContractDiscoveryRequest(
        con_id=123, sec_type="FUT", symbol="ES", include_expired=True))).results[0]

    assert result.include_expired is True


async def test_delta_neutral_and_contract_identity_are_forwarded_to_broker():
    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_broker(client)
    seen = []
    async def details(contract):
        seen.append(contract)
        return []
    broker.reqContractDetailsAsync = details
    await client.discover_contracts(ContractDiscoveryRequest(
        sec_type="BAG", exchange="SMART", description="spread", issuer_id="issuer-x",
        combo_legs=[ContractComboLeg(con_id=123, ratio=1, action="BUY", exchange="SMART")],
        delta_neutral=DeltaNeutralFields(con_id=456, delta=-0.5, price=100)))
    contract = seen[0]
    assert contract.description == "spread" and contract.issuerId == "issuer-x"
    assert (contract.deltaNeutralContract.conId, contract.deltaNeutralContract.delta,
            contract.deltaNeutralContract.price) == (456, -0.5, 100)


async def test_incomplete_metadata_is_not_presented_as_verified():
    service = TradingService(Settings(env="test"))
    item = ContractDetails(contract=Contract(secType="BAG", conId=123,
        deltaNeutralContract=DeltaNeutralContract(conId=0, delta=float("nan"), price=0)),
        secIdList=[TagValue("", "missing-type")], priceMagnifier=2147483647, suggestedSizeIncrement=-1)
    async def discover(query): return [item]
    service._client.discover_contracts = discover
    result = (await service.discover_contracts(ContractDiscoveryRequest(con_id=123))).results[0]
    assert result.delta_neutral is None and result.security_identifiers == []
    assert result.price_magnifier is None and result.suggested_size_increment is None
    assert len(result.metadata_warnings) == 2


@pytest.mark.parametrize("kwargs", [dict(sec_id_type="ISIN"), dict(sec_id="US0000000001"),
    dict(sec_type="STK", symbol="AAPL", delta_neutral=DeltaNeutralFields(con_id=1, delta=0, price=1))])
def test_incomplete_identifiers_and_noncombo_delta_are_rejected(kwargs):
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest(**kwargs)


@pytest.mark.parametrize(("venues", "rules", "expected", "warn"), [
    ("SMART,NYSE,ARCA", "26,27,28", [("SMART", 26), ("NYSE", 27), ("ARCA", 28)], False),
    ("SMART,NYSE", "26,", [("SMART", 26), ("NYSE", None)], True),
    ("SMART,NYSE", "26", [], True),
    ("SMART,smart", "26,27", [], True),
    ("SMART,,NYSE", "26,27,28", [], True),
    ("SMART", "2147483647", [("SMART", None)], True),
    ("", "", [], True),
])
async def test_exchange_rules_preserve_broker_alignment(venues, rules, expected, warn):
    service = TradingService(Settings(env="test"))
    async def discover(query):
        return [ContractDetails(contract=Contract(conId=123, secType="STK"),
                                validExchanges=venues, marketRuleIds=rules)]
    service._client.discover_contracts = discover
    result = (await service.discover_contracts(ContractDiscoveryRequest(con_id=123))).results[0]
    assert [(v.exchange, v.market_rule_id) for v in result.venue_market_rules] == expected
    assert bool(result.venue_rule_warning) is warn


async def test_signed_futures_discovery_fields_are_forwarded_without_enabling_execution():
    client = IBGatewayClient(Settings(env='test'))
    broker = _connected_broker(client)
    seen = []
    async def details(contract):
        seen.append(contract)
        return []
    broker.reqContractDetailsAsync = details
    await client.discover_contracts(ContractDiscoveryRequest(sec_type='FOP', symbol='CL', expiry='202701', strike=-5))
    await client.discover_contracts(ContractDiscoveryRequest(sec_type='BAG', exchange='SMART',
        combo_legs=[ContractComboLeg(con_id=123, ratio=1, action='BUY', exchange='SMART')],
        delta_neutral=DeltaNeutralFields(con_id=456, delta=-0.5, price=-10)))
    assert seen[0].strike == -5 and seen[1].deltaNeutralContract.price == -10


async def test_event_alias_sends_canonical_type_and_filters_non_event_results():
    client = IBGatewayClient(Settings(env="test"))
    broker = _connected_broker(client)
    seen = []

    async def details(contract):
        seen.append(contract)
        return [
            ContractDetails(contract=Contract(secType="FOP", conId=1, exchange="CME",
                                              symbol="ES", tradingClass="ECES")),
            ContractDetails(contract=Contract(secType="FOP", conId=2, exchange="CME",
                                              symbol="ES", tradingClass="ES")),
        ]

    broker.reqContractDetailsAsync = details
    result = await client.discover_contracts(ContractDiscoveryRequest(
        sec_type="EVENT", exchange="CME", symbol="ES", trading_class="ECES"))

    assert seen[0].secType == "FOP"
    assert [item.contract.conId for item in result] == [1]


@pytest.mark.parametrize('number', [float('nan'), float('inf'), float('-inf')])
def test_signed_discovery_still_rejects_nonfinite_values(number):
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest(con_id=1, strike=number)
    with pytest.raises(ValidationError):
        DeltaNeutralFields(con_id=1, delta=0, price=number)
