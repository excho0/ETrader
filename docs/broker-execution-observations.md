# Broker execution observations

`GET /api/v1/trading/orders/executions/broker-snapshot` and the MCP tool
`trading_broker_execution_snapshot` request executions for one verified managed
account. They require read access. The response preserves each execution ID,
including corrections, signed prices, option strike/right, any observed combination legs,
contract metadata and a pending price revision flag where the broker protocol supports it; older protocols return null
rather than treating the library default as broker evidence. Prices and quantities are returned as
strings; no currency conversion, multiplier valuation or daily total is implied.

IBKR's response depends on the active account, permissions, API connection and
TWS/Gateway execution-history configuration. The broker documents a default
midnight boundary and different historical availability between TWS and Gateway;
it does not make this endpoint a complete ledger. Rows are limited to 2,000,
with the original count and an explicit truncation flag. An empty result does
not prove there were no executions. Even an untruncated result is marked
`history_complete=false` and `authorizes_trading=false`.

The query uses a request-specific broker error ID, verifies that the session and
managed-account list remain stable, and imposes a per-client cooldown. This is
not a fleet-wide IBKR pacing guarantee. IBKR provides no cancellation for the
execution request; after timeout, cancellation or a broker error, the client
blocks another execution snapshot until reconnect. The request can update the
underlying library's in-memory fill cache; it does not submit orders or resolve
unsettled intents.

Broker API reference: https://interactivebrokers.github.io/tws-api/executions_commissions.html
Daily exposure accounting and safe broker reconciliation remain open in #8.

Execution callbacks do not guarantee complete contract definitions. An absent or
empty combination-leg list does not establish that a combination has no legs;
when legs are present, at most 16 are returned with the observed count and a
truncation flag. Strike is omitted for unset sentinels and default-zero
non-option contracts. This metadata is not order or risk validation.

The snapshot's `broker_mode` reports the selected connection mode; it is not an
independent verification that the broker account is Paper or LIVE. Internal
ledger intake rejects snapshots with an unknown mode or a mode different from
the ledger's persisted identity. An operator must still verify the broker account.
