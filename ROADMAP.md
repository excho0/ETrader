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
| 01 — Secure foundation | Protected default `dev`, CI, image publishing, issue/PR triage, scoped-token, log redaction, bounded production container-log rotation, and Paper preflight with bridge image-revision drift detection. | Apply and verify log rotation, secure existing journal/audit records and host retention/access ([#35](https://github.com/excho0/ETrader/issues/35)); secure and migrate the running bridge and broker endpoints, coordinate client credentials, and verify a fresh protected off-host backup and rollback ([#12](https://github.com/excho0/ETrader/issues/12)). |
| 02 — Verified execution risk | Account-scoped risk observations, conservative pending-order handling, request isolation and an execution block for unverified account inputs. | Establish independently usable broker-value freshness and account-wide FX valuation ([#314](https://github.com/excho0/ETrader/issues/314), [#311](https://github.com/excho0/ETrader/issues/311)); complete durable exposure, reconciliation and failure testing ([#8](https://github.com/excho0/ETrader/issues/8)). |
| 03 — Broker contract coverage | Read-only contract discovery, generic quotes/history, option chains and venue-aligned market-rule observations; option/combo execution metadata and conservative non-stock portfolio-risk representation. | Validate each advertised product, venue, entitlement and operation; expand product-specific risk and remaining session protections ([#18](https://github.com/excho0/ETrader/issues/18), [#116](https://github.com/excho0/ETrader/issues/116), [#177](https://github.com/excho0/ETrader/issues/177)). Discovery does not imply order support. |
| 04 — Live readiness | LIVE submissions are blocked in the current `dev` safeguards. | Finish prior exits, independently review the controls, verify the live account in read-only mode, and rehearse Paper recovery before considering real orders ([#9](https://github.com/excho0/ETrader/issues/9), [#15](https://github.com/excho0/ETrader/issues/15)). |

The running bridge's recent journal contained account-related portfolio and
position records. Its local data directory and existing SQLite files have been
restricted without restarting the service; existing journal entries and other
handlers remain to be secured. A fresh encrypted local backup was restored and
checked, but the separately captured databases are not cross-database atomic,
and an off-host backup and independent key recovery remain outstanding.

Latest application artifact evidence: [#581](https://github.com/excho0/ETrader/pull/581)
merged directly to `dev`; its source revision is
`88d8f81e263119e2c83c286a9dd4c265c1c3b09d`. The follow-up test-only
[#582](https://github.com/excho0/ETrader/pull/582) is also merged to `dev` at
`cb8f79dca50e1c6e26bfa8b1ac3b3d1d45f6a1ea`. Bridge CI and CodeQL passed on
both merges; tested-image publication passed for the runtime change.
The immutable image
`ghcr.io/excho0/etrader/ib-bridge@sha256:4e8e27f582bb9bd96723cc4c78b417e50de9094a70665dd2a51a81662a0feec6`
was pulled and verified to have the matching OCI revision label and runtime
user `10001:10001`. #576 adds a candidate-identity and bind-mount access check
to deployment preflight; #578, #579 and #581 guard uncorrelated market-depth,
news-provider and news-article decoder frames; #574 hardens application file
log privacy. That #581 image has since been superseded as the deployment
candidate by #589 below; neither image has been deployed to the running bridge.

PR #589 adds a protected host-side credential bootstrap command and updates the
production runbook. Its merged revision `6c94bce91a51bde7a2ef0a2e3c5fd9fa091209df`
passed Bridge CI and CodeQL; the tested immutable image
`ghcr.io/excho0/etrader/ib-bridge@sha256:e79a2efc70e9a598cce0df5b3fb486c3a71ae1ac1685cf5f0bcb44deeb618bc6`
was pulled and verified to carry the matching OCI revision label and UID/GID
`10001:10001`. The fresh host-specific preflight against this candidate still
reports 21 blockers, including inability to access the active data mount. The
production example pins this candidate; it has not been deployed.

Earlier [#574](https://github.com/excho0/ETrader/pull/574), merged as
`e52dc9417e953ec182a7e34a7da8199022199da1`, hardens application file log
privacy. Earlier [#569](https://github.com/excho0/ETrader/pull/569), merged as
`6c2080541d592f9f0e9a57ee813d7bc23b1fc666`, rejects partial historical-news
responses after malformed decoder callbacks. Those images are superseded by #579.

Earlier [#564](https://github.com/excho0/ETrader/pull/564), merged directly to
`dev` as `8b60a8a14b6afed131bdc5b9e55f65fc19a3c366`, bounds symbol-sample
frames before SDK decoding; its prior candidate digest was
`sha256:50a9547cc009bb7b058f934a22aedc4601558f7ee289c4f2711a412a3cf52a32`.

Earlier [#560](https://github.com/excho0/ETrader/pull/560), merged directly to
`dev` as `33777d56d3384e42bf305304f1703c729ae7c45b`, rejects malformed
market-rule frames before the SDK can log raw decoder errors or return
incomplete price bands. Its immutable image was
`sha256:577707199db20497cf3ee6ba4b12404e814ff70320d403a97e7f7f93ba68548a`.

Earlier [#556](https://github.com/excho0/ETrader/pull/556), merged as
`b4771f31d810af2a0411f35842c3b073dc9459b1`, rejects non-finite price/size and
historical numeric callbacks before retaining them, and routes account-summary
reads through a request-scoped observer that preserves all managed accounts
and the complete upstream tag set. That candidate was verified at
`sha256:3ca65593b7eddccb3148a921570bb568f32198d0cfc1610d3ff14d9d01f27d1b`.

Earlier [#553](https://github.com/excho0/ETrader/pull/553) bounds each
historical frame to 5,000 bars/4 MiB, validates values before accumulation, and
rejects partial responses until reconnect without invalidating quote health.
[#554](https://github.com/excho0/ETrader/pull/554) pins that prior candidate.

Earlier [#550](https://github.com/excho0/ETrader/pull/550) makes malformed or
truncated `tickSize` callbacks fail closed without logging the raw frame;
[#551](https://github.com/excho0/ETrader/pull/551) pins that prior candidate.

Earlier [#544](https://github.com/excho0/ETrader/pull/544) bounds contract and
bond detail callbacks before `ib_async` accumulates results and fails closed
on overflow or oversized/malformed rows. [#545](https://github.com/excho0/ETrader/pull/545)
pins its prior candidate; [#547](https://github.com/excho0/ETrader/pull/547)
made delayed-market blocking, wide-spread limit requirements and live approval
explicit in both production overlays and added them to the preflight.

Earlier #535 fails quote observations closed after malformed price/size,
option-computation or tick-by-tick callbacks. #534 covers Paper what-if account
binding; #531 adds bounded open-order and account-scoped execution snapshots
for unresolved submission diagnostics without resolving the durable intent.
#532 preserves IBKR's `includeExpired` value in contract discovery responses.
#526 blocks production when orders without a usable quote are permitted; #528
adds startup invariants requiring broker read-only mode and disabling Paper,
LIVE and Paper margin what-if order paths in production. PRs #521–#524 add
non-stock symbol-search coverage and encrypted, quarantined SQLite backup
utilities. Earlier #518 and #511–#515 add additional fail-closed decoder guards;
#488 and #490 improve generic BAG and `ContractDetails` discovery. Combo
execution and product-specific derivative risk remain unsupported.

Latest read-only runtime verification on 2026-12-09 ran the current `dev`
preflight against the actual `etrader-ib-bridge` and `etrader-ib-tws`
containers with the #589 candidate
`ghcr.io/excho0/etrader/ib-bridge@sha256:e79a2efc70e9a598cce0df5b3fb486c3a71ae1ac1685cf5f0bcb44deeb618bc6`
and source revision `6c94bce91a51bde7a2ef0a2e3c5fd9fa091209df`. It reports 21
blockers. Four bridge/broker ports are published beyond loopback, both running
containers use the unbounded host journald driver, the active bridge has no
valid revision label, auth is disabled and HTTP localhost bypass is enabled,
stdio bypass/LIVE-order/Paper-margin-preview settings are missing, broker
read-only is disabled, Paper submissions and orders without a usable quote are
permitted, delayed-market blocking is disabled, wide-spread policy and live
approval are unspecified, bearer credentials fail policy, `ENV` is not `prod`,
and the candidate UID/GID `10001:10001` cannot access the active data mount.
The candidate revision label and runtime UID were independently verified; an
empty disposable mount passed the UID access probe. The active mount was only
scanned for access metadata; no ownership or permission changes were made. A
protected restore and migration are still required.

Read-only MCP calls report a connected Paper session, Paper submissions
currently enabled, one broker position and zero open orders. Broker/local
reconciliation is healthy at the observed snapshot. The connected MCP runtime
exposes generic qualification, quote, history and snapshot entrypoints, but its
product registry still supports only `stock` and `forex`; broad security-type
discovery, the source capability matrix, option-chain and combo tools are not
exposed. The checked-in Compose ports are loopback-bound and parse successfully,
but the running containers have not been recreated with that configuration.
The latest digest-verified candidate image from #589 is pinned in
`.env.production.example`; it remains undeployed. No service,
credential or broker state was changed. These checks do not establish firewall
reachability, account identity, broker-side read-only enforcement, complete
history or account-wide readiness, or LIVE readiness.

The later [#492](https://github.com/excho0/ETrader/pull/492) adds a field-level
regression guard for `ib_async.Contract`, `ComboLeg`, `DeltaNeutralContract` and
`ContractDetails`; Bridge CI passed on its `dev` push. It detects API-surface
drift that requires review but does not add contract operations or change the
published image. Test-only PRs [#541](https://github.com/excho0/ETrader/pull/541)
and [#542](https://github.com/excho0/ETrader/pull/542) also verify every
installed `ib_async.Contract` field against the discovery request/response
schemas and round-trip adapter. The running MCP catalog and deployment remain
unchanged.

The merged integration now also satisfies and closes the source-level
observation issues for option/combo metadata ([#287](https://github.com/excho0/ETrader/issues/287)),
execution/session binding ([#439](https://github.com/excho0/ETrader/issues/439)),
future execution timestamps ([#437](https://github.com/excho0/ETrader/issues/437)),
ambiguous Paper order contract identities ([#443](https://github.com/excho0/ETrader/issues/443)),
and risk open-order session binding ([#455](https://github.com/excho0/ETrader/issues/455)).
These are code and test completions, not evidence of deployment, complete
broker history or product-specific derivative risk. Issue [#116](https://github.com/excho0/ETrader/issues/116)
now records its first three observation safeguards as implemented; the
product-specific risk and execution criterion remains open.

GitHub's native delete-on-merge setting is **disabled** so merges to
intermediate PR branches cannot delete stack branches. The custom
`Delete merged dev branches` workflow handles merged PRs targeting `dev` only;
it serializes per source branch, waits for post-merge events, checks open PR
head/base usage twice, checks protection and merged SHA, and deletes with an
exact-SHA lease. There is no atomic GitHub operation combining the final
open-PR check with ref deletion, so the narrow race remains tracked in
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

- **Repository foundation is in `dev`:** protected `dev`, required CI,
  dependency and image SBOMs, tested image publication, issue
  enrichment/assignment,
  Dependabot, security defaults, stacked-PR target guidance, and image-revision
  drift checks. The latest application code revision is
  `88d8f81e263119e2c83c286a9dd4c265c1c3b09d`; the production example pins the
  separately verified #589 deployment candidate. PR #569 rejects malformed historical-news responses;
  #576 adds a candidate bind-mount access probe; #578, #579 and #581 guard
  uncorrelated decoder frames; #574 hardens private file logs;
  #564 bounds symbol-sample decoding; #560 guards
  malformed market-rule decoding; #556
  closes numeric decoder and guarded-account
  summary gaps; #553 bounds historical frames; #550 guards malformed size
  ticks; #544 bounds contract details, while #547 makes three risk guardrails
  explicit in Compose and preflight. PRs #488 and
  #490 improve generic BAG and contract-detail observations; #514, #515 and
  #518 add malformed-decoder guards; #521–#528 add subsequent updates. PR #528
  adds production startup invariants for broker read-only mode and disabled
  order paths. This candidate has not been deployed.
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
  validation. The connected MCP runtime has generic qualification, quote,
  history and snapshot tools but its adapter registry supports only stocks and
  forex; broad contract discovery, the capability matrix, option chains and
  combo tools are not yet present there. See the runtime/source audit
  in [#18](https://github.com/excho0/ETrader/issues/18), plus
  [#22](https://github.com/excho0/ETrader/issues/22) and
  [#177](https://github.com/excho0/ETrader/issues/177). Read-only option/combo
  execution metadata is implemented in `dev` ([#287](https://github.com/excho0/ETrader/issues/287));
  three observation-safety criteria for other products are complete, while
  product-specific risk remains open ([#116](https://github.com/excho0/ETrader/issues/116)).
- **Execution observation:** [#458](https://github.com/excho0/ETrader/pull/458)
  directly targets `dev`; it remains a draft pending nonempty Paper execution
  evidence and history/recovery review. Its latest bridge suite passed 1,800
  tests; the current `dev` update does not provide the missing Paper evidence.
- **Running deployment and LIVE:** [#12](https://github.com/excho0/ETrader/issues/12)
  and [#9](https://github.com/excho0/ETrader/issues/9) remain open. The latest
  host-specific preflight for the digest-pinned #581 candidate reports 21
  blockers, including candidate access failure on the active data mount and
  journald logging-driver mismatch.
  The
  active bridge remains separate from this newer candidate; a coordinated
  deployment, credential migration, protected off-host backup, account
  verification, broker-side read-only check and operational rehearsal remain
  before any LIVE order path.
