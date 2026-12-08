# ETrader roadmap

This roadmap tracks production readiness and broader IBKR product support.
Milestones are ordered by dependency; dates are deliberately unset until the
work and broker-backed validation are scoped. See the live [milestones](https://github.com/excho0/ETrader/milestones)
and [issues](https://github.com/excho0/ETrader/issues) for current status.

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
