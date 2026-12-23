# Broker execution observations

`GET /api/v1/trading/orders/executions/broker-snapshot` and the MCP tool
`trading_broker_execution_snapshot` request executions for one verified managed
account. They require read access. The response preserves each execution ID,
including corrections, signed prices, option strike/right, any observed combination legs,
contract metadata and a pending price revision flag where the broker protocol supports it; older protocols return null
rather than treating the library default as broker evidence. Prices and quantities are returned as
strings; no currency conversion, multiplier valuation or daily total is implied.

IBKR's response depends on the active account, permissions, API connection and
TWS/Gateway execution-history configuration. The observer explicitly requests
executions from the preceding seven days using a UTC time filter. TWS must be
configured to show the desired period in its Trade Log; Gateway may return only
current-day executions. This bounded request still does not make the endpoint a
complete ledger. Rows are limited to 2,000.
The response includes `requested_since` to expose the exact UTC lower bound;
it remains `history_complete=false` regardless of whether the result is empty or
untruncated.
When `truncated` is true, `observed_count` is a lower bound and
`observed_count_is_lower_bound` is true. An empty result does
not prove there were no executions. Even an untruncated result is marked
`history_complete=false` and `authorizes_trading=false`.

The query uses a request-specific broker error ID, verifies that the session and
managed-account list remain stable, and imposes a per-client cooldown. This is
not a fleet-wide IBKR pacing guarantee. Set `IB_EXECUTION_OBSERVER_CLIENT_ID` to
a positive ID reserved exclusively for isolated account and execution observers
and distinct from `IB_CLIENT_ID`; otherwise the endpoint is unavailable. The
short-lived connection targets the same broker endpoint and is closed on completion,
failure or cancellation. It does not modify the main connection's fill cache,
submit orders or resolve unsettled intents. Visibility may differ by client ID;
configure and verify permissions before relying on observations. The 65,540-byte
input limit can reject large batches of otherwise valid broker messages, and
does not prevent allocation of a received transport chunk before the check.

The previous shared-connection request and automatic startup synchronization
could add historical fills to that cache. Startup no longer requests execution
history, and isolated snapshots do not populate the cache. Recent executions,
order status, execution-quality and unresolved-submission views still use the
primary session cache and can show fewer observations; an empty cache is not
proof that an order was never placed or that no fills occurred. The unresolved
journal remains blocked until an independently verified recovery procedure.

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
