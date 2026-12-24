# Paper FX quote observation

The Paper probe requests one explicitly directed currency pair from IBKR and reports only whether a non-authorizing two-sided observation was obtained. It does not display the selected account, prices, or the conversion estimate. It cannot establish account-wide cash coverage, freshness of account valuations, executable prices, or readiness for LIVE trading. Cross-currency execution remains blocked.

Configure the Paper gateway or TWS host and port for a disposable read-only session. Set `IB_TARGET_MODE=paper`, `IB_READ_ONLY=true`, `ALLOW_PAPER_ORDERS=false`, `ALLOW_LIVE_ORDERS=false`, and `ENABLE_PAPER_MARGIN_PREVIEW=false`; set `IB_CLIENT_ID` to a unique positive ID that no other connection uses. If `IB_PAPER_ACCOUNT` is configured, the sole visible Paper account must match it. Do not share account IDs or credentials in logs or issue reports.

From `apps/ib-bridge`, with dependencies installed:

```sh
uv run --locked python -m scripts.paper_fx_quote_probe --from-currency EUR --to-currency USD
```

For an explicit inverse contract, add `--inverse`. An unavailable result has several possible causes, including contract qualification, market-data entitlements, session changes, broker errors, missing live sides, or timeout; it does not identify which cause occurred. No automatic inverse or delayed-data fallback is used. A successful observation does not authorize a trade. See #344 for the remaining integration and broker verification work and #311 for account-wide FX balance coverage.

## Account-scoped currency metadata

To inspect request-scoped account-update callbacks without printing account IDs, currencies, or balances, use another disposable Paper client ID and the same read-only configuration:

```sh
uv run --locked python -m scripts.paper_account_multi_probe
```

Add `--all-account-values` to request broader account updates. The result reports bounded counts of callbacks by account scope, model scope, and a small set of currency-related tags. For `reqAccountUpdatesMulti`, `end_marker_seen` records receipt of the request-correlated `accountUpdateMultiEnd` callback; IBKR documents this as the point when all updates for that request have been transmitted. `account_ready_key_seen` only records whether an `accountReady` key appeared in the callback stream; IBKR documents that key for the separate `reqAccountUpdates` path, so its absence here is not a missing completion signal. The probe cancels its subscription and disconnects. An end marker describes completion of this response only; it does not establish currency coverage, fresh valuation, or trading readiness. IBKR describes account-update subscriptions and their callbacks in its [API documentation](https://interactivebrokers.github.io/tws-api/account_updates.html).

To exercise the request-isolating observer instead of the raw callback probe, add `--isolated-observer`. It retains duplicate rows internally and rejects mismatched account/model callbacks, reported non-ready status, or changes to the broker session. Its output still contains counts only. A successful result reports `end_marker_seen=true` because the observer waits for the correlated end callback; `coverage_verified` and `value_freshness_verified` remain false. This request-level completion does not remove the cross-currency risk block or establish that all balances and broker-side valuations are current.

## Compare the two account-update modes

With the same disposable read-only configuration and an unused client ID, compare the ledger-only and full account-update requests in one Paper session:

```sh
uv run --locked python -m scripts.paper_account_multi_probe --compare-modes
```

The output reports only counts of matching, different, missing, or ambiguous same-tag and same-currency records for `CashBalance`, `TotalCashBalance`, and `ExchangeRate`, including their exact `$LEDGER-`-prefixed variants when returned. It never prints the account, currencies, values, or request identity. Exact decimal comparison does not merge duplicate records; a duplicate is ambiguous even when its values match. Plain and `$LEDGER-`-prefixed keys remain distinct and are never conflated. `CashBalance` and `TotalCashBalance` are compared only with the same exact tag in the other request, never with each other.

IBKR's 2026 API settings can prepend `$LEDGER-` to per-currency account-value keys so they can be distinguished from same-named account-level keys. The observer preserves that prefix as part of key identity; it does not infer currency coverage or account ownership from the prefix. See the [IBKR 2026 TWS API release notes](https://www.ibkrguides.com/releasenotes/prod-2026.htm).

The requests are sequential observations from the same broker, not independent sources or an atomic snapshot. Matches do not verify complete currency coverage, broker-value freshness, account readiness, or trading safety. Differences can also reflect an update between requests. The comparison never authorizes execution; cross-currency risk remains blocked pending #311 and #344.

## Compare selected account with aggregate ledger

The following diagnostic compares same-tag and same-currency values from a selected Paper account update and a separate `$LEDGER:ALL` summary request in one disposable read-only Paper session:

```sh
uv run --locked python -m scripts.paper_aggregate_fx_comparison
```

The selected-account observation uses the isolated `reqAccountUpdates` path and its `accountDownloadEnd` marker; the aggregate observation uses `reqAccountSummary('$LEDGER:ALL')` and `accountSummaryEnd`. The earlier `reqAccountUpdatesMulti` path did not return callbacks in the current Paper session, so this diagnostic uses the account-scoped observer that does return callbacks. The output includes only row counts, same-tag/currency comparison counts, and local time separation. It never prints amounts, currencies or account IDs. The aggregate rows are **not attributed** to the selected account: IBKR documents `$LEDGER:ALL` as aggregate account/currency data. A match does not prove ownership, independent corroboration, complete coverage, fresh broker values, account readiness, or safe execution. Requests are sequential and may differ because of updates between them. The result is not connected to the order risk gate.
