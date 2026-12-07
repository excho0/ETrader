from app.services.products.capabilities import contract_capabilities


def test_capabilities_never_advertise_unsupported_execution():
    result = contract_capabilities()
    products = {item.sec_type: item for item in result.products}
    assert {"STK", "CASH", "OPT", "FUT", "FOP", "CONTFUT", "BAG", "BOND", "CRYPTO", "EVENT"} <= products.keys()
    assert products["STK"].guarded_execution == "conditional"
    assert products["OPT"].guarded_execution == "unsupported"
    assert products["BAG"].generic_quote == "unsupported"
    assert products["BAG"].generic_history == "unsupported"
    assert products["CONTFUT"].generic_history == "conditional"
    assert "not that IBKR" in result.notice
