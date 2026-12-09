# Experimental Paper margin preview

This draft adds `POST /api/v1/trading/contracts/paper-margin-preview` and MCP
`trading_paper_margin_preview`, requiring preview scope. It is **disabled by
default** via `ENABLE_PAPER_MARGIN_PREVIEW=false`. Enabling it is a separate,
operator-controlled Paper test after code review; the currently running service
has not been changed. It requires `IB_TARGET_MODE=paper`, `IB_READ_ONLY=true`,
`ALLOW_PAPER_ORDERS=false`, `ALLOW_LIVE_ORDERS=false`, an explicitly configured
`IB_PAPER_ACCOUNT` beginning `DU`, and exactly that
one managed account in the session. Independently set the broker API to
read-only and verify the account in TWS/Gateway.

IBKR implements what-if through its `placeOrder` API with `whatIf=true` rather
than through a separate transport. This implementation creates its own order,
checks that flag immediately before the broker call, sends a limit-order
simulation only, and rejects ambiguous contracts, discovery-only/combination
types, contracts whose broker details do not advertise LMT support, unverified
venues and session/account changes. The security-type list is open-ended: a
new or unlisted type can be previewed only after unique `conId` qualification
and broker confirmation of the requested venue and LMT support. This is an
IBKR what-if estimate, not product-aware exposure/risk modeling, and it does
not implement any executable order adapter. It does not call the ordinary order
submission path. Never reuse this path to submit executable orders. The current
implementation has only mock-based wire tests; it must receive dedicated
operator-supervised Paper broker verification before use. No LIVE preview or
LIVE execution is enabled.

The response is an estimate, not an approval, risk limit, proof of buying power,
account-currency determination, broker entitlement or guarantee of final margin
or commission. Empty fields are unavailable, not zero. Broker warnings are
limited in length and may contain sensitive information. Snapshot values and
positions can change before a real order. Supported product and venue combinations
vary by broker and account; a capability entry denotes an experimental software
path, not an entitlement or production-tested product. Products that are not
orderable or require leg-aware combination handling are rejected before the
what-if request. The 15-second per-client cooldown is not a fleet-wide pacing guarantee. After a timeout or uncertain
broker response, reconnect before retrying.

Reference: https://interactivebrokers.github.io/tws-api/margin.html
