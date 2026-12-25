import ast
import inspect
import textwrap

from ib_async import Contract

from app.services.products.capabilities import contract_capabilities


def test_capability_inventory_covers_every_pinned_ib_async_contract_factory_type():
    tree = ast.parse(textwrap.dedent(inspect.getsource(Contract.create)))
    factory_maps = [
        node.func.value for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'get' and isinstance(node.func.value, ast.Dict)
    ]
    assert len(factory_maps) == 1, 'ib_async Contract.create mapping changed; review contract coverage'
    factory_types = {
        key.value for key in factory_maps[0].keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value
    }

    capabilities = contract_capabilities()
    capability_types = {product.sec_type for product in capabilities.products}
    assert factory_types == capability_types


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
