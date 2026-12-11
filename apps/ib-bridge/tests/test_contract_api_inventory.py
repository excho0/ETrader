"""Review guards for the ib_async contract surface used by discovery."""

from ib_async import ComboLeg, Contract, ContractDetails, DeltaNeutralContract

from app.models.trading import (
    BondContractDetails,
    ContractComboLeg,
    ContractDiscoveryRequest,
    DeltaNeutralFields,
    DiscoveredContract,
)


CONTRACT_FIELD_ALIASES = {
    "secType": "sec_type",
    "conId": "con_id",
    "symbol": "symbol",
    "lastTradeDateOrContractMonth": "expiry",
    "lastTradeDate": "last_trade_date",
    "strike": "strike",
    "right": "right",
    "multiplier": "multiplier",
    "exchange": "exchange",
    "primaryExchange": "primary_exchange",
    "currency": "currency",
    "localSymbol": "local_symbol",
    "tradingClass": "trading_class",
    "includeExpired": "include_expired",
    "secIdType": "sec_id_type",
    "secId": "sec_id",
    "description": "description",
    "issuerId": "issuer_id",
    "comboLegsDescrip": "combo_legs_description",
    "comboLegs": "combo_legs",
    "deltaNeutralContract": "delta_neutral",
}

COMBO_LEG_FIELD_ALIASES = {
    "conId": "con_id",
    "ratio": "ratio",
    "action": "action",
    "exchange": "exchange",
    "openClose": "open_close",
    "shortSaleSlot": "short_sale_slot",
    "designatedLocation": "designated_location",
    "exemptCode": "exempt_code",
}

DELTA_NEUTRAL_FIELD_ALIASES = {"conId": "con_id", "delta": "delta", "price": "price"}

CONTRACT_DETAILS_FIELD_ALIASES = {
    "marketName": "market_name",
    "minTick": "min_tick",
    "orderTypes": "order_types",
    "validExchanges": "valid_exchanges",
    "priceMagnifier": "price_magnifier",
    "underConId": "underlying_con_id",
    "longName": "long_name",
    "contractMonth": "contract_month",
    "industry": "industry",
    "category": "category",
    "subcategory": "subcategory",
    "timeZoneId": "time_zone",
    "tradingHours": "trading_hours",
    "liquidHours": "liquid_hours",
    "evRule": "economic_value_rule",
    "evMultiplier": "economic_value_multiplier",
    "aggGroup": "agg_group",
    "underSymbol": "underlying_symbol",
    "underSecType": "underlying_sec_type",
    "marketRuleIds": "market_rule_ids",
    "realExpirationDate": "real_expiration_date",
    "lastTradeTime": "last_trade_time",
    "stockType": "stock_type",
    "minSize": "min_size",
    "sizeIncrement": "size_increment",
    "suggestedSizeIncrement": "suggested_size_increment",
    "minAlgoSize": "min_algo_size",
    "lastPricePrecision": "last_price_precision",
    "lastSizePrecision": "last_size_precision",
    "fundName": "fund_name",
    "fundFamily": "fund_family",
    "fundType": "fund_type",
    "fundFrontLoad": "fund_front_load",
    "fundBackLoad": "fund_back_load",
    "fundBackLoadTimeInterval": "fund_back_load_time_interval",
    "fundManagementFee": "fund_management_fee",
    "fundClosed": "fund_closed",
    "fundClosedForNewInvestors": "fund_closed_for_new_investors",
    "fundClosedForNewMoney": "fund_closed_for_new_money",
    "fundNotifyAmount": "fund_notify_amount",
    "fundMinimumInitialPurchase": "fund_minimum_initial_purchase",
    "fundSubsequentMinimumPurchase": "fund_subsequent_minimum_purchase",
    "fundBlueSkyStates": "fund_blue_sky_states",
    "fundBlueSkyTerritories": "fund_blue_sky_territories",
    "fundDistributionPolicyIndicator": "fund_distribution_policy_indicator",
    "fundAssetType": "fund_asset_type",
    "ineligibilityReasonList": "ineligibility_reasons",
    "eventContract1": "event_contract_id",
    "eventContractDescription1": "event_contract_description",
    "eventContractDescription2": "event_contract_description_secondary",
    "settlementMethod": "settlement_method",
}

SECURITY_IDENTIFIER_FIELDS = {"secIdList"}
BOND_DETAIL_FIELD_ALIASES = {
    "cusip": "cusip",
    "ratings": "ratings",
    "descAppend": "description_appendix",
    "bondType": "bond_type",
    "couponType": "coupon_type",
    "coupon": "coupon",
    "maturity": "maturity",
    "issueDate": "issue_date",
    "callable": "callable_reported",
    "putable": "putable_reported",
    "convertible": "convertible_reported",
    "nextOptionDate": "next_option_date",
    "nextOptionType": "next_option_type",
    "nextOptionPartial": "next_option_partial_reported",
    "notes": "notes",
}


def _field_names(model):
    return set(model.model_fields)


def test_contract_and_nested_identity_models_cover_ib_async_contract_types():
    assert set(Contract.__dataclass_fields__) == set(CONTRACT_FIELD_ALIASES)
    assert set(CONTRACT_FIELD_ALIASES.values()) <= _field_names(ContractDiscoveryRequest)
    assert set(CONTRACT_FIELD_ALIASES) - {"includeExpired"} == set(
        CONTRACT_RESPONSE_FIELD_ALIASES := {
            name: alias for name, alias in CONTRACT_FIELD_ALIASES.items() if name != "includeExpired"
        }
    )
    assert set(CONTRACT_RESPONSE_FIELD_ALIASES.values()) <= _field_names(DiscoveredContract)

    assert set(ComboLeg.__dataclass_fields__) == set(COMBO_LEG_FIELD_ALIASES)
    assert set(COMBO_LEG_FIELD_ALIASES.values()) == _field_names(ContractComboLeg)
    assert set(DeltaNeutralContract.__dataclass_fields__) == set(DELTA_NEUTRAL_FIELD_ALIASES)
    assert set(DELTA_NEUTRAL_FIELD_ALIASES.values()) == _field_names(DeltaNeutralFields)


def test_contract_details_inventory_is_fully_classified_for_discovery():
    classified = (
        set(CONTRACT_DETAILS_FIELD_ALIASES)
        | SECURITY_IDENTIFIER_FIELDS
        | set(BOND_DETAIL_FIELD_ALIASES)
        | {"contract"}
    )
    assert set(ContractDetails.__dataclass_fields__) == classified
    assert set(CONTRACT_DETAILS_FIELD_ALIASES.values()) <= _field_names(DiscoveredContract)
    assert "security_identifiers" in _field_names(DiscoveredContract)
    assert set(BOND_DETAIL_FIELD_ALIASES.values()) <= _field_names(BondContractDetails)
    assert "bond" in _field_names(DiscoveredContract)
