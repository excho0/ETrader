from decimal import Decimal

import pytest

from app.services.risk.price_grid import price_on_observed_grid


@pytest.mark.parametrize('price,edge,step,expected', [
    ('1.03', 1, 0.01, True), ('1.035', 1, 0.01, False),
    ('1.05', 1.01, 0.02, True), ('1.04', 1.01, 0.02, False),
    ('-1.03', -1.05, 0.01, True), ('1', 2, 1, None),
    ('1', 0, 0, None), ('1', 0, float('nan'), None), ('NaN', 0, 1, None),
])
def test_observed_price_grid(price, edge, step, expected):
    assert price_on_observed_grid(Decimal(price), edge, step) is expected
