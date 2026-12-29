"""Read-only correlation of broker executions with durable submission evidence."""
import hashlib
import hmac
import json

from app.models.trading import BrokerExecutionObservation


def valid_intent_evidence(intent) -> bool:
    """Verify the persisted request fingerprint and deterministic broker reference."""
    if (intent.operation not in {'order', 'reduce', 'close'}
            or not isinstance(intent.request_id, str) or not intent.request_id.strip()
            or intent.request_id != intent.request_id.strip()
            or not isinstance(intent.request_json, str) or len(intent.request_json) > 65536
            or not isinstance(intent.fingerprint, str) or not isinstance(intent.broker_reference, str)):
        return False
    try:
        request = json.loads(intent.request_json)
        if not isinstance(request, dict) or request.get('client_request_id') != intent.request_id:
            return False
        encoded = json.dumps({'operation': intent.operation, 'request': request},
                             sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        reference = 'ET' + hashlib.sha256(
            ('etrader-v1\0' + intent.operation + '\0' + intent.request_id).encode()).hexdigest()[:24]
        return (hmac.compare_digest(digest, intent.fingerprint)
                and hmac.compare_digest(reference, intent.broker_reference))
    except (ValueError, TypeError, RecursionError, UnicodeError):
        return False



def matches_completed_intent(execution: BrokerExecutionObservation, intent, response) -> bool:
    """Require reference and full broker identity; never infer an order from its ID alone."""
    if (intent.state != 'completed' or not intent.account or intent.account != execution.account
            or not isinstance(intent.broker_reference, str) or not intent.broker_reference
            or execution.order_reference != f'{intent.broker_reference}-0'
            or response.order_type == 'BRACKET'
            or response.client_request_id != intent.request_id
            or response.broker_account != intent.account
            or response.symbol != execution.symbol
            or {'BOT': 'BUY', 'BUY': 'BUY', 'SLD': 'SELL', 'SELL': 'SELL'}.get(execution.side) != response.action):
        return False
    try:
        request = json.loads(intent.request_json)
        if (request.get('symbol') != response.symbol
                or request.get('instrument_type') != response.instrument_type.value
                or (intent.operation == 'order' and (
                    request.get('action') != response.action
                    or request.get('order_type') != response.order_type
                    or request.get('quantity') != response.quantity
                    or request.get('limit_price') != response.limit_price
                    or request.get('stop_price') != response.stop_price
                    or request.get('take_profit_price') != response.take_profit_price
                    or request.get('time_in_force') != response.time_in_force))
                or (intent.operation in {'reduce', 'close'}
                    and request.get('time_in_force') != response.time_in_force)
                or (intent.operation == 'reduce' and request.get('quantity') != response.quantity)):
            return False
    except (ValueError, TypeError, AttributeError, RecursionError):
        return False
    pairs = ((execution.client_id, response.broker_client_id),
             (execution.permanent_id, response.broker_perm_id),
             (execution.contract_id, response.broker_contract_id))
    if any(type(a) is not int or type(b) is not int or a != b for a, b in pairs):
        return False
    if execution.client_id < 0 or execution.permanent_id <= 0 or execution.contract_id <= 0:
        return False
    return (execution.order_id is not None and str(execution.order_id) == response.order_id
            and execution.security_type == 'STK' and str(response.instrument_type.value) == 'stock')


def attributable_requests(executions, intents) -> dict[str, str]:
    """Return verified candidate request IDs for read-only comparison only."""
    from collections import defaultdict
    from pydantic import ValidationError
    from app.models.trading import OrderSubmissionResponse

    by_reference = defaultdict(list)
    for intent in intents:
        if intent.broker_reference:
            # Single-order adapters append the leg index. Other legs require
            # separate durable identities and cannot be attributed here.
            by_reference[f'{intent.broker_reference}-0'].append(intent)
    from decimal import Decimal, InvalidOperation, localcontext

    from collections import Counter

    executions = list(executions)
    execution_ids = Counter(execution.execution_id for execution in executions)
    matches = {}
    quantities = defaultdict(list)
    invalid_requests = set()
    for execution in executions:
        candidates = by_reference.get(execution.order_reference, ())
        if len(candidates) != 1:
            continue
        intent = candidates[0]
        if not valid_intent_evidence(intent):
            continue
        try:
            response = OrderSubmissionResponse.model_validate_json(intent.response_json)
        except (ValidationError, TypeError, ValueError):
            continue
        if (execution_ids[execution.execution_id] != 1
                or not matches_completed_intent(execution, intent, response)):
            invalid_requests.add(intent.request_id)
            continue
        try:
            raw = execution.quantity
            if not isinstance(raw, str) or len(raw) > 64:
                invalid_requests.add(intent.request_id)
                continue
            quantity = Decimal(raw)
            total = Decimal(str(response.quantity))
            if (not quantity.is_finite() or not total.is_finite() or quantity <= 0 or total <= 0
                    or abs(quantity.adjusted()) > 18 or abs(total.adjusted()) > 18
                    or len(quantity.as_tuple().digits) > 32):
                invalid_requests.add(intent.request_id)
                continue
        except (InvalidOperation, ValueError, TypeError):
            invalid_requests.add(intent.request_id)
            continue
        quantities[intent.request_id].append((execution.execution_id, quantity, total))
    # A bounded snapshot can omit fills, so a smaller total proves nothing.
    # An observed excess or inconsistent submitted quantity invalidates every
    # candidate for that request rather than attributing a subset arbitrarily.
    with localcontext() as context:
        context.prec = 100
        for request_id, rows in quantities.items():
            totals = {total for _, _, total in rows}
            if request_id not in invalid_requests and len(totals) == 1 and sum((qty for _, qty, _ in rows), Decimal(0)) <= next(iter(totals)):
                matches.update((execution_id, request_id) for execution_id, _, _ in rows)
    return matches


def count_attributable_executions(executions, intents) -> int:
    return len(attributable_requests(executions, intents))
