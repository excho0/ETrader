# ETrader roadmap

ETrader is a self-hosted Interactive Brokers bridge with REST and MCP interfaces. This roadmap separates source-code delivery from broker verification and deployment. A merged PR, passing CI, or published image does not establish that the running service is ready to trade.

## Current readiness — 2026-12-10

> **Production and LIVE trading are not ready.** The running bridge is restarting and its effective settings are not production-safe. Keep real orders disabled.

The latest CI-published candidate is [`ghcr.io/excho0/etrader/ib-bridge@sha256:4f7be8ebcd20556b30d315f1142a731bf84a1ba3b5b94d294b262ec009c4c4ec`](https://github.com/excho0/ETrader/pkgs/container/etrader%2Fib-bridge), with OCI revision [`0d0755b`](https://github.com/excho0/ETrader/commit/0d0755bc7885083ab85b8c9b07317e17026bda08) and numeric UID/GID `10001:10001`. It uses the CI-verified Python 3.13 base image. The exact digest was pulled and its image ID, `10001:10001` user, and revision label were checked locally. It includes the 18-security-type read-model coverage from #613, correlated account-summary portfolio risk from #614, #625 handling of IBKR aggregate account-summary rows, #627's pinned request-scoped decoder guard inventory, #630's live Paper FX quote for cross-currency cash sizing, #632's live Paper FX quote for advisory stock portfolio risk valuation, #634's live Paper FX evidence in advisory execution guardrails, #636's live-FX estimates for visible cross-currency pending stock orders, and #638's quote-age/session checks before the first order effect. Aggregate-row handling does not prove broker-value freshness or summary completeness, and none of these quotes or estimates authorize orders. The candidate also contains the previously merged Paper `what-if`, execution observations, startup guards, #617 broker read-only preflight safeguards, and redacted Paper FX-probe diagnostics from #623. It has **not** replaced the running container.

A fresh read-only preflight of the live containers against this exact candidate on 2026-12-10 found **19 blockers**. A metadata-only follow-up at 19:05 UTC found the bridge still restarting with exit code 1 (1,379 restarts observed); its running image has no OCI revision label. TWS was running with zero restarts on image digest `sha256:320179192f78d259d16385a2d84d67581cd05428051b0a4805be10c3a75a6675`, version `10.37`, revision `e959e7a60602057ece95729458dc91b712a4e656`. The active data mount is mode `0700` and owned by host UID:GID `1000:100`, so the candidate UID:GID `10001:10001` cannot access it. The other findings cover unsafe Docker logging, broker-side read-only disabled, unknown running image revision, unsafe or missing auth and risk settings, invalid tokens, non-production ENV, and candidate mount access. PR [#617](https://github.com/excho0/ETrader/pull/617) now forces the correct read-only environment setting for both TWS and Gateway and makes preflight fail closed when it is absent or wrong. That configuration change has not been applied to the running broker. The candidate mount-access check used an isolated disposable container and did not write to the data mount or place orders. A metadata-only host audit found 3.9 GB of persistent journald data with no explicit `SystemMaxUse`, `SystemKeepFree`, `SystemMaxFiles`, or `MaxRetentionSec` in the effective configuration; journal records were not read or changed. Sanitized findings and the latest blocker list are tracked in [issue #12](https://github.com/excho0/ETrader/issues/12); restart and mount checks were added in [#598](https://github.com/excho0/ETrader/pull/598).

PR [#648](https://github.com/excho0/ETrader/pull/648) pins the production Compose TWS service to the verified upstream stable-channel digest `ghcr.io/gnzsnz/tws-rdesktop@sha256:89fc20cacfe7bbac3931cfaab54d9962b79502bf5f10e23f0e0a7a0a6ceb3dc9`. Cosign verification succeeded for the upstream scheduled `publish.yml` workflow on `master`; image provenance source revision `88b149d7e86bca4fcd4c75aaa46af602154504b7` matches upstream release `v10.50.1j-stable`, and the OCI version label is `10.50`. This is desired Compose state only; the running TWS container has not been recreated or asked to sign in. Apply the image update only during the approved Paper maintenance window after the protected backup and rollback gates are satisfied, then verify the broker is read-only and the selected Paper account and order state are correct.

A read-only Paper quote probe against this candidate received both live sides for direct USD→ILS on 2026-12-10. The inverse ILS/USD attempt returned the safe category `contract_unavailable`: qualification did not yield exactly one contract. This does not establish whether that pair is unsupported or unavailable to this Paper session. These observations do not validate FX conversion for risk, account-wide cash coverage, or execution safety. Cross-currency controls remain blocked under [#344](https://github.com/excho0/ETrader/issues/344) and [#311](https://github.com/excho0/ETrader/issues/311). Neither probe submitted or canceled an order.

Redacted, read-only Paper probes against this candidate found 193 aggregate `$LEDGER:ALL` rows and no directly selected-account rows. A fresh selected-account versus aggregate comparison matched three rows each for `CashBalance`, `TotalCashBalance`, and `ExchangeRate`, but no readiness marker was observed and the aggregate remains unattributed. The separate ledger-only versus full account-update comparison also matched counts for those tags but produced no readiness marker. These same-broker observations do not prove currency completeness, account ownership, broker-value freshness, or independent corroboration; execution authorization remains false. Details and remaining requirements are tracked in [#311](https://github.com/excho0/ETrader/issues/311), [#314](https://github.com/excho0/ETrader/issues/314), and [#347](https://github.com/excho0/ETrader/issues/347). The probes canceled their subscriptions and disconnected without sending or canceling orders.

PR #458 is merged. Its separate Paper execution observer returned an empty seven-day UTC snapshot (`requested_since` present, not truncated) and explicitly reports incomplete history and no trading authorization. This does not establish nonempty-history parsing or completeness/recovery; continue tracking that evidence in [issue #8](https://github.com/excho0/ETrader/issues/8). No Paper trades were created to produce evidence.

A fresh SQLite online-backup snapshot was staged locally and passed integrity and candidate-UID access checks. It is not an off-host backup. No cloud backup target is configured, and no maintenance window has been approved. Do not migrate or restart the broker service until a protected off-host backup, restore procedure, and maintenance window are in place.

## Milestones

Milestones are dependency-ordered. Their live state is tracked on GitHub: [04 — Live readiness](https://github.com/excho0/ETrader/milestone/1), [01 — Secure foundation](https://github.com/excho0/ETrader/milestone/2), [02 — Verified execution risk](https://github.com/excho0/ETrader/milestone/3), and [03 — Broker contract coverage](https://github.com/excho0/ETrader/milestone/4).

### 01 — Secure foundation

**Delivered in source:** protected `dev`, required CI, image publishing, issue enrichment and assignment, dependency updates, production configuration, and deployment preflight.

**Exit criteria:** migrate the running bridge and broker endpoints to authenticated, loopback-bound configuration; validate bounded logs and journal access/retention; coordinate client-token migration; verify an encrypted off-host backup and restore; and rehearse rollback. Track the host migration in [#12](https://github.com/excho0/ETrader/issues/12) and journal handling in [#35](https://github.com/excho0/ETrader/issues/35).

### 02 — Verified execution risk

**Delivered in source:** account-scoped observations, conservative pending-order handling, request isolation, approval controls, and fail-closed submission gates for unverified account inputs.

The stock portfolio-risk snapshot matches position and broker portfolio rows by account, qualified contract, security type, currency, and quantity; it converts broker market value before calculating concentration. A missing average cost no longer blocks a usable market value (#608). The snapshot remains arithmetic evidence only: broker freshness, shared FX-rate validity, account-wide FX exposure, and Paper-account verification are not established, so it cannot authorize orders ([#1](https://github.com/excho0/ETrader/issues/1), [#344](https://github.com/excho0/ETrader/issues/344), [#311](https://github.com/excho0/ETrader/issues/311)).

**Exit criteria:** independently verify broker-value freshness and account-wide FX exposure; complete durable exposure accounting, reconciliation, concurrency, partial-fill, restart, and failure-path reviews. Until then, Paper order submission remains blocked. Track [#8](https://github.com/excho0/ETrader/issues/8), [#311](https://github.com/excho0/ETrader/issues/311), and [#314](https://github.com/excho0/ETrader/issues/314). Pair-aware OCA estimates exist, but OCA sending remains blocked pending verified pair risk, approval, and recovery controls ([#319](https://github.com/excho0/ETrader/issues/319)).

### 03 — Broker contract coverage

**Delivered in source:** the capability matrix covers all 18 contract security types exposed by the locked `ib_async` 2.1.0 `Contract.create` factory, with a CI inventory guard for contract and `ContractDetails` fields. Source paths include generic discovery, quotes, history, portfolio and open-order observations, option-chain discovery, market-rule/venue observations, and explicit combo observations. Unknown security types receive a conditional generic read fallback only.

**Delivered in source:** PR #585 adds an opt-in, production-disabled Paper margin `what-if` path gated by the uniquely qualified contract’s broker-advertised order types and venues. An operator-supervised Paper preview on one AAPL stock contract returned margin and commission fields with both executable-order switches off. This validates the preview transport for that stock only; it does not validate every contract type.

**Exit criteria:** verify advertised operations against each contract, venue, entitlement, and data mode; implement and validate product-aware risk and Paper execution separately. Contract discovery or a quote does not mean a product is safe to value or trade. See [#18](https://github.com/excho0/ETrader/issues/18), [#22](https://github.com/excho0/ETrader/issues/22), [#23](https://github.com/excho0/ETrader/issues/23), and [#24](https://github.com/excho0/ETrader/issues/24).

### 04 — Live readiness

**Exit criteria:** complete the earlier milestones; review side-effecting paths independently; verify the intended live account in read-only mode; and rehearse Paper restart and recovery. Enabling real orders is a separate, deliberate step. Track [#9](https://github.com/excho0/ETrader/issues/9) and [#15](https://github.com/excho0/ETrader/issues/15).

## Work currently in review

No source PR is currently open. The latest production safety change merged as [#617](https://github.com/excho0/ETrader/pull/617); review current PR state on [GitHub](https://github.com/excho0/ETrader/pulls).

[#585](https://github.com/excho0/ETrader/pull/585), [#613](https://github.com/excho0/ETrader/pull/613), [#614](https://github.com/excho0/ETrader/pull/614), [#615](https://github.com/excho0/ETrader/pull/615), and [#617](https://github.com/excho0/ETrader/pull/617) are merged. The supervised Paper what-if preview did not create an executable order. Do not create a Paper trade solely to satisfy a review gate. The connected runtime must be migrated and checked separately from these source changes.

## Repository operations

`dev` is the default and protected branch. GitHub's repository-wide delete-branch-on-merge setting is disabled. A separate workflow removes eligible source branches only after merged PRs targeting `dev`, while preserving branches used by open PRs; the remaining narrow race is tracked in [issue #377](https://github.com/excho0/ETrader/issues/377). Repository workflows provide CI, security analysis, issue enrichment, and assignment. Check current branch and PR state on [GitHub](https://github.com/excho0/ETrader).

## Operating rule

Keep submission and LIVE controls disabled until the relevant milestone exit criteria have evidence. A healthy connection, complete contract discovery, or passing CI is not by itself authorization to trade.
