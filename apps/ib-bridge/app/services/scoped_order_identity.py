"""Validate broker order identities without inferring missing scope."""
from __future__ import annotations


def missing_identity_fields(order_id, account, client, permanent, contract):
    """Return field names only, without exposing broker identifiers."""
    invalid = []
    if (isinstance(order_id, bool) or not isinstance(order_id, (str, int))
            or not str(order_id).isascii() or not str(order_id).isdecimal()):
        invalid.append("order_id")
    if not isinstance(account, str) or not account or account != account.strip():
        invalid.append("account")
    if type(client) is not int or client < 0:
        invalid.append("client")
    if type(permanent) is not int or permanent <= 0:
        invalid.append("permanent")
    if type(contract) is not int or contract <= 0:
        invalid.append("contract")
    return invalid


def scoped_order_identity(order_id, account, client, permanent, contract):
    if missing_identity_fields(order_id, account, client, permanent, contract):
        return None
    return str(order_id), account, client, permanent, contract
