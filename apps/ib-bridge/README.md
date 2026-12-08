# IB Bridge

Python 3.11.5 or newer is required. Existing Python 3.11.0–3.11.4
installations must be upgraded before installing this version.

CI audits the locked production Python dependencies with `pip-audit` on its
Linux/Python 3.12 runner. The check uses an external advisory service and fails
if the service is unavailable or reports a vulnerability. It does not cover
other platforms, the base operating system, unknown vulnerabilities, or
whether a reported advisory is exploitable in this application.

The dependency constraints intentionally retain ib_async 2.x and MCP 1.x.
ib_async 3.x changes broker data types and requires TWS/IB Gateway 10.51 or
later; do not upgrade major versions without the migration and paper-broker
verification tracked in issue #208. The current lock update is tracked in #204.

Async-safe IB bridge and MCP layer for ETrader.

This service sits between AI agents and Interactive Brokers API backends. It is responsible for:

- connection lifecycle management
- account and position reads
- market data requests
- guarded order placement
- MCP tool exposure for agent runtimes
- versioned HTTP API boundaries
- being the single authoritative IB API client session for normal trading operations

## Run the HTTP API

```sh
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8040
```

The merged app serves:
- REST under `http://localhost:8040/api/v1`
- MCP over HTTP under `http://localhost:8040/mcp/`

## MCP access

```sh
curl -i http://localhost:8040/mcp/
```

Use the mounted MCP endpoint from the same app process. Do not run ad hoc external IB API scripts as part of normal operation. REST and MCP are intended to share one app-owned broker session.

## MCP Execution Pattern

Agents should prefer a mandate-first execution flow when they expect more than one related order to require approval.

Recommended flow:

1. Read account, exposure, and market state.
2. Run preview and guardrail tools for the intended trade shape.
3. If approval is required, create a reusable approval mandate that is scoped tightly enough for the intended batch or short execution window.
4. Approve that mandate once.
5. Continue using the normal submit tools. Matching orders will consume the approved mandate automatically until it expires or runs out of uses.

Relevant MCP tools:

- `trading_execution_guardrails`
- `trading_trade_candidate_evaluation`
- `trading_create_approval_mandate`
- `trading_get_approval_mandate`
- `trading_approve_mandate`
- `trading_reject_mandate`
- `trading_revoke_mandate`
- `trading_submit_order`
- `trading_submit_open_position`
- `trading_submit_reduce_position`

Mandates should stay narrow:

- short expiry
- explicit `target_mode`
- explicit `symbols`
- explicit `actions`
- bounded `max_order_notional`
- bounded `max_uses`

For one-off trades, create a one-use mandate with a short expiry instead of using a separate approval model.

## Environment

Typical local settings:

```sh
IB_TARGET_MODE=paper
IB_PREFERRED_MODE=paper
IB_GATEWAY_HOST=127.0.0.1
IB_GATEWAY_PAPER_PORT=4002
IB_GATEWAY_LIVE_PORT=4001
# For MCP-only Docker usage against a host workstation, use docker.host.internal.
# When the bridge talks to a compose-managed TWS container instead, compose can
# override these with the container-local hostname and forwarded internal ports.
IB_TWS_HOST=docker.host.internal
IB_TWS_PAPER_PORT=7497
IB_TWS_LIVE_PORT=7496
IB_CLIENT_ID=11
IB_READ_ONLY=true
ALLOW_PAPER_ORDERS=false
ALLOW_LIVE_ORDERS=false
ENV=dev
AUTH_ENABLED=true
AUTH_AGENT_TOKEN=change-me-agent-token
AUTH_EXECUTE_TOKEN=change-me-execute-token
MCP_HTTP_HOST=0.0.0.0
MCP_HTTP_PORT=8040
MCP_HTTP_ISSUER_URL=http://localhost:8040
MCP_HTTP_RESOURCE_SERVER_URL=http://localhost:8040
```

## Execution safety

New Paper and LIVE orders, including reductions and OCA exits, are blocked until
independent verification of broker account-value freshness and account-wide FX
exposure is implemented and reviewed. LIVE also remains blocked until cumulative
daily exposure is enforced; the current gross-position estimate is not a daily
limit, and `ALLOW_LIVE_ORDERS=true` cannot override this gate. LIVE order
replacement remains blocked until modification risk checks are implemented.
Where the existing configuration permits retries, recorded idempotent responses
remain available. Cancellation remains available; use the broker interface for
position management while new submissions are blocked.

This repository change does not update a running deployment. Check the deployed
version and settings before relying on any of these safeguards.

Historical bars with missing, nonfinite or inconsistent OHLC values are rejected
instead of filling missing prices with zero. Level maps now expose explicitly
named range and previous-bar fields. Legacy current-price, session, prior-day,
rolling-day and VWAP fields remain `null` because session coverage is not
established. A range volume-weighted bar average is available only for trade
bars with usable broker averages and volume; it is not a verified session VWAP.

## Authentication

Before a production rollout, inspect the running Docker settings without printing
tokens or account data:

```sh
uv run python scripts/deployment_preflight.py --bridge etrader-ib-bridge --broker etrader-ib-tws
```

Use the gateway container name if applicable. An external broker cannot be
inspected by this command and must be verified separately. Missing explicit
security settings are reported as blockers, because image defaults can differ.
This conservative check requires explicit `IB_READ_ONLY=true` and
`ALLOW_PAPER_ORDERS=false`; enabling Paper submissions or omitting either setting
is a blocker. `IB_READ_ONLY` is a bridge setting, not verification that TWS or
Gateway enforces read-only access for this or other clients. Verify the broker
setting separately. This check is for a read-only migration, not order authorization.
Security-relevant environment names must appear once, in canonical uppercase:
case variants or duplicate entries are blocked because application settings are
case-insensitive and could resolve to a different value. Malformed environment
records are also blocked without reporting their contents.
The command exits 1 for blockers and 2 if Docker inspection fails. A clean report
does not establish firewall coverage, credential strength, broker account mode,
order safety, or readiness for live trading. This command does not change settings.

The service uses a simplified scoped token model:

- `AUTH_AGENT_TOKEN`
  grants read, diagnostics, and preview capabilities
- `AUTH_EXECUTE_TOKEN`
  grants everything above plus order execution

This avoids managing a separate token per scope while still keeping execution isolated from normal agent access.

Approval tools do not bypass execute-scope protection. Creating or reading a mandate can be preview-scoped, but approving, rejecting, revoking, or submitting still requires execute authority.

## API Shape

HTTP routes are versioned under `/api/v1`.

`POST /api/v1/trading/contracts/discover` and MCP `trading_discover_contracts`
send an identifying contract description to IBKR's contract-details API. They
return broker identifiers and product metadata, including derivative expiry,
strike, multiplier, trading hours and combo legs when provided by IBKR. Use
specific identifiers to avoid large ambiguous searches. Results depend on the
broker, account and entitlements; truncation limits the response, not the amount
of data requested from IBKR. IOPT requests require a contract ID or local symbol
to avoid large broker responses. Requests use a finite timeout, and results from
a changed broker session are rejected. Discovery is read-only and does **not** indicate
that a contract is supported by ETrader's quote, history, risk or execution
paths. Generic read-only quote and history coverage varies by product, venue and
entitlement; execution remains separately restricted. The broker's shared combo
contract ID is not a unique identity for a combination.
Additional broker-supplied fields include security identifiers, underlying and
expiration metadata, price magnifiers, optional delta-neutral components and
bond details. Bond flags with the library's default false and a zero coupon are
reported unknown because absence cannot be distinguished from an actual value.
IBKR may omit fields or require entitlements; discovery does not validate order
eligibility, pricing, contract risk or execution. See the [IBKR contract details
reference](https://interactivebrokers.github.io/tws-api/classIBApi_1_1ContractDetails.html).

`GET /api/v1/trading/pnl/subscriptions` lists this connection’s local P&L subscriptions. `POST /api/v1/trading/pnl/subscriptions/cancel` and MCP `trading_cancel_pnl_subscription` request release of an exact account/model/contract subscription with preview scope. Broker-side acknowledgement is not established; this does not cancel orders. New P&L observations have a configurable local subscription ceiling (`PNL_MAX_ACTIVE_SUBSCRIPTIONS`, default 50).

Pending-order risk estimates use only type-appropriate limit and stop fields for LMT, STP, and STP LMT orders. Unsupported or incomplete orders and unmodeled positions block dependent risk checks; other-currency orders remain unvalued without independently verified conversion. Estimates are indicative, not bounds on execution price or proof of complete order visibility.

Symbol exposure observations require one stable managed account and match a qualified contract ID. Orders with unknown account or contract identity and invalid quantities are rejected; offsetting visible orders remain visible. Multiple nonzero position rows with the same contract ID in that account are rejected as ambiguous rather than summed. Local caches may omit external orders and do not establish complete or current exposure.

The stock and FX qualification paths require one broker result with a valid
contract ID and matching product type, symbol and currency. Comparison ignores
case and surrounding whitespace, but does not infer symbol aliases; a broker
canonicalization that changes the symbol is rejected and must be reviewed.
This is stricter than accepting the first result, and may require clients to
provide the broker's canonical symbol. Qualification does not authorize orders.

Account and symbol P&L tools wait for a new callback from a validated managed account. They return unavailable values on timeout, close temporary subscriptions they created, and report local receipt time rather than asserting broker-data freshness. Existing subscriptions are not canceled.

`POST /api/v1/trading/contracts/pnl` and MCP `trading_contract_pnl` observe a new position P&L callback for a uniquely resolved, non-combination contract and managed account. A temporary subscription is closed after the observation; existing subscriptions are left intact. If no callback arrives, values remain unavailable. Receipt time is local and does not establish broker-value freshness or P&L currency.

`POST /api/v1/trading/contracts/stock-symbol-search` and MCP `trading_search_stock_symbols` search broker symbol/name matches with per-connection pacing. The application returns at most the requested limit and the broker may include non-stock types; results are candidates, not a complete catalogue or trading approval. Timed-out pending requests are tracked until their late response or reconnect; request IDs remain reserved for the client lifetime, including across reconnects. Pending and total IDs are bounded; create a new client when the lifetime limit is reached or the broker object is replaced.

`GET /api/v1/trading/contracts/capabilities` and MCP `trading_contract_capabilities` describe software paths in this build. Conditional paths do not prove broker support, permissions, complete data, or execution readiness. The running deployment may differ from this build.

`GET /api/v1/trading/contracts/open-orders` and MCP `trading_generic_open_orders` expose account-scoped open orders visible to the current broker session, retaining product identity and combo legs. Other sessions may have additional orders; missing order-account identity is rejected. This is a read-only observation, not proof of complete reconciliation.

`GET /api/v1/trading/contracts/portfolio` and MCP `trading_generic_portfolio`
preserve broker security types, contract IDs, derivative fields and combination
legs for an account-scoped cached portfolio observation. An explicit account is
required when multiple accounts are visible. Cache completeness and freshness
are unverified, so reconciliation is always reported incomplete. The legacy
positions endpoint rejects unsupported security types instead of treating them
as stocks; use the generic view for inspection. This is not product-specific
risk or execution support.

`GET /api/v1/trading/account/risk/portfolio` matches broker portfolio values
by account, contract, type, currency and quantity, and converts stock market
values to the account base currency using reported exchange rates. Missing or
ambiguous inputs suppress aggregate totals. Boolean quantities or valuations,
invalid contract IDs, duplicate identity rows, and a zero reported stock value
for a nonzero position are not treated as established stock exposure.
`valuation_complete` means only
that these cached rows were arithmetically matched: `broker_snapshot_verified`
remains false, and freshness and account-wide FX coverage are not established.
For derivatives and FX positions, broker market values may be shown but gross
exposure is not established; their presence makes aggregate valuation
incomplete. Do not use these observations to authorize trades.

`GET /api/v1/trading/contracts/market-depth-venues` and MCP `trading_market_depth_venues` expose a bounded, read-only broker venue catalogue. The limit applies after the broker response; it does not establish market-data entitlements, order-book completeness, contract execution support, or trading permission. A timed-out or cancelled request requires reconnect before retry.

`POST /api/v1/trading/contracts/quote` and MCP `trading_generic_contract_quote`
request a read-only quote for a uniquely resolved contract ID and exchange,
with delayed-data fallback and optional broker option Greeks. BAG and continuous
futures are excluded from this ID-only route because their identity or data
semantics require separate handling. Nonpositive bid, ask and last prices
require positive size; a prior close can make the response available. Quotes
may be delayed, stale or unavailable and never establish execution permission
or product-specific risk support. Market-data entitlements still apply.

`POST /api/v1/trading/contracts/combo-quote` and MCP
`trading_combo_contract_quote` request read-only combination quotes from an
explicit ordered set of 2–8 legs. Supply the broker contract ID, action, ratio
and exchange for each leg. A combination ID alone is not sufficient. A quoted
bid or ask is reported only with a positive size; a close or last trade alone
does not end the wait for a sized side. Quotes may be delayed or unavailable
and do not establish freshness, trading permission or product-specific risk.

`POST /api/v1/trading/contracts/history` and MCP `trading_generic_contract_history`
request historical bars for one uniquely resolved broker contract. Combination
contracts require separate handling; continuous futures require an explicit
`CONTFUT` type. Returned data mode is unknown and the bar limit truncates the
broker response after receipt. Response order, freshness, entitlements and
execution permission are not established.

Examples:

- `GET /api/v1/`
- `GET /api/v1/health`
- `GET /api/v1/health/details` (diagnostics scope)
- `GET /api/v1/trading/account`
- `GET /api/v1/trading/orders/open`
- `POST /api/v1/trading/orders/submit`
- `POST /api/v1/trading/orders/close-position`
- `POST /api/v1/trading/orders/approval-mandate`
- `POST /api/v1/trading/orders/approval-mandate/{mandate_id}/approve`

The MCP smoke script is strictly read-only. Set `AUTH_AGENT_TOKEN` and an
independently confirmed `IB_PAPER_ACCOUNT`, then run `python scripts/mcp_smoke.py`
against a loopback MCP URL. It rejects unauthenticated access and mismatched
Paper identity, uses an allowlist of read tools and prints counts only. It never
submits, cancels, replaces or flattens orders. `--no-execution` is retained as a
no-op for compatibility; there is no execution mode. Passing does not establish
broker reconciliation or LIVE readiness.

The unauthenticated health endpoint returns only status and connection state and
does not initiate a broker connection. Detailed account IDs, broker endpoint,
client ID and policy diagnostics moved to the authenticated details endpoint;
clients consuming those fields from `/health` must migrate. If authentication
is deliberately disabled, the details endpoint is also unauthenticated, so do
not expose that configuration outside a trusted isolated environment.

## Single-Client Model

The trading app should own the broker session.

- One shared IB client session is used by both REST and MCP.
- Order placement, status, cancellation, and exit management should go through the app. Order replacement is blocked until broker acknowledgement and risk checks are verified.
- Separate external IB clients are acceptable only for manual debugging, not for normal automation.

This keeps order visibility, approvals, audit logging, and lifecycle management consistent.

`GET /api/v1/trading/contracts/market-rules/{id}` and MCP `trading_market_rule`
return broker price-increment bands as read-only observations. Rules can change;
results may be cached for the current session. An attempted rule cannot be
requested again by the same client after a failure or reconnect because the
broker callback identifies only the rule, not a request; create a new client.
These observations do not validate or authorize an order.

`POST /api/v1/trading/contracts/market-rules/resolve` and MCP
`trading_contract_venue_market_rule` resolve an exact contract ID and explicit
venue to the broker's corresponding rule. A reference price can select a band;
it does not validate a price or authorize an order. Broker mappings may be
missing, stale or ambiguous and shared combination IDs are excluded.

`POST /api/v1/trading/contracts/option-chains` and MCP
`trading_discover_option_chains` return read-only chain parameters for one
identified underlying. Expirations and strikes are sets, not proof that every
combination exists or is tradable. Local limits do not cap upstream broker data;
large or malformed observations fail closed. Request IDs are retained for the
client lifetime to discard late callbacks; after the bounded request count a
new client is required. No observation authorizes an order.

Account-summary and account-multi observations retain their owned request IDs
for the client lifetime to discard late callbacks, including across reconnects.
A reused ID or lifetime limit requires a new client. Local receipt time does not
prove account-data freshness or completeness and never authorizes an order.

Configured bridge log handlers suppress routine IB account/portfolio payloads
and redact sensitive broker, database, transport, trading, audit and framework
warning/error details; numeric IB error codes are retained when recognizable. Access
logs omit paths and client addresses. This applies only to bridge-managed log
handlers; it does not sanitize historical logs or application databases, or
cover separately configured third-party handlers and other containers. Restrict
access and define retention separately before production rollout.

The [experimental daily exposure ledger](docs/daily-exposure-ledger.md) is an
internal, unreconciled storage prototype; it is not connected to order
submission and cannot authorize trades. LIVE execution remains blocked even
when `ALLOW_LIVE_ORDERS=true` is configured.

`POST /api/v1/trading/contracts/combo-history` and MCP
`trading_combo_contract_history` request broker-derived history for explicit,
ordered combination legs. Results depend on contract qualification, venue,
entitlements and broker retention; data mode is unknown, and response limits do
not cap the upstream broker response. This is not combination execution support
or order approval.

Contract IDs supplied in JSON requests must be integer numbers from 1 through
2147483646. Boolean, fractional and string values are rejected rather than
coerced. Contract discovery also accepts `0` as an unset sentinel when a
separate explicit identity is provided. This is a compatibility change for
clients that previously supplied numeric strings or booleans.
