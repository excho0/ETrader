from types import SimpleNamespace

import pytest

from app.models.trading import BrokerExecutionObservation, OrderSubmissionResponse
from app.services.risk.fill_attribution import matches_completed_intent


def evidence():
    execution = BrokerExecutionObservation(execution_id='e1', account='DU1', client_id=2,
        order_id=10, permanent_id=20, contract_id=30, order_reference='ETabc-0', security_type='STK',
        symbol='ABC', local_symbol='ABC', trading_class='', contract_exchange='SMART',
        execution_exchange='NYSE', expiry='', currency='USD', multiplier='', side='BOT',
        quantity='1', price='10')
    import json
    intent = SimpleNamespace(state='completed', account='DU1', broker_reference='ETabc', request_id='r1',
        operation='order', request_json=json.dumps({'symbol': 'ABC', 'instrument_type': 'stock',
                                                    'action': 'BUY', 'order_type': 'LMT', 'quantity': 1, 'time_in_force': 'DAY'}))
    response = OrderSubmissionResponse(order_id='10', status='Submitted', symbol='ABC', action='BUY',
        quantity=1, order_type='LMT', time_in_force='DAY', client_request_id='r1',
        broker_account='DU1', broker_client_id=2, broker_perm_id=20, broker_contract_id=30)
    return execution, intent, response


def test_full_identity_matches_without_claiming_execution_authority():
    assert matches_completed_intent(*evidence())


@pytest.mark.parametrize('reference', ['ETabc', 'ETabc-1', 'ETabc-00', 'ETabc-0-extra'])
def test_only_the_exact_single_order_leg_reference_matches(reference):
    execution, intent, response = evidence()
    assert not matches_completed_intent(execution.model_copy(update={'order_reference': reference}), intent, response)


def test_bracket_cannot_be_attributed_as_a_single_order():
    execution, intent, response = evidence()
    assert not matches_completed_intent(execution, intent, response.model_copy(update={'order_type': 'BRACKET'}))


@pytest.mark.parametrize('change', [
    {'account': 'DU2'}, {'client_id': 3}, {'permanent_id': None}, {'contract_id': 31},
    {'order_id': 11}, {'order_reference': None}, {'security_type': 'BAG'}, {'side': 'SLD'}, {'symbol': 'XYZ'},
])
def test_incomplete_or_conflicting_execution_is_not_attributed(change):
    execution, intent, response = evidence()
    assert not matches_completed_intent(execution.model_copy(update=change), intent, response)


def test_pending_intent_is_not_acknowledgement():
    execution, intent, response = evidence()
    intent.state = 'pending'
    assert not matches_completed_intent(execution, intent, response)


def test_count_rejects_duplicate_reference_and_invalid_response():
    from app.services.risk.fill_attribution import count_attributable_executions

    execution, intent, response = evidence()
    import hashlib
    import json
    request = {'client_request_id': 'r1', 'symbol': 'ABC', 'instrument_type': 'stock',
               'action': 'BUY', 'order_type': 'LMT', 'quantity': 1, 'time_in_force': 'DAY'}
    encoded = json.dumps({'operation': 'order', 'request': request}, sort_keys=True, separators=(',', ':')).encode()
    reference = 'ET' + hashlib.sha256(b'etrader-v1\x00order\x00r1').hexdigest()[:24]
    intent.operation = 'order'
    intent.request_json = json.dumps(request)
    intent.fingerprint = hashlib.sha256(encoded).hexdigest()
    intent.broker_reference = reference
    execution = execution.model_copy(update={'order_reference': reference + '-0'})
    intent.response_json = response.model_dump_json()
    assert count_attributable_executions([execution], [intent]) == 1
    assert count_attributable_executions([execution], [intent, intent]) == 0
    intent.response_json = 'invalid'
    assert count_attributable_executions([execution], [intent]) == 0


def test_durable_request_fingerprint_and_reference_are_verified():
    import hashlib
    import json

    from app.services.risk.fill_attribution import valid_intent_evidence

    request = {'client_request_id': 'r1', 'symbol': 'ABC', 'instrument_type': 'stock',
               'action': 'BUY', 'order_type': 'LMT', 'quantity': 1, 'time_in_force': 'DAY'}
    encoded = json.dumps({'operation': 'order', 'request': request}, sort_keys=True, separators=(',', ':')).encode()
    reference = 'ET' + hashlib.sha256(b'etrader-v1\x00order\x00r1').hexdigest()[:24]
    intent = SimpleNamespace(operation='order', request_id='r1', request_json=json.dumps(request),
                             fingerprint=hashlib.sha256(encoded).hexdigest(), broker_reference=reference)
    assert valid_intent_evidence(intent)
    intent.request_json = json.dumps({**request, 'symbol': 'XYZ'})
    assert not valid_intent_evidence(intent)
    intent.request_json = json.dumps(request)
    intent.broker_reference = 'ETwrong'
    assert not valid_intent_evidence(intent)

def test_response_must_match_persisted_order_terms():
    import json

    execution, intent, response = evidence()
    intent.operation = 'order'
    intent.request_json = json.dumps({'symbol': 'ABC', 'instrument_type': 'stock', 'action': 'BUY',
                                      'order_type': 'LMT', 'quantity': 1, 'time_in_force': 'DAY'})
    assert matches_completed_intent(execution, intent, response)
    assert not matches_completed_intent(execution, intent, response.model_copy(update={'quantity': 2}))


@pytest.mark.parametrize('change', [{'limit_price': 11}, {'stop_price': 9},
                                     {'take_profit_price': 12}, {'time_in_force': 'GTC'}])
def test_conflicting_persisted_order_terms_are_rejected(change):
    execution, intent, response = evidence()
    assert not matches_completed_intent(execution, intent, response.model_copy(update=change))


def test_cumulative_fill_quantity_cannot_exceed_submitted_quantity():
    import hashlib
    import json

    from app.services.risk.fill_attribution import attributable_requests

    execution, intent, response = evidence()
    request = json.loads(intent.request_json)
    request['quantity'] = 3
    request['client_request_id'] = 'r1'
    request['time_in_force'] = 'DAY'
    response = response.model_copy(update={'quantity': 3})
    encoded = json.dumps({'operation': 'order', 'request': request}, sort_keys=True, separators=(',', ':')).encode()
    reference = 'ET' + hashlib.sha256(b'etrader-v1\x00order\x00r1').hexdigest()[:24]
    intent.request_json = json.dumps(request)
    intent.fingerprint = hashlib.sha256(encoded).hexdigest()
    intent.broker_reference = reference
    intent.response_json = response.model_dump_json()
    first = execution.model_copy(update={'order_reference': reference + '-0', 'quantity': '2'})
    second = first.model_copy(update={'execution_id': 'e2', 'quantity': '1'})
    assert attributable_requests([first, second], [intent]) == {'e1': 'r1', 'e2': 'r1'}
    assert attributable_requests([first, second.model_copy(update={'quantity': '2'})], [intent]) == {}
    assert attributable_requests([first.model_copy(update={'quantity': 'NaN'})], [intent]) == {}
    assert attributable_requests([first, second.model_copy(update={'quantity': 'NaN'})], [intent]) == {}


def test_conflicting_identity_or_duplicate_execution_invalidates_whole_request():
    import hashlib
    import json

    from app.services.risk.fill_attribution import attributable_requests

    execution, intent, response = evidence()
    request = json.loads(intent.request_json)
    request['client_request_id'] = 'r1'
    encoded = json.dumps({'operation': 'order', 'request': request}, sort_keys=True, separators=(',', ':')).encode()
    reference = 'ET' + hashlib.sha256(chr(0).join(('etrader-v1', 'order', 'r1')).encode()).hexdigest()[:24]
    intent.request_json = json.dumps(request)
    intent.fingerprint = hashlib.sha256(encoded).hexdigest()
    intent.broker_reference = reference
    intent.response_json = response.model_dump_json()
    first = execution.model_copy(update={'order_reference': reference + '-0'})
    conflicting = first.model_copy(update={'execution_id': 'e2', 'contract_id': 31})
    assert attributable_requests([first, conflicting], [intent]) == {}
    assert attributable_requests([first, first], [intent]) == {}


@pytest.mark.parametrize('quantity', [' 1', '1 ', '1_0', '+1', '1e999999', 'NaN', 'Infinity', '0'])
def test_attribution_uses_same_quantity_validation_as_ledger(quantity):
    import hashlib
    import json
    from app.services.risk.fill_attribution import attributable_requests

    execution, intent, response = evidence()
    request = json.loads(intent.request_json)
    request['client_request_id'] = 'r1'
    encoded = json.dumps({'operation': 'order', 'request': request}, sort_keys=True, separators=(',', ':')).encode()
    reference = 'ET' + hashlib.sha256(chr(0).join(('etrader-v1', 'order', 'r1')).encode()).hexdigest()[:24]
    intent.request_json = json.dumps(request)
    intent.fingerprint = hashlib.sha256(encoded).hexdigest()
    intent.broker_reference = reference
    intent.response_json = response.model_dump_json()
    execution = execution.model_copy(update={'order_reference': reference + '-0'})
    assert attributable_requests([execution], [intent]) == {'e1': 'r1'}
    assert attributable_requests([execution.model_copy(update={'quantity': quantity})], [intent]) == {}
