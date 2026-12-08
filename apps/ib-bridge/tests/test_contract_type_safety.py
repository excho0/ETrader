from types import SimpleNamespace

import pytest

from app.core.errors import TradingValidationError
from app.core.instrument_types import InstrumentType
from app.services.trading import TradingService


@pytest.mark.parametrize("sec_type", ["OPT", "FUT", "FOP", "BAG", "BOND", "CRYPTO", "", "UNKNOWN"])
def test_unsupported_broker_type_is_never_labeled_as_stock(sec_type):
    with pytest.raises(TradingValidationError, match="Unsupported broker security type"):
        TradingService._instrument_type_from_contract(SimpleNamespace(secType=sec_type))


def test_supported_broker_types_remain_identifiable():
    assert TradingService._instrument_type_from_contract(SimpleNamespace(secType="STK")) == InstrumentType.STOCK
    assert TradingService._instrument_type_from_contract(SimpleNamespace(secType="CASH")) == InstrumentType.FOREX
