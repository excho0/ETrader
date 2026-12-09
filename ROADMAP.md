# ETrader roadmap

This roadmap tracks production readiness and broader IBKR product support.
Milestones are ordered by dependency; dates are deliberately unset until the
work and broker-backed validation are scoped. See the live [milestones](https://github.com/excho0/ETrader/milestones)
and [issues](https://github.com/excho0/ETrader/issues) for current status.

## Readiness snapshot — 2026-12-09

This is a dated snapshot; the linked issues and milestones are the live source
of progress. **The running deployment is not ready for production or LIVE.**
Merged code and published container images do not change the running service.

| Milestone | Delivered in `dev` | Remaining exit blockers |
| --- | --- | --- |
| 01 — Secure foundation | Protected default `dev`, CI, image publishing, issue/PR triage, scoped-token, log redaction, and Paper preflight with bridge image-revision drift detection. | Secure and migrate the running bridge and broker endpoints, coordinate client credentials, and verify a fresh protected off-host backup and rollback ([#12](https://github.com/excho0/ETrader/issues/12)); secure existing sensitive log records and retention ([#35](https://github.com/excho0/ETrader/issues/35)). |
| 02 — Verified execution risk | Account-scoped risk observations, conservative pending-order handling, request isolation and an execution block for unverified account inputs. | Establish independently usable broker-value freshness and account-wide FX valuation ([#314](https://github.com/excho0/ETrader/issues/314), [#311](https://github.com/excho0/ETrader/issues/311)); complete durable exposure, reconciliation and failure testing ([#8](https://github.com/excho0/ETrader/issues/8)). |
| 03 — Broker contract coverage | Read-only contract discovery, generic quotes/history, option chains and venue-aligned market-rule observations. | Validate each advertised product, venue, entitlement and operation; expand product-specific risk and remaining session protections ([#18](https://github.com/excho0/ETrader/issues/18), [#177](https://github.com/excho0/ETrader/issues/177)). Discovery does not imply order support. |
| 04 — Live readiness | LIVE submissions are blocked in the current `dev` safeguards. | Finish prior exits, independently review the controls, verify the live account in read-only mode, and rehearse Paper recovery before considering real orders ([#9](https://github.com/excho0/ETrader/issues/9), [#15](https://github.com/excho0/ETrader/issues/15)). |

The running bridge's recent journal contained account-related portfolio and
position records. Its local data directory and existing SQLite files have been
restricted without restarting the service; existing journal entries and other
handlers remain to be secured. A fresh encrypted local backup was restored and
checked, but the separately captured databases are not cross-database atomic,
and an off-host backup and independent key recovery remain outstanding.

Latest release evidence: [#518](https://github.com/excho0/ETrader/pull/518)
merged directly to `dev` as `2f69915e0bf33e0a0db587fe9dd9be881fa80215`.
Bridge CI passed with 1,695 tests; CodeQL, post-merge checks and the tested-image
publication workflow passed. The immutable image
`ghcr.io/excho0/etrader/ib-bridge@sha256:e27c162d25c0a4b7dbc17b47d6e4b8f2536dc35d18ce1cb24a19f00cba45a204`
was pulled and inspected; its OCI source-revision label matches that commit and
its runtime user is `10001:10001`. The CI release smoke ran in an isolated
container without network access. PR #518 rejects malformed account-summary and
account-update callbacks before `ib_async` can log their raw values. Earlier
[#514](https://github.com/excho0/ETrader/pull/514) and
[#515](https://github.com/excho0/ETrader/pull/515) add fail-closed handling for
malformed option-chain and P&L decoder callbacks. Earlier
[#490](https://github.com/excho0/ETrader/pull/490) and
[#488](https://github.com/excho0/ETrader/pull/488) improved generic
`ContractDetails` and BAG discovery. These releases do not add combo execution
or product-specific risk support. The revision label is self-reported metadata;
the digest identifies the immutable artifact.

A fresh read-only preflight with the current `dev` checker inspected both
running bridge and broker containers and still reports 14 blockers: bridge,
TWS desktop and API ports are published beyond loopback; the running bridge
image lacks valid source revision metadata; authentication and bypass settings
are unsafe or unavailable; broker read-only is off; order settings are unsafe
or unavailable; credentials fail conservative validation; and `ENV` is not
explicitly `prod`. No service was changed or restarted. These checks do not
establish firewall reachability, account identity, broker-side read-only
enforcement, complete reconciliation or LIVE readiness.

The later [#492](https://github.com/excho0/ETrader/pull/492) adds a field-level
regression guard for `ib_async.Contract`, `ComboLeg`, `DeltaNeutralContract` and
`ContractDetails`; Bridge CI passed on its `dev` push. It detects API-surface
drift that requires review but does not add contract operations or change the
published image. The running MCP catalog and deployment remain unchanged.

GitHub's native delete-on-merge setting remains **disabled** because many open
PRs are stacked on one another. The custom `Delete merged dev branches`
workflow removes the source branch only after a PR targeting `dev` is merged;
PR #515's branch was deleted successfully. Non-default-base stacked PRs are
retained. The cleanup race and dependency checks remain tracked in
[#377](https://github.com/excho0/ETrader/issues/377). The combined integration
review [#281](https://github.com/excho0/ETrader/pull/281) has been merged. The
PR template and triage workflow direct normal work to `dev` and flag
non-default targets so stacked PRs include their parent and merge order.

## 01 — Secure foundation

Secure the running bridge, broker API and desktop access; require authentication
and establish repeatable CI, repository automation, backups and rollback.
Relevant work: [security defaults #2](https://github.com/excho0/ETrader/issues/2),
[CI #4](https://github.com/excho0/ETrader/issues/4),
[running deployment #12](https://github.com/excho0/ETrader/issues/12) and
[automation #26](https://github.com/excho0/ETrader/issues/26).

**Exit:** unauthorized execution is denied, exposure is restricted, builds and
checks are repeatable, and recovery is tested.

## 02 — Verified execution risk

Use broker valuations and consistent currencies, scope exposure to an account
and qualified contract, and build durable daily exposure accounting and guarded
order modifications. Relevant work: [valuation #1](https://github.com/excho0/ETrader/issues/1),
[guardrails #3](https://github.com/excho0/ETrader/issues/3),
[daily exposure #8](https://github.com/excho0/ETrader/issues/8),
[modifications #10](https://github.com/excho0/ETrader/issues/10) and
[account scoping #14](https://github.com/excho0/ETrader/issues/14).

**Exit:** paper tests cover normal and failure paths, concurrency, partial fills,
restarts, reconciliation and missing data. Live execution remains blocked until
the full live-readiness review is complete.

## 03 — Broker contract coverage

Expand discovery, quotes, historical data, positions, risk and execution as
separate capabilities. Cover product-specific expiry, multiplier, price, lot,
venue and entitlement rules. See [contract coverage #18](https://github.com/excho0/ETrader/issues/18),
[other product types #22](https://github.com/excho0/ETrader/issues/22),
[combinations #23](https://github.com/excho0/ETrader/issues/23) and
[derivatives #24](https://github.com/excho0/ETrader/issues/24).

**Exit:** each advertised capability has product-specific tests, correct failure
behavior, and broker-backed paper verification. API availability and IBKR account
permissions can differ by instrument; unsupported actions must be explicit.

## 04 — Live readiness

Verify account and session identity on every side-effecting path, validate
read-only live connectivity, and rehearse operational response. See
[session identity #15](https://github.com/excho0/ETrader/issues/15) and
[operations #9](https://github.com/excho0/ETrader/issues/9).

**Exit:** the earlier milestones' relevant blockers are resolved and reviewed;
the operator independently verifies the live account and performs the
read-only and paper checks. Enabling real orders is a separate deliberate step.

## Current implementation status (snapshot: 2026-12-09)

Use the live [milestones](https://github.com/excho0/ETrader/milestones),
[issues](https://github.com/excho0/ETrader/issues) and [open PRs](https://github.com/excho0/ETrader/pulls)
for current assignments and review state. A change merged to `dev` is not proof
that it is running in production.

- **Repository foundation is in `dev`:** protected `dev`, required CI, dependency
  and image SBOMs, tested image publication, issue enrichment/assignment,
  Dependabot, security defaults, stacked-PR target guidance, and image-revision
  drift checks. `dev` commit `2f69915e0bf33e0a0db587fe9dd9be881fa80215` passed
  PR and push CI and published the immutable image digest above. PRs #488 and
  #490 improve generic BAG and contract-detail observations; #514, #515 and #518 add
  fail-closed guards for malformed decoder callbacks. This candidate has not
  been deployed.
- **Risk and account readiness remain gated:** account values and account-wide
  FX exposure are not independently verified by the connected runtime; the
  execution safeguard in `dev` blocks submissions when those inputs are
  unverified. Track valuation and FX evidence in [#311](https://github.com/excho0/ETrader/issues/311)
  and [#314](https://github.com/excho0/ETrader/issues/314), with durable risk
  and reconciliation work under [#8](https://github.com/excho0/ETrader/issues/8).
- **Contract support is capability-specific:** `dev` inventories 18 `ib_async`
  contract types, guards their contract-field inventory in [#492](https://github.com/excho0/ETrader/pull/492),
  and has guarded generic discovery/observation fallbacks, but
  broker entitlements and product-specific order/risk behavior still need
  validation. The currently connected MCP catalog exposes only the stock/forex
  instrument wrappers; the `dev` discovery, generic observation and capability
  matrix tools are not yet present in that runtime. See the runtime/source audit
  in [#18](https://github.com/excho0/ETrader/issues/18), plus
  [#22](https://github.com/excho0/ETrader/issues/22) and
  [#177](https://github.com/excho0/ETrader/issues/177).
- **Execution observation:** [#458](https://github.com/excho0/ETrader/pull/458)
  is the only open PR directly targeting `dev`; it remains a draft pending
  review of its isolated-client behavior and nonempty Paper execution evidence.
- **Running deployment and LIVE:** [#12](https://github.com/excho0/ETrader/issues/12)
  and [#9](https://github.com/excho0/ETrader/issues/9) remain open. The fresh
  read-only preflight against both running containers reports 14 blockers. The
  active bridge remains separate from this newer candidate; a coordinated
  deployment, credential migration, protected off-host backup, account
  verification, broker-side read-only check and operational rehearsal remain
  before any LIVE order path.
