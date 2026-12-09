# ETrader roadmap

ETrader is a self-hosted Interactive Brokers bridge with REST and MCP interfaces. This roadmap separates source-code delivery from broker verification and deployment. A merged PR, passing CI, or published image does not establish that the running service is ready to trade.

## Current readiness — 2026-12-10

> **Production and LIVE trading are not ready.** The running bridge is restarting and its effective settings are not production-safe. Keep real orders disabled.

The latest CI-published bridge image contains the runtime source from [`9136a6a`](https://github.com/excho0/ETrader/commit/9136a6a9e3691f76eee3e108d5519aafb38f9db0), including host-side preflight checks for restart loops and active data-mount access. Later `dev` changes affect only the roadmap, Compose defaults, and documentation. The candidate image is [`ghcr.io/excho0/etrader/ib-bridge@sha256:d36c8edce938d7db1cb4699200722b4948bc9156ff74eef5d6b3ac336ff39516`](https://github.com/excho0/ETrader/pkgs/container/etrader%2Fib-bridge), with OCI revision `9136a6a9e3691f76eee3e108d5519aafb38f9db0` and numeric UID/GID `10001:10001`. I pulled it locally and verified the digest, revision label, and user. It has **not** replaced the running container.

The read-only preflight of the live containers against this candidate was rerun on 2026-12-10 and found **18 blockers**. The bridge is still restarting; the active data mount is mode `0700` and owned by host UID/GID `1000:100`, so the candidate UID/GID `10001:10001` cannot access it. Other blockers include unbounded journald logging, unsafe or missing auth and risk settings, an unknown running image revision, and the non-production environment. The probe did not write to the data mount or contact the broker. Sanitized findings are tracked in [issue #12](https://github.com/excho0/ETrader/issues/12); the restart and mount checks were added in [#598](https://github.com/excho0/ETrader/pull/598).

A fresh SQLite online-backup snapshot was staged locally and passed integrity and candidate-UID access checks. It is not an off-host backup. No cloud backup target is configured, and no maintenance window has been approved. Do not migrate or restart the broker service until a protected off-host backup, restore procedure, and maintenance window are in place.

## Milestones

Milestones are dependency-ordered. Their live state is tracked on GitHub: [04 — Live readiness](https://github.com/excho0/ETrader/milestone/1), [01 — Secure foundation](https://github.com/excho0/ETrader/milestone/2), [02 — Verified execution risk](https://github.com/excho0/ETrader/milestone/3), and [03 — Broker contract coverage](https://github.com/excho0/ETrader/milestone/4).

### 01 — Secure foundation

**Delivered in source:** protected `dev`, required CI, image publishing, issue enrichment and assignment, dependency updates, production configuration, and deployment preflight.

**Exit criteria:** migrate the running bridge and broker endpoints to authenticated, loopback-bound configuration; validate bounded logs and journal access/retention; coordinate client-token migration; verify an encrypted off-host backup and restore; and rehearse rollback. Track the host migration in [#12](https://github.com/excho0/ETrader/issues/12) and journal handling in [#35](https://github.com/excho0/ETrader/issues/35).

### 02 — Verified execution risk

**Delivered in source:** account-scoped observations, conservative pending-order handling, request isolation, approval controls, and fail-closed submission gates for unverified account inputs.

**Exit criteria:** independently verify broker-value freshness and account-wide FX exposure; complete durable exposure accounting, reconciliation, concurrency, partial-fill, restart, and failure-path reviews. Until then, Paper order submission remains blocked. Track [#8](https://github.com/excho0/ETrader/issues/8), [#311](https://github.com/excho0/ETrader/issues/311), and [#314](https://github.com/excho0/ETrader/issues/314). Pair-aware OCA estimates exist, but OCA sending remains blocked pending verified pair risk, approval, and recovery controls ([#319](https://github.com/excho0/ETrader/issues/319)).

### 03 — Broker contract coverage

**Delivered in source:** the capability matrix covers all 18 contract security types exposed by the locked `ib_async` 2.1.0 `Contract.create` factory, with a CI inventory guard for contract and `ContractDetails` fields. Source paths include generic discovery, quotes, history, portfolio and open-order observations, option-chain discovery, market-rule/venue observations, and explicit combo observations. Unknown security types receive a conditional generic read fallback only.

**Exit criteria:** verify advertised operations against each contract, venue, entitlement, and data mode; implement and validate product-aware risk and Paper execution separately. Contract discovery or a quote does not mean a product is safe to value or trade. See [#18](https://github.com/excho0/ETrader/issues/18), [#22](https://github.com/excho0/ETrader/issues/22), [#23](https://github.com/excho0/ETrader/issues/23), and [#24](https://github.com/excho0/ETrader/issues/24).

### 04 — Live readiness

**Exit criteria:** complete the earlier milestones; review side-effecting paths independently; verify the intended live account in read-only mode; and rehearse Paper restart and recovery. Enabling real orders is a separate, deliberate step. Track [#9](https://github.com/excho0/ETrader/issues/9) and [#15](https://github.com/excho0/ETrader/issues/15).

## Work currently in review

- [#458](https://github.com/excho0/ETrader/pull/458) — bounded read-only execution observations on a separate connection. Draft; all current CI checks pass. It still needs a nonempty Paper observation and completeness/recovery review.
- [#585](https://github.com/excho0/ETrader/pull/585) — opt-in Paper margin what-if for uniquely qualified, broker-supported contracts. Draft; all current CI checks pass. It still needs an operator-supervised Paper broker check. It is not product risk or order authorization.

Do not create a Paper trade solely to satisfy either review gate. The connected runtime must be migrated and checked separately from these source changes.

## Repository operations

`dev` is the default and protected branch. GitHub's repository-wide delete-branch-on-merge setting is disabled. A separate workflow removes eligible source branches only after merged PRs targeting `dev`, while preserving branches used by open PRs; the remaining narrow race is tracked in [issue #377](https://github.com/excho0/ETrader/issues/377). Repository workflows provide CI, security analysis, issue enrichment, and assignment. Check current branch and PR state on [GitHub](https://github.com/excho0/ETrader).

## Operating rule

Keep submission and LIVE controls disabled until the relevant milestone exit criteria have evidence. A healthy connection, complete contract discovery, or passing CI is not by itself authorization to trade.
