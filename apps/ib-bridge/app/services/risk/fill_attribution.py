"""Read-only correlation of broker executions with durable submission evidence."""
from app.models.trading import BrokerExecutionObservation


def matches_completed_intent(execution: BrokerExecutionObservation, intent, response) -> bool:
    """Require reference and full broker identity; never infer an order from its ID alone."""
    if (intent.state != 'completed' or not intent.account or intent.account != execution.account
            or not isinstance(intent.broker_reference, str) or not intent.broker_reference
            or execution.order_reference != intent.broker_reference
            or response.client_request_id != intent.request_id
            or response.broker_account != intent.account
            or response.symbol != execution.symbol
            or {'BOT': 'BUY', 'BUY': 'BUY', 'SLD': 'SELL', 'SELL': 'SELL'}.get(execution.side) != response.action):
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


def count_attributable_executions(executions, intents) -> int:
    """Count unique candidate matches for diagnostics only. No ledger writes."""
    from collections import defaultdict
    from pydantic import ValidationError
    from app.models.trading import OrderSubmissionResponse

    by_reference = defaultdict(list)
    for intent in intents:
        if intent.broker_reference:
            by_reference[intent.broker_reference].append(intent)
    count = 0
    for execution in executions:
        candidates = by_reference.get(execution.order_reference, ())
        if len(candidates) != 1:
            continue
        intent = candidates[0]
        try:
            response = OrderSubmissionResponse.model_validate_json(intent.response_json)
        except (ValidationError, TypeError, ValueError):
            continue
        count += matches_completed_intent(execution, intent, response)
    return count
