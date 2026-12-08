"""Bind product qualification to one connected broker session."""

from app.core.errors import TradingConnectionError


def capture_qualification_session(client):
    broker, generation = client.ib, client._session_generation
    if (type(generation) is not int or generation <= 0 or not client.is_connected()
            or client.ib is not broker or client._session_generation != generation):
        raise TradingConnectionError('A connected broker session is required for qualification')
    return broker, generation


def require_qualification_session(client, broker, generation):
    if client.ib is not broker or client._session_generation != generation or not client.is_connected():
        raise TradingConnectionError('Broker session changed during contract qualification') from None


def require_qualified_identity(qualified, *, security_type, symbol, currency):
    """Reject ambiguous or inconsistent broker results before risk or market-data use."""
    from app.core.errors import TradingValidationError

    if not isinstance(qualified, (list, tuple)) or len(qualified) != 1 or qualified[0] is None:
        raise TradingValidationError('Broker qualification returned an ambiguous contract')
    contract = qualified[0]
    con_id = getattr(contract, 'conId', None)
    actual_symbol = getattr(contract, 'symbol', None)
    actual_currency = getattr(contract, 'currency', None)
    if (type(con_id) is not int or not 0 < con_id < 2147483647
            or getattr(contract, 'secType', None) != security_type
            or not isinstance(actual_symbol, str) or actual_symbol.strip().upper() != symbol.strip().upper()
            or not isinstance(actual_currency, str) or actual_currency.strip().upper() != currency.strip().upper()):
        raise TradingValidationError('Broker qualification returned an inconsistent contract identity')
    return contract
