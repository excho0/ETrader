# ETrader roadmap

This roadmap tracks production readiness and broader IBKR product support.
Milestones are ordered by dependency; dates are deliberately unset until the
work and broker-backed validation are scoped. See the live [milestones](https://github.com/excho0/ETrader/milestones)
and [issues](https://github.com/excho0/ETrader/issues) for current status.

## Readiness snapshot — 2026-12-08

This is a dated snapshot; the linked issues and milestones are the live source
of progress. **The running deployment is not ready for production or LIVE.**
Merged code and published container images do not change the running service.

| Milestone | Delivered in `dev` | Remaining exit blockers |
| --- | --- | --- |
| 01 — Secure foundation | Protected default `dev`, CI, image publishing, issue/PR triage, scoped-token, log redaction and conservative Paper preflight checks. | Secure and migrate the running bridge and broker endpoints, coordinate client credentials, and verify a fresh protected off-host backup and rollback ([#12](https://github.com/excho0/ETrader/issues/12)); secure existing sensitive log records and retention ([#35](https://github.com/excho0/ETrader/issues/35)). |
| 02 — Verified execution risk | Account-scoped risk observations, conservative pending-order handling, request isolation and an execution block for unverified account inputs. | Establish independently usable broker-value freshness and account-wide FX valuation ([#314](https://github.com/excho0/ETrader/issues/314), [#311](https://github.com/excho0/ETrader/issues/311)); complete durable exposure, reconciliation and failure testing ([#8](https://github.com/excho0/ETrader/issues/8)). |
| 03 — Broker contract coverage | Read-only contract discovery, generic quotes/history, option chains and venue-aligned market-rule observations. | Validate each advertised product, venue, entitlement and operation; expand product-specific risk and remaining session protections ([#18](https://github.com/excho0/ETrader/issues/18), [#177](https://github.com/excho0/ETrader/issues/177)). Discovery does not imply order support. |
| 04 — Live readiness | LIVE submissions are blocked in the current `dev` safeguards. | Finish prior exits, independently review the controls, verify the live account in read-only mode, and rehearse Paper recovery before considering real orders ([#9](https://github.com/excho0/ETrader/issues/9), [#15](https://github.com/excho0/ETrader/issues/15)). |

The running bridge's recent journal contained account-related portfolio and
position records. Its local data directory and existing SQLite files have been
restricted without restarting the service; existing journal entries and other
handlers remain to be secured. A fresh encrypted local backup was restored and
checked, but the separately captured databases are not cross-database atomic,
and an off-host backup and independent key recovery remain outstanding.

Automatic deletion of merged source branches is **disabled**: an observed GitHub
retargeting behavior and the race between a dependency check and deletion can
break stacked pull requests. Safe cleanup remains tracked in
[#377](https://github.com/excho0/ETrader/issues/377). The combined integration
view [#281](https://github.com/excho0/ETrader/pull/281) is a draft with overlapping
work; reconcile the stack before merging it or its component PRs.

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

## Work currently in review

The following pull requests contain proposed work; they are not evidence that
changes are merged, deployed, or verified in the running environment. Follow
linked base branches and checks in GitHub for the current review order.

- **Foundation and GitHub automation:** [security and CI foundation #210](https://github.com/excho0/ETrader/pull/210),
  [deployment hardening #211](https://github.com/excho0/ETrader/pull/211),
  [public health #238](https://github.com/excho0/ETrader/pull/238),
  [authentication consistency #239](https://github.com/excho0/ETrader/pull/239), and
  [log privacy #240](https://github.com/excho0/ETrader/pull/240).
  The dev-only merged-branch cleanup is proposed in #210; it becomes active only
  after the relevant workflow reaches the default branch.
- **Paper risk and reconciliation:** the review chain beginning with
  [core risk #214](https://github.com/excho0/ETrader/pull/214) covers guarded
  submission, approvals, market data, exposure, portfolio observations and
  [reconciliation reporting #222](https://github.com/excho0/ETrader/pull/222).
  Daily exposure, independent broker reconciliation and external-client activity
  remain open under [#8](https://github.com/excho0/ETrader/issues/8) and
  [#103](https://github.com/excho0/ETrader/issues/103).
- **Contract observations:** the review chain beginning with
  [contract discovery #225](https://github.com/excho0/ETrader/pull/225) includes
  quotes, historical data, option chains, portfolios and
  [contract P&L #242](https://github.com/excho0/ETrader/pull/242). Broker-backed
  tests so far cover selected Paper cases only; they do not establish support or
  entitlements for every product or authorize derivative execution.
- **LIVE:** [operations and readiness #9](https://github.com/excho0/ETrader/issues/9)
  and [running deployment #12](https://github.com/excho0/ETrader/issues/12) remain
  open. The currently running configuration must be secured and independently
  validated; live order submission is not ready.
