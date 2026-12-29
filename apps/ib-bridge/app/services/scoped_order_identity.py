"""Validate broker order identities without inferring missing scope."""
from __future__ import annotations


def scoped_order_identity(order_id, account, client, permanent, contract):
    # Reject malformed values instead of normalizing distinct broker identities.
    if (isinstance(order_id, bool) or not isinstance(order_id, (str, int))
            or not str(order_id).isascii() or not str(order_id).isdecimal()
            or not isinstance(account, str) or not account or account != account.strip()
            or type(client) is not int or client < 0
            or type(permanent) is not int or permanent <= 0
            or type(contract) is not int or contract <= 0):
        return None
    return str(order_id), account, client, permanent, contract
