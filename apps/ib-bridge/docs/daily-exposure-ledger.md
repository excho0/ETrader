# Daily exposure ledger: design in progress

This is a durable accounting foundation, **not an execution guardrail**. It is
not connected to order submission and cannot authorize live trading. A snapshot
always reports `reconciled=false` and `authorizes_live_execution=false`.

The prototype tracks the gross absolute base-currency value of every fill,
including reducing trades, plus the full amount reserved for each order. It uses
integer millionths of a unit and requires a fixed account currency and an IANA
timezone per account. A trading day is the local calendar day in that timezone;
this is an explicit policy choice, not a claim about the IBKR trading session.
Open reservations carry across midnight. An execution ID is idempotent only
when all recorded details match; corrections fail closed for manual recovery.

Existing or opening positions are not seeded into this daily ledger, and fills
are never netted against those positions or against reducing fills. Position
exposure is a separate guardrail input; this ledger measures gross transacted
notional during the local day plus outstanding reservations. It is not a
measure of starting exposure, net exposure, P&L, concentration, margin, or loss.
Pending orders remain fully reserved across midnight and after a reported
cancel/reject until complete broker execution reconciliation can safely release
them. Commissions and other transaction costs are outside this prototype's
amount model.

Reservations and limits are committed under SQLite `BEGIN IMMEDIATE` so separate
connections cannot both use the same capacity. A partial fill is double counted
against its full reservation, deliberately. A cancelled or rejected status alone
cannot establish that all fills arrived; therefore this prototype **never releases
reservations**, even on a terminal status. The implementation is deliberately
unusable for ongoing production decisions until reconciliation is complete.

Before integration as a guardrail, implement and verify all of the following:

- A startup and reconnect broker snapshot with a proven completeness watermark,
  managed-account verification, external orders and executions, and a recovery
  policy when data is missing or execution history has expired.
- Reconciliation of partial fills, commissions, corrections, cancellations,
  rejected submissions, late events, and orders modified by other clients;
  release reservations only after all relevant executions are reconciled.
- Account-base FX conversion at an explicitly defined time and price source;
  reject stale, missing or unbounded conversions and prices. Order multipliers,
  contract-specific quantities, market-order slippage and combo legs also need
  explicit conservative bounds before any reservation can be calculated.
- Bind database partitions to verified broker account and mode; define safe
  cross-day fill and reservation semantics for the configured timezone and
  enforce the policy with broker-backed paper and crash/reconnect tests.
- Atomically reserve immediately before side effects, reconcile ambiguous
  submission outcomes, and integrate every order, replacement and exit path.
  Keep live submission blocked until these paths are independently verified.

Tracking: issue #8. Estimates are limits on gross transacted notional, not P&L,
portfolio concentration, margin, net exposure, or a guarantee of financial loss.

`record_fills` ingests up to 2,000 already-valued executions atomically. Exact
replays are idempotent; changed execution details or different numeric suffixes
sharing an execution-ID root fail the entire batch for manual reconciliation.
A single-fill call uses the same checks. These safeguards do not verify broker
coverage, timestamps, FX, instrument valuation, or the supplied amounts. The
prototype scans existing IDs to detect corrections and is not performance-tested
for production volumes. Already recorded conflicting corrections also prevent
further ingestion; they are not automatically resolved. The ledger remains
unreconciled and cannot authorize orders.

The internal `ingest_stock_observations` adapter accepts only non-truncated,
account-matched broker execution snapshots containing stocks with a verified
contract ID, supported revision-state evidence, positive quantity and price,
timezone-aware timestamps and the ledger's configured base currency. It rounds
observed stock notional upward to millionths and uses the ledger's atomic batch
and correction checks. Its return value is the number of rows validated, not the
number newly inserted. Unsupported products, FX conversions, ambiguous data and
corrections fail the entire batch. The caller must independently establish the
snapshot's origin and the account's base currency. Prices and quantities are
broker observations, not upper bounds on order execution; commissions and other
costs are excluded. A successful intake does not establish history completeness,
reconcile reservations or authorize trading.

Stock-observation intake stores a versioned, canonical evidence object alongside
each fill in the same transaction. It includes account, contract, order and
execution details and therefore needs the same access controls and encrypted
backups as the ledger. Replays must match the stored evidence exactly, including
numeric strings; formatting differences fail closed. Existing fills without
matching evidence are not silently upgraded. Evidence is caller-supplied and
is not a signature, proof of broker origin, completeness, or reconciliation.
Do not run old and new ledger writers concurrently against the same database.

On Linux, the ledger requires an already-created private directory owned by the
process user, mode `0700`, with safe non-symlink ancestors. A new database is
created with mode `0600`; existing databases and SQLite sidecars must be regular,
single-link files owned by that user with no group or other permissions. The
ledger checks database identity around each transaction and refuses unsafe paths.
Provision the directory before starting the process. Existing permissive files
are rejected rather than silently modified: stop all writers, make a verified
backup, inspect ownership and links, and migrate under operator control.

These checks do not provide encryption or defend against privileged processes,
other processes running as the same user, or hostile mount/filesystem changes.
Encrypted backups, restrictive host access, reconciliation and operational review
are still required. This experimental ledger is not a submission gate.

The internal `compare_stock_observations` function compares a non-truncated,
account-matched stock observation with ledger evidence in one database
transaction. It reports exact-evidence matches, observed executions not yet
recorded, conflicting evidence and the number of ledger records not seen in the
observation. The last count includes the entire local account history, which may
extend beyond the broker's observation window; it is not proof that those
records are missing from the broker. Corrections, duplicate IDs, unsupported
products and ambiguous inputs fail closed. Samples are bounded to 50 IDs and
contain sensitive identifiers. The result carries observation and comparison
timestamps but remains `history_complete=false`, `reconciled=false` and
`authorizes_live_execution=false` even if every count matches. This internal
comparison neither updates the ledger nor resolves reservations or intents.

Issue #297 exposes that comparison as read-only `GET
/api/v1/trading/orders/executions/ledger-comparison` and MCP tool
`trading_broker_ledger_comparison` (both require the bridge read scope). The
service requests a fresh broker execution snapshot, then opens only the
pre-existing mode-specific ledger in SQLite read-only mode. Configure
`DAILY_EXPOSURE_LEDGER_PATH_PAPER` or
`DAILY_EXPOSURE_LEDGER_PATH_LIVE` to override the default
`<DATA_DIR>/daily-exposure-{paper|live}.sqlite3` path. The database must
already satisfy the ledger's ownership, mode and schema checks; comparison
never creates a ledger or provisions its directory. The response contains
counts and timestamps only, omits account and execution identifiers, and
always reports history as incomplete, reconciliation as false, and trading
authorization as false. It does not mutate fills, reservations, intents or
broker state. Counts describe the received snapshot and local ledger only;
they do not establish broker history completeness or prove that unmatched
records are errors. This endpoint is diagnostic evidence, not a risk gate.

Each ledger now requires explicit `broker_mode="paper"` or `"live"` at
construction and persists an IBKR/mode/schema identity in the database. A
mismatched, missing or changed identity fails closed on every transaction.
Existing databases with any legacy schema and no mode identity are not silently
labeled; stop writers, preserve a verified backup and perform an explicitly
reviewed offline migration after independently verifying the account and mode.
Use separate data paths for Paper and LIVE. The mode is caller-supplied, not
proof of broker account identity. Execution intake and comparison require the
snapshot's connection mode to match the ledger; that mode reports the selected
connection target and still requires independent broker-side verification.
Neither a match nor a mode label authorizes trading.

## Repeat the read-only empty Paper observation

After reviewing the configured host and Paper port, use a separate, unused,
nonzero API client ID. A duplicate client ID can disrupt another client. Enable
read-only mode in the broker API as well as in the bridge settings. With order
and what-if flags disabled, run from `apps/ib-bridge`:

```sh
IB_CLIENT_ID="$UNUSED_CLIENT_ID" IB_TARGET_MODE=paper IB_READ_ONLY=true \
ALLOW_PAPER_ORDERS=false ALLOW_LIVE_ORDERS=false ENABLE_PAPER_MARGIN_PREVIEW=false \
uv run --locked python -m scripts.paper_ledger_observation_smoke
```

The script verifies a sole DU account and stable session, derives a currency
candidate from the broker summary, requests an execution snapshot, and uses a
private disposable ledger only if the result is empty. A nonempty result is
skipped for separate product and valuation review. Output contains no account
identifier, balance or raw broker error. Exit status 0 verifies only this empty
read path; status 1 means nonempty data was skipped and status 2 means the check
was unavailable. A selected target and currency candidate do not independently
prove account identity, freshness, complete history or LIVE readiness. This
script never sends what-if requests, orders or cancellations, but it opens a
Paper broker connection, so select the client ID and maintenance context carefully.

Stock observation intake and comparison reject the entire snapshot if an
execution timestamp is later than the snapshot's local observation timestamp.
Timezone-aware instants are compared in UTC. Broker and local clocks can differ,
so a valid execution may be rejected until the discrepancy is investigated;
passing this ordering check does not establish clock accuracy, data freshness,
broker history completeness or permission to trade.
