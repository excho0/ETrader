"""Read-only inventory of legacy fill claims. No broker or ledger mutation."""
import hashlib
import json
from collections import Counter

from app.models.trading import LegacyFillAuditResponse, LegacyMissingAuditResponse


def audit_legacy_fills(rows, *, truncated: bool) -> LegacyFillAuditResponse:
    counts = Counter()
    filled = missing = invalid = inspected = 0
    for row in rows:
        inspected += 1
        filled += row.latest_status == "Filled"
        try:
            payload = json.loads(row.payload_json)
            if not isinstance(payload, dict):
                raise ValueError
            permanent = payload.get("perm_id")
            if not isinstance(permanent, str) or not permanent.isascii() or not permanent.isdecimal() or int(permanent) <= 0:
                missing += 1
            # Include the local order ID to avoid conflating unrelated rows.
            canonical = json.dumps([row.order_id, payload], sort_keys=True, separators=(",", ":"), allow_nan=False)
            counts[hashlib.sha256(canonical.encode()).digest()] += 1
        except (ValueError, TypeError, RecursionError):
            invalid += 1
    return LegacyFillAuditResponse(inspected_count=inspected, filled_claim_count=filled,
        missing_permanent_id_count=missing, invalid_payload_count=invalid,
        repeated_payload_count=sum(count - 1 for count in counts.values()), truncated=truncated)


def audit_legacy_missing(rows, *, truncated: bool) -> LegacyMissingAuditResponse:
    inspected = statuses = events = filled = missing_identity = invalid = 0
    for row in rows:
        inspected += 1
        statuses += row.latest_status == "BrokerMissing"
        events += row.source_event_type == "broker_reconcile_missing"
        filled += row.latest_status == "Filled"
        try:
            if not isinstance(row.payload_json, str) or len(row.payload_json) > 65536:
                raise ValueError
            payload = json.loads(row.payload_json)
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, TypeError, AttributeError, RecursionError):
            invalid += 1
            continue
        account = payload.get("broker_account")
        client = payload.get("broker_client_id")
        permanent = payload.get("broker_perm_id")
        contract = payload.get("broker_contract_id")
        if (not isinstance(account, str) or not account.strip() or account != account.strip()
                or type(client) is not int or client < 0
                or type(permanent) is not int or permanent <= 0
                or type(contract) is not int or contract <= 0):
            missing_identity += 1
    return LegacyMissingAuditResponse(inspected_count=inspected, missing_status_count=statuses,
        missing_event_count=events, filled_claim_count=filled, truncated=truncated,
        missing_scoped_identity_count=missing_identity, invalid_payload_count=invalid)
