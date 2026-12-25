from app.services.products.capabilities import contract_capabilities


def test_contract_capabilities_are_conservative_and_distinguish_combos():
    response = contract_capabilities()
    items = {item.sec_type: item for item in response.products}
    assert items['STK'].guarded_paper_execution == 'blocked'
    assert items['OPT'].option_greeks == 'conditional'
    assert items['BAG'].explicit_combo_quote == 'conditional'
    assert items['BAG'].generic_quote == items['BAG'].generic_history == 'unsupported'
    assert any('legged price estimate' in note and 'not an IBKR BAG quote' in note
               for note in items['BAG'].notes)
    assert items['CONTFUT'].generic_quote == 'unsupported'
    assert all(item.live_execution == 'blocked' for item in response.products)
    assert all(item.guarded_paper_execution == 'unsupported' for item in response.products if item.sec_type not in {'STK', 'CASH'})
    assert 'entitlements' in response.notice
