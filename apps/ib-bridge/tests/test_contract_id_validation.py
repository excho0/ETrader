import pytest
from pydantic import ValidationError

from app.models.trading import (
    CancelPnLSubscriptionRequest, ContractComboLeg,
    ContractDiscoveryRequest, ContractVenueMarketRuleRequest, DeltaNeutralFields,
    GenericContractPnLRequest, GenericContractQuoteRequest, OptionChainRequest,
)


CASES = [
    (ContractComboLeg, 'con_id', {'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'}),
    (DeltaNeutralFields, 'con_id', {'delta': 0.2, 'price': 1}),
    (ContractDiscoveryRequest, 'con_id', {}),
    (ContractVenueMarketRuleRequest, 'con_id', {'exchange': 'SMART'}),
    (GenericContractQuoteRequest, 'con_id', {'exchange': 'SMART'}),
    (OptionChainRequest, 'underlying_con_id', {'underlying_exchange': 'SMART'}),
    (GenericContractPnLRequest, 'con_id', {'exchange': 'SMART'}),
    (CancelPnLSubscriptionRequest, 'con_id', {'account': 'DU123'}),
]


@pytest.mark.parametrize('model,field,base', CASES)
@pytest.mark.parametrize('bad', [True, False, 1.0, '1', -1, 2147483647, 10**100])
def test_contract_identifiers_reject_ambiguous_or_out_of_range_values(model, field, base, bad):
    with pytest.raises(ValidationError):
        model(**(base | {field: bad}))


@pytest.mark.parametrize('model,field,base', CASES)
@pytest.mark.parametrize('valid', [1, 2147483646])
def test_positive_boundary_identifiers_preserved(model, field, base, valid):
    result = model(**(base | {field: valid}))
    assert getattr(result, field) == valid


def test_discovery_zero_is_only_allowed_as_an_implicit_identity_sentinel():
    result = ContractDiscoveryRequest(con_id=0, sec_type='STK', symbol='AAPL')
    assert result.con_id == 0
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest(con_id=0)




@pytest.mark.parametrize('model,field,base', [case for case in CASES if case[0] is not ContractDiscoveryRequest])
def test_zero_is_rejected_for_non_discovery_requests(model, field, base):
    with pytest.raises(ValidationError):
        model(**(base | {field: 0}))
