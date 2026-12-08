# IB Bridge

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
IB_PAPER_ACCOUNT=your-paper-account-id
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

## Live Safety

Configured trade, position, gross exposure and approval-notional limits are in
the verified account's base currency. Guardrail responses retain the original
instrument-currency estimates and also show converted base-currency estimates and
the exchange rate used. Missing account identity or FX blocks comparison rather
than treating an unconverted number as safe. Existing approval mandates that lack
an account and base-currency scope cannot be used and must be recreated.

Paper order creation and replacement require an explicit `IB_PAPER_ACCOUNT` that
matches the sole managed account in the connected paper-target session. The
bridge captures that session before order risk evaluation or OCA position checks,
binds each order to that account, and rejects a changed session before submission.
This checks configured target and session identity; a port alone does not prove
the account is simulated, so verify the account in IBKR too. This does not make
distributed risk decisions atomic or make partial multi-leg submissions recoverable.
For paper submissions the resolved contract ID must agree across the position,
conflict, available quote and final order qualification. Reductions also recheck
the position direction and remaining quantity before submission.

Within one bridge process, creation, replacement, reduction and position-close
requests serialize their checks and submission. This lock does not cover other
processes, broker UI or other clients, and it does not prove that broker state is
fresh or that an interrupted submission was not accepted. Use one bridge worker;
do not treat the lock as a substitute for durable reservations and reconciliation.

All order submissions, close/reduce operations, OCA exits and replacements require
a unique caller-provided `client_request_id`. Persist and reuse the same ID with
the exact same request when retrying. Before a broker side effect the bridge stores
a durable intent; an interrupted or otherwise unresolved attempt blocks subsequent
order submissions, including requests with different IDs. Check the broker's own
orders and executions before recovery. A stored response is only the last response
observed by the bridge, not proof that the broker ultimately accepted or filled an
order. Automatic reconciliation and clearing of unresolved intents are not yet
implemented; keep LIVE disabled and do not delete the database to bypass a block.
New order legs receive a derived broker `orderRef`, and diagnostic tools can look
for matching account-scoped orders and fills cached by the current session. The
reference and account are stored with the intent; older intents without an account
need manual verification. A missing cached match does not prove non-submission.
Replacements keep their original order reference and are not matched by this tool.
These observations cannot clear an intent or establish broker-history completeness.
Pass `refresh=true` to request all visible open orders, completed orders and
account-filtered executions from IBKR instead of using cached session records.
Each source reports whether a response was received, timed out, failed or was not
attempted. A response can still be incomplete: execution history is limited by the
broker session and trade-log settings. A timeout or interruption disables further
refresh requests on that connection to avoid confusing late singleton responses;
reconnect before retrying. Cached inspection remains available. See
[IBKR execution-history documentation](https://interactivebrokers.github.io/tws-api/executions_commissions.html).

Live order creation is blocked by default even if the bridge is connected to a live broker session.
Live order submission through the ordinary guardrail path is additionally blocked until
the system can measure and verify cumulative daily exposure. Live order replacement is
also blocked until it has equivalent risk checks. A gross-position snapshot is not a
daily exposure counter. Treat this as a production blocker, not a configurable limit.

To permit new live orders, all of the following should be true:

- `IB_TARGET_MODE=live` or the bridge actually resolves to `connected_mode=live`
- `IB_READ_ONLY=false`
- `ALLOW_LIVE_ORDERS=true`
- the execute token is used
- approval and preview flows pass
- approval mandates, if used, are scoped narrowly and reviewed before approval

Operational rule:

- Do not rely on the bridge for emergency live position management: live order creation and
  replacement remain blocked while their risk controls are incomplete. Use the broker's
  own interface to manage live positions and verify the resulting state there.
- Do not enable `ALLOW_LIVE_ORDERS` until the production blockers are resolved and verified,
  including broker-backed paper tests and the live runbook review.

Account and instrument P&L observations require a fresh callback from the
selected managed broker account. If no callback arrives before the configured
market-data timeout, values including position are `null`. `observed_at` is
the local callback receipt time, not a broker timestamp or a guarantee that the
data remains current. Requests open or reuse broker P&L subscriptions.
For other broker position types, `trading_contract_pnl` and
`POST /api/v1/trading/contracts/pnl` accept a contract ID, exchange and optional
managed account/model. Combination and continuous-future IDs are excluded;
missing callbacks return null values, not zero. Value and P&L currency are not
independently established, and this observation is not derivative risk or
execution support.
The connection is limited to `PNL_MAX_ACTIVE_SUBSCRIPTIONS` (default 50).
Use `trading_pnl_subscriptions` or `GET /api/v1/trading/pnl/subscriptions` to
inspect local subscriptions, and `trading_cancel_pnl_subscription` or
`POST /api/v1/trading/pnl/subscriptions/cancel` with account, model code and
optional contract ID to release one. Cancellation requests do not cancel orders
and do not prove broker acknowledgement. Other clients and connections are not
covered by this local limit.

Account and portfolio risk observations reject a changed broker session or
managed-account list during collection. They do not select an account from a
partial summary when multiple accounts are managed. Account position and order
counts are account-scoped and become `null` when identity is unavailable. These
checks do not prove that cached broker collections form a complete snapshot.
Session generation and connectivity are checked again after managed-account
lookups, including if a reconnect returns the same account names.
Account-summary, position and open-order caches are tied to the active broker
connection generation; a disconnect or reconnect invalidates the observation.
Quote and market-snapshot caches also require an active unchanged connection,
including when serving a cache hit; this does not guarantee quote freshness or
broker entitlements.

Fixed-cash sizing is an offline calculation in the quote currency. Percentage
sizing requires one managed account and a stable session and converts from its
base currency. The response identifies its budget currency and whether the
quantity is shares or forex base units. It uses the supplied price and position;
it does not approve an order or validate broker lot sizes, fees or fill prices.

Generic contract quotes include bid, ask and last sizes when supplied. Zero or
negative bid, ask and last prices are returned only with a positive matching
size, which helps distinguish valid signed prices from IB's missing-data
sentinels. A close of zero or -1 remains ambiguous and is returned as `null`.
These are observations, not execution or risk approval.
Contract discovery, symbol search, generic and combo quotes and history, option
chains, market rules and what-if margin preview require one unchanged broker
connection during each observation. What-if also requires an unchanged managed
account list. This does not establish complete data or execution permission.

Historical bars with missing, nonfinite or inconsistent OHLC values are rejected
instead of filling missing prices with zero. Level maps now expose explicitly
named range and previous-bar fields. Legacy current-price, session, prior-day,
rolling-day and VWAP fields remain `null` because session coverage is not
established. A range volume-weighted bar average is available only for trade
bars with usable broker averages and volume; it is not a verified session VWAP.
Historical caches are scoped to the broker connection generation. Composite
requests fail if the connection changes between frames, and their outer
deadlines account for the number of broker requests and live/delayed fallback.

## Authentication

Before a production rollout, inspect the running Docker settings without printing
tokens or account data:

```sh
uv run python scripts/deployment_preflight.py --bridge etrader-ib-bridge --broker etrader-ib-tws
```

Use the gateway container name if applicable. An external broker cannot be
inspected by this command and must be verified separately. Missing explicit
security settings are reported as blockers, because image defaults can differ.
The command exits 1 for blockers and 2 if Docker inspection fails. A clean report
does not establish firewall coverage, credential strength, broker account mode,
order safety, or readiness for live trading. This command does not change settings.

The configured bridge log handlers suppress routine broker payloads, redact
broker and trading diagnostics, and omit access-log URLs and client addresses.
Known numeric IBKR error codes remain visible when available. This limits detail
in logs and does not sanitize other containers, third-party handlers or historical
log files. The separate audit database can contain sensitive trading details and
must have its own access and retention controls.

The service uses a simplified scoped token model:

- `AUTH_AGENT_TOKEN`
  grants read, diagnostics, and preview capabilities
- `AUTH_EXECUTE_TOKEN`
  grants everything above plus order execution

This avoids managing a separate token per scope while still keeping execution isolated from normal agent access.

`MCP_STDIO_AUTH_BYPASS` is a development-only opt-in for the stdio entrypoint;
it does not authorize HTTP requests. Production rejects all MCP authentication
bypasses. Unauthenticated stdio access can call execution-scoped tools and must
only be enabled for a trusted local process.

Approval tools do not bypass execute-scope protection. Creating or reading a mandate can be preview-scoped, but approving, rejecting, revoking, or submitting still requires execute authority.

## API Shape

HTTP routes are versioned under `/api/v1`.

`POST /api/v1/trading/contracts/discover` and MCP `trading_discover_contracts`
send an identifying contract description to IBKR's contract-details API. They
return broker identifiers and product metadata, including derivative expiry,
strike, multiplier, trading hours and combo legs when provided by IBKR. Use
specific identifiers to avoid large ambiguous searches. Results depend on the
broker, account and entitlements; truncation limits the response, not the amount
of data requested from IBKR. Discovery is read-only and does **not** indicate
that a contract is supported by ETrader's quote, history, risk or execution
paths. Those paths currently support stocks and forex only. In particular, the
broker's shared combo contract ID is not a unique identity for a combination.
Additional broker-supplied fields include security identifiers, underlying and
expiration metadata, price magnifiers, optional delta-neutral components and
bond details. Bond flags with the library's default false and a zero coupon are
reported unknown because absence cannot be distinguished from an actual value.
IBKR may omit fields or require entitlements; discovery does not validate order
eligibility, pricing, contract risk or execution. See the [IBKR contract details
reference](https://interactivebrokers.github.io/tws-api/classIBApi_1_1ContractDetails.html).
`POST /api/v1/trading/contracts/quote` and MCP `trading_generic_contract_quote`
request a read-only quote by uniquely resolved contract ID and exchange, with a
delayed-data fallback. Combo and continuous-future IDs are excluded from this
generic path. Quote availability and freshness depend on IBKR permissions and
reported data mode; a quote does not imply risk or order-execution support.
Option model, bid, ask and last Greeks are returned separately when IBKR has
already supplied them; they may be absent even when a price is available.
`POST /api/v1/trading/contracts/option-chains` and MCP
`trading_discover_option_chains` return IBKR option-chain parameters for a
qualified underlying. A reported strike and expiry do not guarantee that their
combination exists; qualify the individual option before using it. Response
limits do not limit the upstream broker response.
`POST /api/v1/trading/contracts/history` and MCP
`trading_generic_contract_history` request historical bars for one uniquely
resolved contract, including an explicitly identified continuous future.
Combination history is not implemented in this path. Response limits retain
the latest bars and do not limit the upstream broker response. The source does
not currently report historical data mode, so it is labeled `unknown`.
`GET /api/v1/trading/contracts/portfolio` and MCP
`trading_generic_portfolio` preserve the broker security type and derivative
identity for cached portfolio items. They compare the cache with the positions
snapshot and flag missing or ambiguous identities. Matching caches cannot prove
complete broker reconciliation, so `reconciliation_complete` remains false; this
is also not a guarantee of price freshness. When several managed accounts are available, an explicit account
is required. Product support for execution remains separate.
`GET /api/v1/trading/contracts/open-orders` and MCP
`trading_generic_open_orders` expose orders visible to the bridge session with
native contract type, derivative identity, legs and filled/remaining quantity.
The broker may have orders outside this session's visibility. Account-less
orders in a multi-account session are rejected as ambiguous. In a single-account
session, an account-less order is included with a null account and a warning;
the selected response account does not establish ownership of that order.
Order guardrails block new orders when any observed nonzero position has an
unmodeled security type or multiplier, including derivatives; broker gross
position value alone is not treated as a verified product exposure model.
`GET /api/v1/trading/contracts/capabilities` and MCP
`trading_contract_capabilities` describe the implemented software paths and
known limitations by IBKR security type. Conditional capability does not assert
broker entitlement, market-data availability or permission to submit orders.
`GET /api/v1/trading/contracts/market-depth-venues` and MCP
`trading_market_depth_venues` list the broker's depth venue catalogue. This is
not a depth subscription or proof of entitlement, contract coverage, complete
books or execution support. IBKR's response has no request ID; after a timeout
or cancellation the bridge requires a reconnect before retrying this request.
`GET /api/v1/trading/contracts/market-rules/{id}` and MCP
`trading_market_rule` retrieve price-band increments for a broker market-rule
ID. Contract discovery provides `venue_market_rules`, preserving IBKR's
exchange-to-rule ordering. Missing IDs are null; ambiguous lists produce no
mapping and a warning. Missing rules are unavailable and do not validate an
order. IBKR notes that forex increments can depend on TWS configuration and
some minimum lot sizes are not available through the API.

`POST /api/v1/trading/contracts/margin-preview` and MCP
`trading_broker_margin_preview` request an IBKR what-if estimate for a limit
order on a uniquely identified single contract and explicitly selected managed
account. Signed and zero limit prices can be requested only when the broker
resolves the security type to `FUT`; acceptance remains subject to IBKR and
venue rules. Discovery accepts finite negative option strikes and delta-neutral
reference prices, which exist in some futures markets. IBKR may reject the request or return incomplete estimates, especially
when the account or instrument is unsupported. This is not an order approval,
execution permission, final margin or commission, or a substitute for risk
controls. Combination contracts and non-tradable reference contracts are not
supported. Broker margin amounts do not assert a currency; confirm it with IBKR.
See [IBKR margin preview documentation](https://interactivebrokers.github.io/tws-api/margin.html).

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

The unauthenticated health endpoint returns only status and connection state and
does not initiate a broker connection. Detailed account IDs, broker endpoint,
client ID and policy diagnostics moved to the authenticated details endpoint;
clients consuming those fields from `/health` must migrate. If authentication
is deliberately disabled, the details endpoint is also unauthenticated, so do
not expose that configuration outside a trusted isolated environment.

The HTTP app and its process-wide MCP server must use identical authentication
and MCP transport settings. App startup rejects mismatched settings instead of
silently using different credentials or bypass policies. Configure these values
before importing the server and restart the process after changing them. The app
copies and revalidates supplied settings, including production requirements.

`python scripts/mcp_smoke.py` is strictly read-only. Configure an agent token and
the independently confirmed expected Paper account via `AUTH_AGENT_TOKEN` and
`IB_PAPER_ACCOUNT` in the environment or the selected `--env-file`. The script
requires a loopback MCP URL, checks that anonymous access is rejected, confirms
the sole connected Paper account, and runs a small read-only contract search
when the server offers that optional tool.
It prints counts only, does not accept an execution token and never submits,
cancels, replaces or flattens orders. The old `--no-execution` flag remains a
no-op for compatibility; no execution mode exists. A successful smoke is not
proof of complete reconciliation or authorization to enable LIVE trading.

## Single-Client Model

The trading app should own the broker session.

- One shared IB client session is used by both REST and MCP.
- Order placement, status, cancel, replace, and exit management should go through the app.
- Separate external IB clients are acceptable only for manual debugging, not for normal automation.

This keeps order visibility, approvals, audit logging, and lifecycle management consistent.

Cancellation requests require the configured, writable paper account and an
unchanged broker session. Bulk cancellation rejects the entire visible set if
any order has an unknown or different account. It can cancel protective orders;
inspect the selection before using it. Cancellation is asynchronous: the
bulk response now uses `requested_order_ids` instead of `canceled_order_ids`; migrate
consumers because those IDs indicate requests, not broker-confirmed cancellations.
The `position_close_requests_submitted` audit event likewise records submissions,
not confirmed flat positions; inspect broker orders and positions after success or
failure, including when a bulk action stops after a partial submission.
Bulk position close preserves each observed account, contract ID and primary
exchange, validates the batch before submission, and rejects a requalified
contract or verified Paper account that differs from the observed position.
Positions may change after observation, and this does not prove a fill or a
complete broker snapshot.
If a request fails partway through, some cancellations may already have been
sent; inspect the broker directly. LIVE cancellation is blocked until a
protective-order and emergency policy has been reviewed.

A paper submission remains unresolved until a matching broker status callback
is observed for every leg, with the expected account, contract and order
reference in the same session. A callback acknowledges receipt; it does not
prove a fill or a final order state. Timeout, disconnect, or partial leg
acknowledgement leaves the durable intent unresolved and blocks subsequent
submissions; inspect broker state before recovery. Replacement is blocked until
modification acknowledgement and risk checks are implemented. Existing
unresolved intents are not cleared by these observations.

Paper market-order risk checks require a valid, positive, uncrossed bid and ask
and compute the spread from those prices even if a prior close is available.
This check does not establish per-side quote freshness or bound the eventual
execution price; live execution remains blocked pending stronger controls.

Market orders require recent, independently received live bid and ask price
updates; `RISK_QUOTE_MAX_AGE_SECONDS` defaults to 5 seconds (maximum 60).
The check applies even if delayed market orders are otherwise enabled. Receipt
times are local application observations, not exchange timestamps or guarantees
of executable prices. Missing, stale, future or mismatched timestamps fail
closed. These checks do not establish LIVE readiness.

The market-order bid and ask receipt times are checked again after contract
qualification, immediately before the broker submission call. If either side
has expired during order preparation, submission fails closed. Receipt time
still does not guarantee exchange freshness or bound the execution price.

If the final quote-age guard rejects a single market order before entering the
broker call, the matching durable intent is recorded as `not_sent`. That request
ID remains consumed, while a new request ID may be evaluated normally. If the
journal update fails, or the broker call was entered, the intent remains
unresolved and continues to block new submissions pending reconciliation.

The position-limit estimate considers each visible buy and sell order as
independently fillable, including the proposed order. It can therefore block a
reduction when existing exposure already exceeds policy. Still-open orders with
zero or unavailable remaining quantity are conservatively counted at their full
size. The gross check includes visible same-contract orders at the reference
price; it does not cover all pending orders, external clients, execution-price
changes or actual daily turnover. LIVE remains blocked pending reconciliation.

Account risk and percentage sizing require one identifiable account and an
unambiguous base currency; monetary fields are read only from that account and
currency. Conflicting duplicate fields or exchange rates are unavailable rather
than guessed. The unique NetLiquidation currency is used when IBKR does not
provide an explicit base currency; this inference and account-summary freshness
require broker validation before LIVE use.

Bridge-managed console and file handlers suppress routine Peewee SQL debug
records and redact Peewee diagnostic messages and tracebacks. This does not
sanitize historical logs, the SQLite database itself, separately configured
handlers, or logs from other containers; protect and retain those separately.

Exposure checks request IBKR's current all-open-orders snapshot and combine it
with session-cached orders. This widens visibility to other API clients but is
not a subscription, cannot guarantee manual or external order coverage, and can
be stale immediately. Snapshot timeout or cancellation blocks further snapshot
requests until reconnect. Cancellation remains limited to orders associated with
the connected API client; bulk cancellation refuses mixed-client selections.

For visible orders on the same qualified contract, the highest usable reported
limit or stop field is included in the pending and resulting-position valuation;
the new order's own notional remains separately estimated. A visible same-contract
order without a usable price blocks new submission. Only LMT, STP and STP LMT
are currently valued, using their required type-specific price fields; trailing,
market and other types remain unvalued even if an auxiliary field is populated.
Stop triggers and sell limits do not cap future execution prices.
These estimates do not establish complete cross-symbol or daily risk.

Gross-risk estimates also include visible open orders on other stock and forex
contracts when account, quantity, price and base-currency conversion are
available. Orders that cannot be valued, including unsupported derivative
units, block new submission rather than contributing zero. The estimate can
use the highest applicable order field or a matching portfolio mark, but a mark
cannot make an unsupported or incomplete order type valued; neither proves freshness or
bounds execution price. It does not prove complete broker visibility or daily
exposure accounting, and can conservatively block a reducing order.

For an `OPT` or `FOP` generic quote, `model_sensitivity` is available only when
IBKR supplies a usable multiplier and model delta. It reports the estimated
premium change for one long contract per one unit of underlying price movement
in the option quote currency. It is not maximum loss, margin, portfolio delta,
assignment risk or execution approval. Greek timestamps are not established by
the generic quote time; live data may require subscriptions for both option and
underlying. Derivative execution remains disabled.

Approval mandate decisions and use counts are read and updated in short SQLite
write transactions. Bridge processes sharing the same SQLite database cannot
consume the same final use or overwrite a newer revocation using a stale cache.
This coordination does not extend across separate database files, unverified
network filesystems, external broker clients, or deployments running older code.
An approval can be consumed even if a later order step fails; inspect before
creating another approval.

Order submission, reduction, close, OCA, cancellation and replacement paths
acquire a durable execution guard before broker-dependent checks. Cooperating
updated processes sharing one reliable SQLite file cannot evaluate and submit
concurrently. A process crash leaves the guard in place. Operators can inspect
`GET /api/v1/trading/execution-guard` (diagnostics scope) or the MCP tool
`trading_execution_guard_status`. The execute-scoped recovery endpoint
`POST /api/v1/trading/execution-guard/recover-pre-effect` accepts the displayed
`guard_id` and an `actor` label; MCP exposes `trading_recover_pre_effect_guard`.
The actor is a self-reported audit label, not a verified human identity. Recovery
is audited atomically and succeeds only if the original owner no longer holds
the POSIX lock, the guard is provably pre-effect, the original lock file is
intact, and no submission intent remains unresolved. It cannot recover legacy,
effect-possible, or otherwise ambiguous guards. Investigate broker orders, fills,
pending intents and partial cancellations in those cases; do not delete the guard
or lock file as a shortcut. Keep the SQLite database and its `.execution.lock`
file on the same reliable filesystem shared by cooperating processes; POSIX lock
semantics on network filesystems require independent verification. Migration 011
marks existing guards unknown, and older bridge versions fail closed when they
try to create a guard after migration. Upgrade all processes together. The guard
does not coordinate separate databases or external broker clients, or guarantee
fresh broker state; LIVE remains blocked.

### SQLite backups

For recognized bridge databases, create an isolated, consistent backup with
`python scripts/quarantined_backup.py SOURCE NEW_BACKUP`.
The destination must not exist; the tool uses SQLite's online backup API,
checks integrity, creates a mode-0600 file and publishes it atomically. It
deliberately sets the backup's durable execution guard to `unknown`, even if the
source had no active guard. Existing guard identity and submission intents are
retained in the backup. The running source is not changed. Protect and encrypt
backups separately: they contain account and trading records.

To encrypt a completed, quarantined standalone backup for an existing OpenPGP
encryption key, use `python scripts/encrypt_backup.py BACKUP NEW_OUTPUT.gpg
--recipient FULL_FINGERPRINT`. GnuPG must be installed and the full fingerprint
must be verified out of band; the tool does not fetch keys, choose a recipient,
upload data or delete the plaintext. It creates a mode-0600 encrypted file
without overwriting an existing destination. Store the private key and recovery
instructions separately, verify decryption in a secure isolated location, and
apply the quarantine and reconciliation rules to the decrypted copy. The
existing plaintext backup remains sensitive and must be protected separately.

For an older source schema, the tool adds only the guard schema to the copy; it
does not run other migrations or change their recorded status. On a later test
restore, guard-aware code must perform its normal migrations before use. Older
bridge versions do not honor this guard: never restore a copy into old code.
Unrecognized or future migration schemas are rejected.

Test restores only to a separate location with the bridge stopped or isolated;
never replace a database used by a running process. A restored copy cannot use
the automatic pre-effect recovery path: broker orders, fills, external activity,
pending intents and approval mandates may have changed since the snapshot. There
is currently no verified automated procedure to release a restored backup for
execution. Do not delete its guard as a workaround. Backups made by copying files
outside this tool do not receive this quarantine, and all restored deployments
must use guard-aware code and the same reliable SQLite/lock filesystem. This
tool is not a substitute for off-host storage, restore drills or reconciliation.

The broker reconciliation endpoint is an observational comparison, not proof
of reconciliation: its order IDs can collide across clients, account scope and
snapshot completeness are unverified, and it does not reconcile executions.
It does not update lifecycle history and reports `reconciliation_complete=false`
and `healthy=false`. Earlier versions may have written `BrokerMissing` lifecycle
events based on incomplete observations; investigate those records against the
broker rather than treating them as evidence of a terminal order.

Recent execution reads are account-scoped, limited to the last 25 cached fills,
and do not mutate order history. A fill may be partial or later corrected; even
an empty response does not prove the broker has no other executions. In a
multi-account session specify the account. Previous bridge versions may have
written `broker_fill` lifecycle events labeled `Filled` for partial fills;
verify those historical entries against broker order status and executions.
Order-status lookup now reports a cached fill as `UNKNOWN` when no open trade is
visible, because the fill alone does not establish final order status. Lookup
requires a numeric broker order ID and one selected account; provide the
optional `account` and `client_id` when needed. Conflicting clients, permanent
IDs, contract IDs or missing identity cause an error instead of selecting an
arbitrary order. Shared BAG IDs are not used to correlate separate combo
records. The response is still a cached session observation and cannot prove
that no other orders or fills exist; composite bracket IDs are not accepted.

The execution-quality endpoint summarizes the quantity-weighted price of
identifiable cached fills for one account, client, permanent order and contract.
It does not use the current market price as an execution-time benchmark or
infer slippage, order completion or commissions; `quality` is `unknown`. Missing,
conflicting or corrected execution IDs, pending price revisions and shared BAG
identities are rejected. The cache may be incomplete and this summary is not
broker reconciliation. Existing consumers must handle the changed semantics and
nullable instrument type. See [IBKR execution corrections](https://interactivebrokers.github.io/tws-api/executions_commissions.html).

Market-session status without a contract is `unknown`; fixed weekday and clock
hours do not establish holidays, early closes or venue-specific trading. Supply
`con_id` and `exchange` to inspect one broker contract's indicative trading and
liquid schedules. Missing coverage, invalid/ambiguous time zones and malformed
or incomplete schedules produce unknown rather than a guessed state. Order-type
eligibility is not inferred. Broker schedules can be stale and are not trading
authorization. See [IBKR contract schedules](https://interactivebrokers.github.io/tws-api/contract_details.html).
Consumers must handle nullable session and permission fields.

Portfolio risk valuation cross-checks known position and portfolio rows by
account, contract and quantity. `valuation_complete` only describes those
observed rows; both collections come from broker caches and matching or empty
collections cannot prove freshness or completeness. Accordingly the response
also reports `broker_snapshot_verified=false`; it is not a trading authorization.
Portfolio risk rows retain the broker security type, contract ID and multiplier.
For types other than stocks and forex, `instrument_type` is null and any
matched `broker_market_value` is shown only as broker-reported value; it is not
treated as gross exposure or a loss bound. Aggregate valuation stays incomplete
until product-specific risk is implemented. Combination IDs are not matched by
ID alone because different leg sets may share the same ID.

For combination market data, `POST /api/v1/trading/contracts/combo-quote` and
`trading_combo_contract_quote` accept a symbol, currency, exchange and ordered
list of explicit legs (contract ID, ratio, action and leg exchange). The bridge
requests a read-only BAG quote and falls back to delayed data when necessary.
Signed bid/ask values, including zero and -1, are retained only when their
reported size is positive; a missing size is not treated as a usable side.
The result does not establish quote freshness, entitlement, fillability, risk
limits or permission to trade. Availability depends on IBKR, venue and account
subscriptions; a delayed stock-combo quote was observed on a read-only Paper
connection, but other products and real-time subscriptions remain unverified.
See [IBKR spread contracts](https://interactivebrokers.github.io/tws-api/spread_contracts.html)
and [market-data requests](https://interactivebrokers.github.io/tws-api/md_request.html).
`POST /api/v1/trading/contracts/combo-history` and
`trading_combo_contract_history` accept the same explicit legs plus historical
bar parameters. IBKR derives combination historical data from leg data rather
than storing separate combination history; availability depends on venue,
instrument, subscriptions and retention. The returned data mode is unknown. A
read-only Paper request for one stock combination returned bars; this does not
establish availability for other instruments or venues. A later request for the
same combination returned IBKR error 200, so this observation is not a
reliability guarantee. See [IBKR historical data](https://interactivebrokers.github.io/tws-api/historical_bars.html)
and [spread restrictions](https://interactivebrokers.github.io/tws-api/spread_contracts.html).
For inspection when combo history is unavailable, use
`POST /api/v1/trading/contracts/combo-leg-history` or
`trading_combo_leg_history` with the same input. Each leg is qualified and
requested independently, with partial failures and bounded per-leg results.
If the broker session changes, all collected bars are discarded. `complete`
means each leg returned bars during the same session; it does not establish
timestamp alignment, equal currency, data freshness, a combo price, or trading
support. Do not add or subtract leg OHLC values as if they were observed combo
trades. One read-only Paper test returned history for both stock legs when the
direct combo history was unavailable; this does not guarantee other products.

`POST /api/v1/trading/contracts/stock-symbol-search` and
`trading_search_stock_symbols` search IBKR stock symbols or security names;
the broker can also return other security types, so inspect `sec_type`.
IBKR returns at most 16 matches; the response indicates local truncation and
when the broker's result cap may hide additional matches. Derivative security
types are hints, not qualified contracts. Requests are paced per bridge broker
connection; independent clients are outside that coordination. An empty result
is distinct from a broker timeout. This is not a search of every security type;
use contract discovery to qualify a specific instrument. See [IBKR stock contract search](https://interactivebrokers.github.io/tws-api/matching_symbols.html).
