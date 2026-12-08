# Paper FX quote observation

The Paper probe requests one explicitly directed currency pair from IBKR and reports only whether a non-authorizing two-sided observation was obtained. It does not display the selected account, prices, or the conversion estimate. It cannot establish account-wide cash coverage, freshness of account valuations, executable prices, or readiness for LIVE trading. Cross-currency execution remains blocked.

Configure the Paper gateway or TWS host and port for a disposable read-only session. Set `IB_TARGET_MODE=paper`, `IB_READ_ONLY=true`, `ALLOW_PAPER_ORDERS=false`, `ALLOW_LIVE_ORDERS=false`, and `ENABLE_PAPER_MARGIN_PREVIEW=false`; set `IB_CLIENT_ID` to a unique positive ID that no other connection uses. If `IB_PAPER_ACCOUNT` is configured, the sole visible Paper account must match it. Do not share account IDs or credentials in logs or issue reports.

From `apps/ib-bridge`, with dependencies installed:

```sh
uv run --locked python -m scripts.paper_fx_quote_probe --from-currency EUR --to-currency USD
```

For an explicit inverse contract, add `--inverse`. An unavailable result has several possible causes, including contract qualification, market-data entitlements, session changes, broker errors, missing live sides, or timeout; it does not identify which cause occurred. No automatic inverse or delayed-data fallback is used. A successful observation does not authorize a trade. See #344 for the remaining integration and broker verification work and #311 for account-wide FX balance coverage.
