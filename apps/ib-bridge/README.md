# IB Bridge

Python 3.11.5 or newer is required. Existing Python 3.11.0–3.11.4
installations must be upgraded before installing this version.

CI audits the locked production Python dependencies with `pip-audit` on its
Linux/Python 3.12 runner. The check uses an external advisory service and fails
if the service is unavailable or reports a vulnerability. It does not cover
other platforms, the base operating system, unknown vulnerabilities, or
whether a reported advisory is exploitable in this application.

The bridge currently targets `ib_async` 3.1.x and MCP 1.x. The 3.x client uses
the protobuf wire protocol and requires TWS or IB Gateway 10.51 or later
(server version 226). The documented production gateway baseline is older, so
this candidate must not be deployed until the gateway migration and read-only
Paper verification in [issue #208](https://github.com/excho0/ETrader/issues/208)
are complete. Live trading remains behind its separate production gates.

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

### Read-only Paper MCP smoke

The optional `scripts/mcp_smoke.py` check is read-only and accepts only a
loopback MCP URL. It requires `--expected-account` supplied separately after
confirming the Paper account in IBKR; it never uses `IB_PAPER_ACCOUNT` from the
bridge environment file as the expected identity. To avoid placing the account
ID in shell history or command arguments, use `--prompt-for-expected-account`
from an interactive terminal. The prompt hides the input and rejects non-TTY
execution. The agent token may come from
`AUTH_AGENT_TOKEN` in the environment or the selected env file.

```sh
uv run python -m scripts.mcp_smoke \
  --url http://127.0.0.1:8040/mcp/ \
  --env-file /path/to/smoke-token.env \
  --expected-account DU0000000
```

For an interactive account prompt:

```sh
uv run python -m scripts.mcp_smoke \
  --url http://127.0.0.1:8040/mcp/ \
  --env-file /path/to/smoke-token.env \
  --prompt-for-expected-account
```

Use a separately verified Paper account in place of the example. The smoke
rejects anonymous MCP initialization and checks the connected mode and sole
managed account before optional read-only market discovery. It prints counts
only, sends no orders, and does not establish that the service is production or
LIVE ready.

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

Mandate creation, approval, rejection, revocation and consumption commit their
SQLite state and audit event together. Audit actors are self-reported labels,
not independently verified identities. This transaction does not cover broker
activity or prove order submission, acknowledgement or execution.

## Environment

Typical local settings:

```sh
IB_TARGET_MODE=paper
IB_BROKER_BACKEND=auto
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
ENABLE_PAPER_MARGIN_PREVIEW=false
ALLOW_LIVE_ORDERS=false
ENV=dev
AUTH_ENABLED=true
AUTH_AGENT_TOKEN=change-me-agent-token
AUTH_EXECUTE_TOKEN=change-me-execute-token
MCP_HTTP_HOST=0.0.0.0
MCP_HTTP_PORT=8040
MCP_HTTP_ISSUER_URL=http://localhost:8040
MCP_HTTP_RESOURCE_SERVER_URL=http://localhost:8040/mcp/
```

`IB_REQUEST_TIMEOUT_SECONDS` defaults to 30 and must be finite, greater than zero,
and no more than 300 seconds. Update existing configurations outside this range
before deploying; invalid values prevent startup. Account-summary observation
uses this as a per-step timeout, subject to cooperative async cancellation.

## Live Safety

Real-money order submission is **not ready**. Keep `ALLOW_LIVE_ORDERS=false`
at all times. Production defaults to `IB_READ_ONLY=true` and
`ALLOW_PAPER_ORDERS=false`. Paper execution can be enabled only with an explicit
Paper target, `ALLOW_PAPER_ORDERS=true`, `IB_READ_ONLY=false`, and a matching
writable Paper TWS or Gateway API setting. This does not enable LIVE orders.
A live connection or successful preview does not establish that execution is safe.

Configured trade, position, gross exposure and approval-notional limits are in
the verified account's base currency. Guardrail responses retain the original
instrument-currency estimates and also show converted base-currency estimates and
the exchange rate used. Missing account identity or FX blocks comparison rather
than treating an unconverted number as safe. Existing approval mandates that lack
an account and base-currency scope cannot be used and must be recreated.

Paper order creation requires an explicit `IB_PAPER_ACCOUNT` that
matches the sole managed account in the connected paper-target session. The
bridge captures that session before order risk evaluation,
binds each order to that account, and rejects a changed session before submission.
This checks configured target and session identity; a port alone does not prove
the account is simulated, so verify the account in IBKR too. This does not make
distributed risk decisions atomic or make partial multi-leg submissions recoverable.
`POST /api/v1/trading/positions/exit/oca/preview` and the MCP tool
`trading_preview_position_exit_oca` require preview scope and return individual
leg guardrails plus a hypothetical position if both legs and observed pending
sells fill. It compares twice the larger observed leg notional estimate with the
configured per-trade and approval thresholds and counts both new orders. These
partial checks compare an observed-price position estimate, concentration and
gross-exposure proxy against their configured limits when the required account,
price, conversion and pending-order data are available. Missing or inconsistent
data stay unavailable. The local account-observation age must not exceed
`RISK_ACCOUNT_OBSERVATION_MAX_AGE_SECONDS` (default 30); this does not prove the
underlying broker values are fresh. None of these estimates is a price bound, complete
pair-risk assessment, cumulative daily exposure or pair approval.
Observations are non-atomic and may omit broker activity; the preview never
authorizes submission. `POST /api/v1/trading/positions/exit/oca/approval-mandate`
and `trading_create_oca_pair_approval_mandate` create a one-use pending Paper
approval request for an exact pair and request ID. Review its account, contract,
prices, quantity, venue and non-atomic risk estimates before approving with the
execute scope. Its fingerprint detects accidental scope inconsistency; it is not
a cryptographic signature against a database administrator. Pair scopes now
also bind all normalized request metadata. Older version-1 pair scopes remain
readable but cannot prepare an intent; create a new request ID and mandate.
An internal, uncalled primitive can atomically consume a version-2 pair mandate,
record its audit event and create a pending intent under the durable execution
guard. Do not invoke it manually: a pending intent blocks later submissions,
and it is not permission to contact the broker. Pair mandates cannot approve a
single order, and the OCA submission path remains blocked pending integration,
partial-send recovery and broker verification.
Use TWS or Gateway to inspect and manage existing broker orders; completed
idempotent responses can still be replayed without submitting new orders.
Order replacement is blocked in all modes until modification acknowledgement and
risk checks are implemented and verified.
For paper submissions the resolved contract ID must agree across the position,
conflict, available quote and final order qualification. Reductions also recheck
the position direction and remaining quantity before submission.

Within one bridge process, creation, reduction and position-close
requests serialize their checks and submission. This lock does not cover other
processes, broker UI or other clients, and it does not prove that broker state is
fresh or that an interrupted submission was not accepted. Use one bridge worker;
do not treat the lock as a substitute for durable reservations and reconciliation.

All order submissions, close/reduce operations and OCA exits require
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

Live order submission through the ordinary guardrail path is additionally blocked until
the system can measure and verify cumulative daily exposure. Live order replacement is
also blocked until it has equivalent risk checks. A gross-position snapshot is not a
daily exposure counter. `ALLOW_LIVE_ORDERS=true` cannot override this blocker. Treat
this as a production blocker, not a configurable limit.

For read-only live-account observation and the required review, see the
[production runbook](../../docs/production-runbook.md). If order state or
connectivity is uncertain, inspect and manage orders directly in TWS or Gateway;
the bridge may be disconnected or unable to see orders from other clients.

Account and portfolio risk observations reject a changed broker session or
managed-account list during collection. They do not select an account from a
partial summary when multiple accounts are managed. Account position and order
counts are account-scoped and become `null` when identity is unavailable. These
checks do not prove that cached broker collections form a complete snapshot.
Account-summary, position and open-order caches are tied to the active broker
connection generation; a disconnect or reconnect invalidates the observation.
Quote and market-snapshot caches also require an active unchanged connection,
including when serving a cache hit; this does not guarantee quote freshness or
broker entitlements.


Historical bars with missing, nonfinite or inconsistent OHLC values are rejected
instead of filling missing prices with zero. Level maps now expose explicitly
named range and previous-bar fields. Legacy current-price, session, prior-day,
rolling-day and VWAP fields remain `null` because session coverage is not
established. A range volume-weighted bar average is available only for trade
bars with usable broker averages and volume; it is not a verified session VWAP.
Historical caches are scoped to the broker connection generation. Composite
requests fail if the connection changes between frames, and their outer
deadlines account for the number of broker requests and live/delayed fallback.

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

## Authentication

Before a production rollout, inspect the running Docker settings without printing
tokens or account data. The candidate image must already be pulled by its
digest, and the host path must be the one Compose will mount at
`/data/ib-bridge`:

```sh
candidate_data_dir="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data/ib-bridge"}}{{.Source}}{{end}}{{end}}' etrader-ib-bridge)"
sudo python3 apps/ib-bridge/scripts/deployment_preflight.py \
  --expected-revision "$APPROVED_BRIDGE_REVISION" \
  --candidate-image "$IB_BRIDGE_IMAGE" \
  --candidate-data-dir "$candidate_data_dir" \
  --bridge etrader-ib-bridge --broker etrader-ib-tws \
  --deployment-env-file /etc/etrader/production.env --broker-profile tws \
  --systemd-unit etrader-compose.service
```

Use the full source commit SHA approved for deployment as
`APPROVED_BRIDGE_REVISION`. The bridge image must carry the matching
`org.opencontainers.image.revision` label; missing or mismatched provenance is a
blocker. The label detects accidental drift but is self-reported metadata, not a
cryptographic attestation; deploy the exact CI-published digest as well. The
preflight resolves the protected production Compose model in memory and checks
its risk settings without printing tokens or account values. It also checks that
the digest-pinned candidate is non-root and can read/write the configured data
directory using an isolated, no-network probe that makes no host-file changes.
For a systemd-managed stack, pass `--systemd-unit etrader-compose.service` to
verify the loaded service uses the Production overlay, protected env file, and
published image without a local build. If the option is omitted, systemd
launch configuration is reported as unchecked.
Resolve `candidate_data_dir_access_unsafe`
before recreating the service. Use the gateway container name if applicable.
An external broker cannot be inspected by this command and must be verified
separately. Missing explicit security settings are reported as blockers,
because image defaults can differ.
The check accepts either an explicit read-only configuration or the separately
opted-in Paper execution configuration. For Paper execution, all three settings
must agree: `ALLOW_PAPER_ORDERS=true`, `IB_READ_ONLY=false`, and the selected
TWS/Gateway API must be writable; the non-selected broker profile remains
read-only. Paper execution also requires the exact expected Paper account and
the normal authenticated, quote and risk gates. Missing or inconsistent settings
are blockers. `IB_READ_ONLY` is a bridge setting, not verification of broker UI
behavior; confirm the selected broker's API setting separately. LIVE order
submission remains prohibited in Production. The application enforces the same
Paper-only opt-in and rejects LIVE orders and Paper margin what-if.
Security-relevant environment names must appear once, in canonical uppercase:
case variants or duplicate entries are blocked because application settings are
case-insensitive and could resolve to a different value. Malformed environment
records are also blocked without reporting their contents.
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

Approval tools do not bypass execute-scope protection. Creating or reading a mandate can be preview-scoped, but approving, rejecting, revoking, or submitting still requires execute authority.

## API Shape

HTTP routes are versioned under `/api/v1`.

`GET /api/v1/trading/probe` and MCP `trading_connectivity_probe` report TCP
reachability for each configured Gateway and TWS endpoint, alongside whether
the bridge's existing IB API session is connected. The probe is observational
and never initiates or retries a broker session. Per-endpoint errors are
sanitized; a reachable TCP port alone does not establish a successful API
handshake or account readiness.

`POST /api/v1/trading/contracts/discover` and MCP `trading_discover_contracts`
send an identifying contract description to IBKR's contract-details API. They
return broker identifiers and product metadata, including derivative expiry,
strike, multiplier, trading hours and combo legs when provided by IBKR. Use
specific identifiers to avoid large ambiguous searches. IOPT warrants and
structured products require a `con_id` or `local_symbol`. Contract IDs supplied
in JSON/MCP must be integers between 1 and 2147483646; strings, booleans and
floating-point values are rejected. Discovery reserves zero for a query identified
by other fields. Update clients that previously sent IDs as strings before deploying.
Results depend on the
broker, account and entitlements; truncation limits the response, not the amount
of data requested from IBKR. Discovery is read-only and does **not** indicate
that a contract is supported by ETrader's quote, history, risk or execution
paths. Generic read paths cover additional types with documented limitations;
execution paths are restricted to stocks and forex and remain safety-blocked. In particular, the
broker's shared combo contract ID is not a unique identity for a combination.
The capability matrix lists the product types with dedicated descriptions, but
it is not a closed allowlist: an unlisted `SecType` can receive a generic
fallback for contract discovery, conId-based quote/history, portfolio and
open-order reads when IBKR returns a uniquely qualified contract. Those paths
remain conditional on the broker, venue, account and data entitlements. The
fallback does not provide product-specific position P&L or risk, an order
adapter, or Paper/LIVE execution; both execution modes stay blocked. IBKR notes
that contract fields evolve, so support must be checked against the installed
language API and broker response rather than inferred from a fixed catalog
([Contract object](https://www.interactivebrokers.com/docs/tws-api/doc/contracts/object),
[contract structures](https://www.interactivebrokers.com/docs/tws-api/contracts/introduction)).
Additional broker-supplied fields include security identifiers, underlying and
expiration metadata, price magnifiers, optional delta-neutral components and
bond details. Bond flags with the library's default false and a zero coupon are
reported unknown because absence cannot be distinguished from an actual value.
For a bond, pass its CUSIP as the contract `symbol` with `sec_type: "BOND"`,
`exchange: "SMART"`, and the trading currency. A discovery query looks like:

```json
{"sec_type": "BOND", "symbol": "<CUSIP>", "exchange": "SMART", "currency": "USD"}
```

IBKR documents this BOND-specific symbol convention; it is separate from the
optional `sec_id` and `sec_id_type` fields. Bond detail fields are limited by
IBKR's market-data licensing, so an omitted field is not proof that the value
is absent. IBKR may also require entitlements; discovery does not validate order
eligibility, pricing, contract risk or execution. See the [IBKR bond contract
documentation](https://www.interactivebrokers.com/docs/tws-api/contracts/bonds) and
[contract details reference](https://www.interactivebrokers.com/docs/tws-api/doc/contracts/details).
The stock and FX qualification paths require one broker result with a valid
contract ID and matching product type, symbol and currency. Comparison ignores
case and surrounding whitespace, but does not infer symbol aliases; a broker
canonicalization that changes the symbol is rejected and must be reviewed.
This is stricter than accepting the first result, and may require clients to
provide the broker's canonical symbol. Qualification does not authorize orders.

Discovery accepts finite signed option strikes and delta-neutral reference
prices because some futures markets can have negative prices. This does not
change order validation or enable any product for execution.
Venue-to-market-rule mappings are reported only when broker lists can be paired safely; missing or ambiguous mappings carry a warning. This does not validate an order.
`GET /api/v1/trading/contracts/market-rules/{id}` and MCP `trading_market_rule`
read broker price-band increments for a rule ID. Select the rule for the
intended venue from contract discovery. The result includes the local observation
time and whether it was reused from this client session. Because IBKR callbacks
identify a rule rather than a unique request, a rule is requested at most once
per client object; a failed request or reconnect requires a new client object
before requesting that rule again. A client object also has a bounded number of
unique rule observations; after the limit, create a new client object. Availability depends on the broker and a
cached rule may change. These observations do not validate an order or establish
trading permission. See [IBKR minimum increments](https://interactivebrokers.github.io/tws-api/minimum_increment.html).

`POST /api/v1/trading/contracts/market-rules/resolve` and MCP
`trading_contract_venue_market_rule` resolve one exact contract ID and an
explicit venue to its broker-reported price bands. For example, the request
body is `{"con_id": 265598, "exchange": "SMART", "reference_price": "100.00"}`.
The optional decimal reference price selects the reported band at or below that
price; it does not determine whether the price is a valid tick. Ambiguous
mappings or changed broker sessions fail closed; missing venue or rule
information is reported explicitly. Shared combination contract IDs require explicit leg
identity and are not supported by this operation. The result is informational
and never validates a price or authorizes execution.


`POST /api/v1/trading/contracts/quote` and MCP `trading_generic_contract_quote`
request a read-only quote by uniquely resolved contract ID and exchange, with a
delayed-data fallback. Combo and continuous-future IDs are excluded from this
generic path. `quote_available` can be true for a close-only observation. The
separate `has_two_sided_market` flag is true only when both bid and ask prices
are present. Neither flag establishes size, freshness, entitlement, risk or
order-execution support; check the values and data mode directly.
Nonpositive bid, ask and last prices require a positive broker size to be
reported. The displayed values do not establish execution-time freshness.
Option model, bid, ask and last Greeks are returned separately when IBKR has
already supplied them; they may be absent even when a price is available.
`POST /api/v1/trading/contracts/history` and MCP
`trading_generic_contract_history` request historical bars for one uniquely
resolved contract, including an explicitly identified continuous future.
Combination history is not implemented in this path. Response limits retain
the latest bars and do not limit the upstream broker response. The source does
not currently report historical data mode, so it is labeled `unknown`.
`GET /api/v1/trading/contracts/market-depth-venues` and MCP
`trading_market_depth_venues` list the broker's depth venue catalogue. This is
not a depth subscription or proof of entitlement, contract coverage, complete
books or execution support. IBKR's response has no request ID; after a timeout
or cancellation the bridge requires a reconnect before retrying this request.

`POST /api/v1/trading/contracts/option-chains` and MCP
`trading_discover_option_chains` return IBKR option-chain parameters for a
qualified underlying. A reported strike and expiry do not guarantee that their
combination exists; qualify the individual option before using it. Response
limits do not limit the upstream broker response.
`GET /api/v1/trading/contracts/portfolio` and MCP `trading_generic_portfolio`
expose account-scoped cached portfolio contracts, including derivative identity
and explicit combination legs. Cached observations cannot prove broker snapshot
completeness, current valuation or product-specific risk; reconciliation is
therefore always reported incomplete. Multi-account sessions require an account.
`GET /api/v1/trading/contracts/open-orders` and MCP `trading_generic_open_orders`
show account-scoped orders visible in the current broker session, including
contract identity and explicit legs. Orders from other sessions may be absent;
an order without a broker-reported account is rejected as ambiguous.
`GET /api/v1/trading/contracts/capabilities` and MCP
`trading_contract_capabilities` list implemented paths by security type.
Conditional paths do not establish broker availability, permissions, complete
data or readiness for execution. Pass `sec_type` to describe one type, including
unlisted broker types; the fallback reports only conditional generic contract-ID
reads and keeps product risk and execution unsupported. `FUT+CONTFUT` is a
discovery-only selector. LIVE execution remains blocked.
`POST /api/v1/trading/contracts/stock-symbol-search` and MCP
`trading_search_stock_symbols` search broker symbol/name candidates. Results can
include other security types, so inspect `sec_type` and qualify a contract before
use. The application limits returned matches; broker completeness is unknown and pacing applies to this connection only. Request IDs remain reserved for the client lifetime, including across reconnects; create a new client when the lifetime limit is reached or the broker object is replaced.
`POST /api/v1/trading/contracts/combo-history` and MCP
`trading_combo_contract_history` request broker-derived historical bars for
explicit combination legs. Availability depends on the broker and entitlements;
the returned data mode is unknown and the data does not approve execution.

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

The details endpoint also reports the last sanitized connection failure stage
(`tcp_probe`, `local_client_prepare`, or
`broker_api_connect_or_startup_sync`) and category (for example,
`Connection refused` or `Connection timed out`). The category is a bounded
classification, not a broker error message. Both fields are cleared after a
successful connection and remain `null` until a failed attempt is recorded.

Readiness also includes `market_data_observation_healthy`. A `false` value
means the broker session remains connected while the market-data decoder guard
has rejected a callback or lost ownership of its decoder hooks. Readiness is
reported as `degraded`, and quote and portfolio-risk reads fail closed. When
`market_data_decoder_failure_message_id` is present, it contains only the IB
message ID associated with the first rejected quote callback. Callback payloads
are never included. Restore market-data reads by reconnecting the bridge to IB,
then verify the authenticated readiness response and a read-only quote before
resuming dependent workflows. Keep TWS running during a bridge-only recovery.

The HTTP app and its process-wide MCP server must use identical authentication
and MCP transport settings. App startup rejects mismatched settings instead of
silently using different credentials or bypass policies. Configure these values
before importing the server and restart the process after changing them. The app
copies and revalidates supplied settings, including production requirements.

## Single-Client Model

The trading app should own the broker session.

- One shared IB client session is used by both REST and MCP.
- Order placement, status, cancellation, and exit management should go through the app. Order replacement is blocked until broker acknowledgement and risk checks are verified.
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

Order submission, reduction, close, OCA and cancellation paths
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

Approval mandate decisions and use counts are read and updated in short SQLite
write transactions. Bridge processes sharing the same SQLite database cannot
consume the same final use or overwrite a newer revocation using a stale cache.
This coordination does not extend across separate database files, unverified
network filesystems, external broker clients, or deployments running older code.
An approval can be consumed even if a later order step fails; inspect before
creating another approval.

Account risk and percentage sizing require one identifiable account and an
unambiguous base currency; monetary fields are read only from that account and
currency. Conflicting duplicate fields or exchange rates are unavailable rather
than guessed. The unique NetLiquidation currency is used when IBKR does not
provide an explicit base currency; this inference and account-summary freshness
require broker validation before LIVE use.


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
qualification and after persisting the execution guard, before the broker
submission call. The connection and Paper account binding are also checked again
after persistence. If either quote side has expired during preparation,
submission fails closed. Receipt time
still does not guarantee exchange freshness or bound the execution price.

Bridge market-data requests are serialized and detach stale cached ticker objects
before a new subscription. Returned observations are snapshots. This prevents a
prior subscription's values from being presented as new by this bridge, but does
not establish external market-data entitlement, exchange freshness or execution
price; other clients and subscriptions remain outside this protection.

If the final quote-age guard rejects a single market order before entering the
broker call, the matching durable intent is recorded as `not_sent`. That request
ID remains consumed. If rejection occurs after the guard was marked
`effect_possible`, the guard remains held even though the call was not entered;
it blocks new submissions pending operator investigation. If the journal update
fails, or the broker call was entered, the intent remains unresolved and also
blocks new submissions pending reconciliation.

The position-limit estimate considers each visible buy and sell order as
independently fillable, including the proposed order. It can therefore block a
reduction when existing exposure already exceeds policy. Still-open orders with
zero or unavailable remaining quantity are conservatively counted at their full
size. The gross check includes visible same-contract orders at the reference
price; it does not cover all pending orders, external clients, execution-price
changes or actual daily turnover. LIVE remains blocked pending reconciliation.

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

New orders are also blocked when an observed nonzero position has an unmodeled
security type or multiplier. Broker gross position value alone is not a verified
product exposure model. Missing position account identity is an error. Multiple
nonzero position rows with the same account and contract ID are rejected as
ambiguous instead of being summed.

The execution-quality endpoint summarizes the quantity-weighted price of
identifiable cached fills for one account, client, permanent order and contract.
It does not use the current market price as an execution-time benchmark or
infer slippage, order completion or commissions; `quality` is `unknown`. Missing,
conflicting or corrected execution IDs, pending price revisions and shared BAG
identities are rejected. The cache may be incomplete and this summary is not
broker reconciliation. Existing consumers must handle the changed semantics and
nullable instrument type. See [IBKR execution corrections](https://interactivebrokers.github.io/tws-api/executions_commissions.html).

Recent execution reads are account-scoped, limited to the last 25 cached fills,
and do not mutate order history. A fill may be partial or later corrected; even
an empty response does not prove the broker has no other executions. In a
multi-account session specify the account. Previous bridge versions may have
written `broker_fill` lifecycle events labeled `Filled` for partial fills. The
order-history response now projects those legacy events with `latest_status`
set to `UNKNOWN`, omits their quantity from the order-level quantity field,
sets `instrument_type` to `null` when the security type cannot be verified, and
includes a warning. The original payload is preserved as historical
evidence and may still contain the old `Filled` value; it is not verified final
broker status. Verify those entries against broker order status and executions.
Order-status lookup now reports a cached fill as `UNKNOWN` when no open trade is
visible, because the fill alone does not establish final order status. Lookup
requires a numeric broker order ID and one selected account; provide the
optional `account` and `client_id` when needed. Conflicting clients, permanent
IDs, contract IDs or missing identity cause an error instead of selecting an
arbitrary order. Shared BAG IDs are not used to correlate separate combo
records. The response is still a cached session observation and cannot prove
that no other orders or fills exist; composite bracket IDs are not accepted.

Market-session status without a contract is `unknown`; fixed weekday and clock
hours do not establish holidays, early closes or venue-specific trading. Supply
`con_id` and `exchange` to inspect one broker contract's indicative trading and
liquid schedules. Missing coverage, invalid/ambiguous time zones and malformed
or incomplete schedules produce unknown rather than a guessed state. Order-type
eligibility is not inferred. Broker schedules can be stale and are not trading
authorization. See [IBKR contract schedules](https://interactivebrokers.github.io/tws-api/contract_details.html).
Consumers must handle nullable session and permission fields.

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


Portfolio risk valuation cross-checks known position and portfolio rows by
account, contract and quantity. `valuation_complete` only describes those
observed rows; both collections come from broker caches and matching or empty
collections cannot prove freshness or completeness. Accordingly the response
also reports `broker_snapshot_verified=false`; it is not a trading authorization.
Portfolio risk rows retain the broker security type, contract ID and multiplier.
For types other than stocks and forex, `instrument_type` is null. Matched
`updatePortfolio.marketValue` contributes to advisory gross notional only for
`IND`, `CRYPTO`, `FUND`, `BOND`, and spot `CMDTY` positions; supported non-FX
CFDs use their matched mark and broker-confirmed underlying type. This is a
marked-value estimate, not a product-specific loss bound. Other types remain
unmodeled for aggregate exposure and keep valuation incomplete. IBKR documents
ForecastEx event contracts as `OPT` on `FORECASTX` and CME event contracts as
`FOP` on a CME venue. Matching contract details are checked for event
classification across up to 32 unique `OPT` and `FOP` positions. An identified
long event position may report its matched broker market value as current
marked premium at risk only when its currency, mark, issuer and total value fit
the documented payout bound. Short, unknown-issuer, mismatched or out-of-bound
positions receive no numeric event estimate. This does not model event
settlement or total portfolio risk, and it does not establish snapshot
freshness, payout certainty, or execution approval. Combination IDs are not
matched by ID alone because different leg sets may share the same ID.

The broker reconciliation endpoint is an observational comparison, not proof
of reconciliation: its order IDs can collide across clients, account scope and
snapshot completeness are unverified, and it does not reconcile executions.
It does not update lifecycle history and reports `reconciliation_complete=false`
and `healthy=false`. Earlier versions may have written `BrokerMissing` lifecycle
events based on incomplete observations; investigate those records against the
broker rather than treating them as evidence of a terminal order.

For an `OPT` or `FOP` generic quote, `model_sensitivity` is available only when
IBKR supplies a usable multiplier and model delta. It reports the estimated
premium change for one long contract per one unit of underlying price movement
in the option quote currency. It is not maximum loss, margin, portfolio delta,
assignment risk or execution approval. Greek timestamps are not established by
the generic quote time; live data may require subscriptions for both option and
underlying. Derivative execution remains disabled.

Generic quotes attach `event_contract` context only when the qualified contract
matches a documented event-contract pattern: ForecastEx `OPT` on `FORECASTX`,
or CME event `FOP` on a CME venue. The context reports the documented $1
ForecastEx or $100 CME payout and the `C`/`P` YES/NO mapping. ForecastEx quote
fields need special care: IBKR documents bid as “Highest Bid” and ask as “Buy
YES Now,” so they are not generic buy/sell sides. Event quotes remain
read-only: this metadata does not add event-specific risk or settlement
modeling and does not enable order submission. Unknown event metadata gets no
payout estimate. See [IBKR's TWS API event trading guide](https://www.interactivebrokers.com/campus/ibkr-api-page/event-trading/).

For combination market data, `POST /api/v1/trading/contracts/combo-quote` and
`trading_combo_contract_quote` accept a symbol, currency, exchange and ordered
list of explicit legs (contract ID, ratio, action and leg exchange). The bridge
requests a read-only BAG quote and falls back to delayed data when necessary.
Optional `preview_action` and `preview_quantity` inputs add deterministic signed
leg-quantity scenarios for every non-empty subset of legs filling at the full
requested ratio. For a BAG with *n* legs this returns 2ⁿ−1 bounded scenarios,
including the complete fill, each individual leg filling alone, and combinations
of multiple legs filling together. Intermediate partial quantities within one
leg are not enumerated. This exposes more unbalanced fill states without
implying that the broker guarantees combo routing. The response marks routing
guarantee as unverified and does not compute account notional, product pricing,
margin, or execution permission.
Signed bid/ask values, including zero and -1, are retained only when their
reported size is positive; a missing size is not treated as a usable side.
A previous close or last trade alone does not end the wait for a sized side.
The result does not establish quote freshness, entitlement, fillability, risk
limits or permission to trade. Availability depends on IBKR, venue and account
subscriptions; this path has not been verified with a live broker subscription.
See [IBKR spread contracts](https://interactivebrokers.github.io/tws-api/spread_contracts.html)
and [market-data requests](https://interactivebrokers.github.io/tws-api/md_request.html).
For inspection when combo history is unavailable, use
`POST /api/v1/trading/contracts/combo-leg-history` or
`trading_combo_leg_history` with the same input. Each leg is qualified and
requested independently, with partial failures and bounded per-leg results.
If the broker session changes, all collected bars are discarded. `complete`
means each leg returned bars during the same session; it does not establish
timestamp alignment, equal currency, data freshness, a combo price, or trading
support. Do not add or subtract leg OHLC values as if they were observed combo
trades. Availability must be verified per product and venue.


Bridge-managed console and file handlers suppress routine Peewee SQL debug
records and redact Peewee diagnostic messages and tracebacks. This does not
sanitize historical logs, the SQLite database itself, separately configured
handlers, or logs from other containers; protect and retain those separately.

### Container base maintenance

The Python base image uses a pinned multi-platform digest and the installer
version is pinned to match CI. Dependabot checks the Dockerfile weekly and can
propose base updates; review and rebuild those PRs promptly for security fixes.
Operating-system packages are still resolved from the configured distribution
repositories at build time, so this does not make the build bit-for-bit
reproducible or replace image scanning and release provenance.

### Submission status fields

The policy profile separates configured order flags from current Paper binding
prerequisites. `paper_order_submission_enabled` is false unless the existing
local broker binding passes its Paper, writable connection and account checks;
a true value is not an order approval and can change immediately. The account
risk snapshot uses the same Paper status. LIVE submission is hard-blocked and
`live_order_submission_enabled` remains false even if its configuration flag is
true. Clients relying on the earlier flag-only meaning must handle this change.

### Experimental Paper margin preview

The guarded broker what-if path is disabled by default and supports only an
explicit read-only Paper configuration with all order submission disabled. It
is not an executable order or risk approval and has not been verified against
a broker in its current implementation. See [Paper margin preview](docs/paper-margin-preview.md)
for prerequisites, limitations and the broker API reference.

Option-chain request IDs remain reserved for the client lifetime to discard late callbacks. Local response limits do not cap upstream broker data; large or malformed observations fail closed.

Account-summary and account-multi observations retain their owned request IDs
for the client lifetime to discard late callbacks, including across reconnects.
A reused ID or lifetime limit requires a new client. Local receipt time does not
prove account-data freshness or completeness and never authorizes an order.

Configured bridge log handlers suppress routine IB account/portfolio payloads
and redact sensitive broker, database, transport, trading, audit and framework
warning/error details; numeric IB error codes are retained when recognizable. Access
logs omit paths and client addresses. This applies only to bridge-managed log
handlers; it does not sanitize historical logs or application databases, or cover
separately configured third-party handlers and other containers. Restrict access
and define retention separately before production rollout.

The [experimental daily exposure ledger](docs/daily-exposure-ledger.md) is an
internal, unreconciled storage prototype; it is not connected to order
submission and cannot authorize trades. Its read-only broker comparison is
available at `GET /api/v1/trading/orders/executions/ledger-comparison` and
`trading_broker_ledger_comparison` (read scope). LIVE execution remains blocked.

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

Contract detail discovery bounds broker callbacks before `ib_async` stores
them: at most 512 detail rows per request, with at most 512 fields and 16,384
characters per callback frame. An oversized or malformed frame fails closed;
more than 512 matching rows fails with guidance to narrow the query instead of
returning a partial result. The API `limit` remains a presentation limit within
that bounded broker result and does not change the upstream cap.
