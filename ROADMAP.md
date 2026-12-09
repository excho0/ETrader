# ETrader roadmap

ETrader is a self-hosted Interactive Brokers bridge with REST and MCP interfaces. This roadmap separates source-code delivery from broker verification and deployment. A merged PR, passing CI, or published image does not establish that the running service is ready to trade.

## Current readiness — 2026-12-09

> **Production and LIVE trading are not ready.** The running bridge is restarting and its effective settings are not production-safe. Keep real orders disabled.

The latest application-code revision is [`fd50137`](https://github.com/excho0/ETrader/commit/fd50137e7109ba68bbff33b21afc62fcd512a9f3); the current `dev` tip also includes this documentation-only roadmap refresh. The protected production Compose model resolves successfully to the Paper-only, read-only candidate image [`ghcr.io/excho0/etrader/ib-bridge@sha256:bc3476a9ad52d3e8d5511071d7fa8fa8c9aa999672d5d93b98b828475c841ee7`](https://github.com/excho0/ETrader/pkgs/container/etrader%2Fib-bridge), revision `6471136c1fa9814d80137e371ca38af4d40ab576`. It has **not** replaced the running container.

The `dev` preflight found **16 blockers**. A pending improvement in [#598](https://github.com/excho0/ETrader/pull/598) adds explicit restart-loop and active data-mount access checks; its read-only run against the current containers found **18 blockers**, including both checks, unbounded journald logging, unsafe or missing auth and risk settings, an unknown running image revision, and the non-production environment. This preflight did not write to the data mount or contact the broker. Sanitized runtime findings are tracked in [issue #12](https://github.com/excho0/ETrader/issues/12).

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
- [#598](https://github.com/excho0/ETrader/pull/598) — detect bridge restart loops and verify candidate-UID access to both the staged data directory and active bind mount. Local preflight tests pass; GitHub CI is running.

Do not create a Paper trade solely to satisfy either review gate. The connected runtime must be migrated and checked separately from these source changes.

## Repository operations

`dev` is the default and protected branch. GitHub's delete-branch-on-merge setting is enabled; merged PR branches are removed automatically. Repository workflows provide CI, security analysis, issue enrichment, and assignment. Check current branch and PR state on [GitHub](https://github.com/excho0/ETrader).

## Operating rule

Keep submission and LIVE controls disabled until the relevant milestone exit criteria have evidence. A healthy connection, complete contract discovery, or passing CI is not by itself authorization to trade.
