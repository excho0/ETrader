# ETrader roadmap

This roadmap tracks production readiness and broader IBKR product support.
Milestones are ordered by dependency; dates are deliberately unset until the
work and broker-backed validation are scoped. See the live [milestones](https://github.com/excho0/ETrader/milestones)
and [issues](https://github.com/excho0/ETrader/issues) for current status.

## Current review and release gates

The [integrated application PR #102](https://github.com/excho0/ETrader/pull/102)
collects the current safety and contract work for review; it is a draft and has
not been deployed. Green CI and isolated Paper reads do not establish production
or LIVE readiness. The following gates remain open:

| Gate | Current evidence and next step |
| --- | --- |
| Runtime security | [#12](https://github.com/excho0/ETrader/issues/12): secure the running bridge and broker ports, provision credentials and verify access controls. |
| Risk and reconciliation | [#8](https://github.com/excho0/ETrader/issues/8), [#103](https://github.com/excho0/ETrader/issues/103), [#127](https://github.com/excho0/ETrader/issues/127): verify daily exposure and reconcile broker orders and fills, including historical misclassified events. |
| Contract coverage | [#18](https://github.com/excho0/ETrader/issues/18), [#23](https://github.com/excho0/ETrader/issues/23), [#109](https://github.com/excho0/ETrader/issues/109): qualify product-specific support and investigate direct combination-history availability. |
| Recovery | [#118](https://github.com/excho0/ETrader/issues/118), [#121](https://github.com/excho0/ETrader/issues/121): a local quarantine/restore drill passed; encrypted off-host backup and verified broker-backed recovery remain open. |
| LIVE review | [#9](https://github.com/excho0/ETrader/issues/9): complete operational, account-identity and Paper verification before any deliberate live enablement. |

The [repository milestones](https://github.com/excho0/ETrader/milestones) and
issue checklists are the authoritative work queues; this summary is not a
claim that any gate has passed.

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
