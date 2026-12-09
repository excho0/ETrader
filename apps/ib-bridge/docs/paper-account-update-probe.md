# Paper account-update timestamp probe

This diagnostic observes the IBKR `updateAccountTime` callback and the initial
`accountDownloadEnd` callback on a dedicated API connection. It emits counts,
the timestamp's shape, and the local receipt time. It never prints account
identifiers, balance values, currency codes, positions, or broker error text.

Run it only against a Paper TWS or Gateway after reserving an observer client ID
that is distinct from and unused by every other API connection:

```sh
IB_TARGET_MODE=paper \
IB_READ_ONLY=true \
ALLOW_PAPER_ORDERS=false \
ALLOW_LIVE_ORDERS=false \
ENABLE_PAPER_MARGIN_PREVIEW=false \
IB_ACCOUNT_OBSERVER_CLIENT_ID=12 \
uv run python scripts/paper_account_update_probe.py
```

The primary `IB_CLIENT_ID` and configured `IB_PAPER_ACCOUNT` must also be set.
The configured Paper account must be a `DU...` account. Use an observer ID
confirmed free in TWS/Gateway; a distinct number from the primary ID alone does
not guarantee that another process is not already using it. The script is
read-only, filters configured endpoints to Paper, and unsubscribes and
disconnects when the request completes or fails.

This callback is diagnostic evidence only. Receipt time is local time, and the
broker callback's timestamp shape does not establish independently verified
value freshness or complete account-wide FX valuation. The output therefore
always reports `broker_value_freshness_verified=false`,
`account_completeness_verified=false`, and `authorizes_execution=false`.
Execution remains blocked pending the evidence tracked in #311 and #314.
