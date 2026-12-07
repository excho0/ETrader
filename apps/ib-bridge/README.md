# IB Bridge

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

## Live Safety

Live order creation is blocked by default even if the bridge is connected to a live broker session.

To permit new live orders, all of the following should be true:

- `IB_TARGET_MODE=live` or the bridge actually resolves to `connected_mode=live`
- `IB_READ_ONLY=false`
- `ALLOW_LIVE_ORDERS=true`
- the execute token is used
- approval and preview flows pass
- approval mandates, if used, are scoped narrowly and reviewed before approval

Operational rule:

- `cancel`, `flatten`, and `close-position` remain the preferred emergency actions
- do not enable `ALLOW_LIVE_ORDERS` until you have completed a paper smoke pass and a live runbook review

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

Approval tools do not bypass execute-scope protection. Creating or reading a mandate can be preview-scoped, but approving, rejecting, revoking, or submitting still requires execute authority.

## API Shape

HTTP routes are versioned under `/api/v1`.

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

## Single-Client Model

The trading app should own the broker session.

- One shared IB client session is used by both REST and MCP.
- Order placement, status, cancel, replace, and exit management should go through the app.
- Separate external IB clients are acceptable only for manual debugging, not for normal automation.

This keeps order visibility, approvals, audit logging, and lifecycle management consistent.

Bridge-managed console and file handlers suppress routine Peewee SQL debug
records and redact Peewee diagnostic messages and tracebacks. This does not
sanitize historical logs, the SQLite database itself, separately configured
handlers, or logs from other containers; protect and retain those separately.
