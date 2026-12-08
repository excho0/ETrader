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

Add `--all-account-values` to request broader account updates. The result reports bounded counts of callbacks by account scope, model scope, and a small set of currency-related tags. `ready_marker_seen=false` means no readiness marker was observed; it does not mean the account is ready. The probe cancels its subscription and disconnects. It intentionally does not infer that currency coverage is complete, that a value was recently calculated, or that an account is safe to trade. IBKR describes account-update subscriptions and their callbacks in its [API documentation](https://interactivebrokers.github.io/tws-api/account_updates.html).

To exercise the request-isolating observer instead of the raw callback probe, add `--isolated-observer`. It retains duplicate rows internally and rejects mismatched account/model callbacks, reported non-ready status, or changes to the broker session. Its output still contains counts only. A successful result does not remove the cross-currency risk block; callback completion is not evidence that all balances or broker-side valuations are current.
