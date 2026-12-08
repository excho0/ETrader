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
