# Production readiness and broker connection runbook

ETrader remains under active development. A healthy connection does not
establish that the trading controls are correct. **LIVE order submission stays
disabled** until the open execution-risk and deployment-security issues are
resolved, the changes are reviewed, and the checks below have been completed.
Never assume a Paper account's balances or positions describe a live account.

For the current Paper installation, use the staged
[Paper hardening migration](paper-security-migration.md) and verify every
runtime gate.

## Bridge-only rollout — 2026-12-29 (Asia/Jerusalem)

The operator approved recreation of `ib-bridge` only. The running bridge
reports source `34fd3be91b9849b132c3b21ee24512401c3f092f` and pinned image
`ghcr.io/excho0/etrader/ib-bridge@sha256:7d2eeef8d51980cdb381d9f842260d55ac32c50adfd20df635a0bbfe97d012a2`.
Image provenance and the privileged post-rollout preflight were verified.
The preflight reported zero blockers. TWS retained its original start time.

Authenticated health reported Paper connected with one managed account.
Reconciliation observed one position and zero open orders, but remained
incomplete. The local lifecycle comparison reported 49 active rows without
complete scoped identity. This is a row count, not a count of verified
outstanding broker orders. Historical records must not be closed based on
absence from this snapshot. Account identity, broker value freshness and
account-wide FX completeness still require independent verification.
No orders or cancellations were sent. LIVE remains disabled.

See [#103](https://github.com/excho0/ETrader/issues/103) and
[#9](https://github.com/excho0/ETrader/issues/9).

## Bridge-only rollout — 2026-12-28 (Asia/Jerusalem)

The operator approved recreation of `ib-bridge` only. The running bridge now
uses source `f39f8ab49bedd1042a878cd8f726b0b749728bcc` and image
`ghcr.io/excho0/etrader/ib-bridge@sha256:a4ce8542581304b2586829cfca57de390bb735ff0f33bba72f86e9b7606d88be`.
The image provenance was verified. The privileged post-recreate preflight
reported zero blockers. TWS retained its original start time.

Authenticated health reported a connected Paper session with one managed
account. Reconciliation reported one visible position, zero visible open
orders, and `reconciliation_complete=false`. The portfolio snapshot reported
arithmetic valuation completeness with `broker_value_freshness_verified=false`.
That arithmetic result does not establish broker freshness or account-wide
FX coverage. Paper and LIVE submission remain disabled and daily exposure
accounting is unavailable. No orders or cancellations were sent.

Independent account verification, full reconciliation, FX and freshness
evidence, and the separate supervised TWS candidate remain outstanding.
See [#12](https://github.com/excho0/ETrader/issues/12) and
[#9](https://github.com/excho0/ETrader/issues/9).

## Earlier runtime and rollout status — 2026-12-26 (Asia/Jerusalem)

Authenticated bridge health reports a connected Paper session on source
revision `635fdef21a25c64d02d5d7b3ae69895d52579cc1`. This runtime revision is
older than current `dev` at
[`f39f8ab49bedd1042a878cd8f726b0b749728bcc`](https://github.com/excho0/ETrader/commit/f39f8ab49bedd1042a878cd8f726b0b749728bcc).
A read-only SPY quote succeeded after the broker session reconnected, but it
contained delayed close data only, with no bid/ask. The request-scoped
portfolio risk snapshot returned one visible position but did not verify broker
value freshness or complete valuation. Its warnings report unavailable broker
valuation and FX observations. Reconciliation and order safety remain
unverified.

PR [#961](https://github.com/excho0/ETrader/pull/961) fixed the legacy
`ib_async` market-data registry lookup. PR [#963](https://github.com/excho0/ETrader/pull/963)
added a non-authorizing legged price estimate for combination fill subsets.
Both are merged. The latest `dev` candidate is source revision
`f39f8ab49bedd1042a878cd8f726b0b749728bcc`, with published image
`ghcr.io/excho0/etrader/ib-bridge@sha256:a4ce8542581304b2586829cfca57de390bb735ff0f33bba72f86e9b7606d88be`.
The digest and source revision were verified against GitHub provenance.
The new candidate still requires a fresh host preflight before deployment. An earlier rootless deployment preflight reported zero
candidate image/data blockers and zero loaded-systemd blockers. It found one
current-runtime blocker because the active bridge revision differs, and one
deployment blocker because the protected Production Compose model could not
be resolved without privileged access. The candidate was not started and no
host configuration was changed.

The active policy confirms Paper and LIVE submission are both disabled and
unconfigured. Daily exposure accounting is unavailable. No account identifier
or monetary value is recorded here. Do not describe the service as
production-ready or enable LIVE based on connectivity or delayed market data.

TWS remains on image
`ghcr.io/gnzsnz/tws-rdesktop:stable@sha256:89fc20cacfe7bbac3931cfaab54d9962b79502bf5f10e23f0e0a7a0a6ceb3dc9`,
with OCI version 10.50. Its container environment reports
`READ_ONLY_API=yes`. A prior inspection found `ReadOnlyApi=no` in the saved TWS
configuration, so the persisted broker-side setting remains unverified. The
signed TWS 10.53.1c candidate remains unstarted at digest
`sha256:a32d973d0a052e750c6fa4c4cfac670fb226f1fc4b5329e9367289d4127bad80`.
PR [#725](https://github.com/excho0/ETrader/pull/725) remains Draft. Check the
linked PR for its current head, base, and required check results. Those checks
validate the source/configuration change, not the TWS canary or runtime
behavior. Image publication is skipped while the PR remains Draft. Keep it
Draft until the exact bridge/TWS pair receives supervised, read-only Paper
verification and independent account, data, and reconciliation checks.

The loaded `etrader-compose.service` is generated by NixOS. Its current wrapper
uses the base and Production Compose files from
`/home/void/projects/etrader`, reads `/etc/etrader/production.env`, and starts
the `tws` and `mcp` profiles. The protected TWS env file was confirmed in a
privileged metadata check as root-owned mode `0600`; the running TWS container
has `RDP_PASSWORD` and no legacy `PASSWD` variable. No secret value was read.

RDP is bound to the host's loopback at `127.0.0.1:3370`. A remote Remmina
client can use the SSH local forward described below and connect to
`127.0.0.1:13370`. Keep RDP private and do not expose port `3370` publicly.
No broker order or cancellation was sent for these checks.

## Historical candidate and rollout status — 2026-12-22 (Asia/Jerusalem)

The latest CI-published `dev` source candidate is
[`00a5f21f1353e74eaa119795104b7553b66b0d1a`](https://github.com/excho0/ETrader/commit/00a5f21f1353e74eaa119795104b7553b66b0d1a).
Bridge CI [#51121627440](https://github.com/excho0/ETrader/actions/runs/51121627440)
and CodeQL [#51121627286](https://github.com/excho0/ETrader/actions/runs/51121627286)
passed. The runnable image index is pinned by digest
`ghcr.io/excho0/etrader/ib-bridge@sha256:2af4df3e73ed8171cff3712019e567b388ad8e07c8eee86cc13994c25ac2981a`.
The related `sha256:c9670093...` digest is a signed SBOM artifact whose subject
is the image index. It is not a runnable image digest.

On 2026-12-22, the protected Production file was updated to pin that image and
source revision. The bridge alone was recreated with `--no-deps`, forced to
`IB_READ_ONLY=true` and `ALLOW_PAPER_ORDERS=false`. Docker confirmed TWS remained
running with its original start time and was not recreated. A privileged
post-start preflight resolved the protected Compose model and returned zero
blockers for current runtime, candidate image/data, proposed deployment, and
the loaded systemd launch configuration. This validates the deployed image and
host configuration only. It does not verify broker identity, account data,
entitlements, order safety, or production readiness.

A fresh authenticated read-only check after the bridge-only restart still
reports Paper target, disconnected, no managed accounts, and `retry_failed`.
The failure stage is broker API connect or startup sync, with a connection
timeout. TCP to TWS is reachable, but the IB API handshake is not established.
An independent short-lived connection attempt from inside the bridge container,
using a separate client ID and making no account or order requests, also timed
out. Paper and LIVE submission remain disabled.
Inside the TWS container, a loopback probe found the Paper proxy port `7499`
open and its backend port `7497` closed. The upstream TWS image maps container
port `7499` through `socat` to the TWS API socket on `127.0.0.1:7497`
([upstream port mapping](https://github.com/gnzsnz/ib-gateway-docker#ports)).
The reachable TCP endpoint is therefore the proxy only. This explains the
handshake timeout and does not establish that TWS is logged in or that a broker
API session is ready. TWS was not restarted.
The visible-order query also timed out, so open-order state and account identity
remain unverified. Account-value freshness, FX coverage, and reconciliation are
unverified. Do not describe the service as production-ready or enable LIVE.

The active TWS container is still on image metadata version 10.50. Its current
Docker environment reports `READ_ONLY_API=yes`. A sanitized startup-log check
reports `ReadOnlyApi=yes` and that the Read-Only API checkbox was set to true.
The saved `/config/config.ini` contains `ReadOnlyApi=no`, so the persisted file
and startup evidence disagree. The setting was not changed. TWS was not
restarted. The separate signed TWS 10.53.1c candidate remains unstarted at digest
`sha256:a32d973d0a052e750c6fa4c4cfac670fb226f1fc4b5329e9367289d4127bad80`.

`TWS_ACCEPT_INCOMING=accept` is an IBC incoming-connection policy setting. It
does not enable TWS's separate **Enable ActiveX and Socket Clients** option.
IBKR says TWS does not accept API clients until that option is enabled. The
current internal Paper API listener is closed, and the saved IBC setting
`CommandServerPort=0` disables IBC's optional command server. The command port
probe was closed as well. There is no active command-server route to apply
IBC's `ENABLEAPI` command. Do not treat the accepting policy or the container's
RDP health as proof that the API socket is enabled.

The secured RDP path is the available way to inspect and correct the broker
settings. In TWS, verify **Enable ActiveX and Socket Clients**, confirm the
Paper socket port is `7497`, and verify **Read-Only API** is checked. The
persisted `ReadOnlyApi=no` means broker-side read-only state remains unverified
despite the environment and startup-log observations above. After saving the
settings, verify the internal listener and Paper handshake. Do not restart TWS
or its container without a separately approved maintenance action.

References: [IBKR TWS API initial setup](https://interactivebrokers.github.io/tws-api/initial_setup.html),
[upstream container settings](https://github.com/gnzsnz/ib-gateway-docker),
and [IBC command-server defaults and `ENABLEAPI`](https://github.com/IbcAlpha/IBC/blob/master/userguide.md#changes-from-ibcontroller).

Read-only Docker metadata identifies the active TWS image as
`ghcr.io/gnzsnz/tws-rdesktop:stable@sha256:89fc20cacfe7bbac3931cfaab54d9962b79502bf5f10e23f0e0a7a0a6ceb3dc9`,
with OCI version label 10.50. This is image metadata, not an authenticated
in-session server-version check. The label does not identify the patch build
or negotiated IB API server version. `ib_async` 3.1 requires API server
version 226 or later. Its upstream migration guide says TWS 10.50.1 already
speaks server version 228, so a 10.50 label alone does not prove
incompatibility. The separate signed TWS 10.53.1c candidate remains
unstarted at digest
`sha256:a32d973d0a052e750c6fa4c4cfac670fb226f1fc4b5329e9367289d4127bad80`.
The active Paper bridge is currently connected on source revision
`635fdef21a25c64d02d5d7b3ae69895d52579cc1`. That revision's lockfile pins
`ib_async` 3.1.0, whose client rejects an API server below 226. The successful
current handshake therefore establishes that the connected Paper TWS session
meets the 226 minimum, although the negotiated numeric version is not exposed
by the health response. This current evidence supersedes the December 16
server-version-203 failure for that earlier session. It does not establish
compatibility of the separate 10.53.1c image, data completeness, account
freshness, or order safety. See the
[ib_async migration guide](https://github.com/ib-api-reloaded/ib_async/blob/main/docs/migration/v3.md)
and [upstream version notes](https://github.com/ib-api-reloaded/ib_async/blob/main/README.md).

### Check the TWS API listener before restarting the bridge

The `tws-rdesktop` container health check probes RDP on port `3389`; a healthy
container does not prove that TWS has opened its API socket. With this Compose
mapping, the host's loopback port `7497` maps to container port `7499`, and the
image forwards container port `7499` to TWS's local Paper socket on `127.0.0.1:7497`.
If the bridge can reach `ib-tws:7499` but its API handshake fails, check the
listener from inside TWS before restarting the bridge:

```sh
docker exec etrader-ib-tws awk '
  NR > 1 {
    split($2, address, ":")
    port = toupper(address[2])
    if ($4 == "0A" && port == "1D45") paper++
    if ($4 == "0A" && port == "1D47") forwarder++
  }
  END {
    printf "paper_api_7497_listeners=%d forwarder_7499_listeners=%d\n", paper, forwarder
  }
' /proc/net/tcp
```

In `/proc/net/tcp`, state `0A` means `LISTEN`. The local-address port is
hexadecimal, so Paper port `7497` appears as `1D45` and the image forwarder on
`7499` appears as `1D47`. The command prints counts only. Avoid dumping TWS
launcher or API logs into terminals or issue comments because they may contain
sensitive diagnostic fields.

If TWS is not listening on `7497`, verify in TWS Global Configuration under
**API → Settings** that socket clients are enabled and that the Paper socket
port matches `7497`. Confirm the read-only API option remains enabled. IBKR's
[TWS API setup guide](https://interactivebrokers.github.io/tws-api/initial_setup.html)
documents the socket-client setting and default Paper port. A missing internal
listener cannot be fixed by restarting only the bridge. Any settings change or
TWS restart requires an approved maintenance window and post-start read-only
verification before the Paper canary.

### Reach the TWS desktop remotely without publishing RDP

The Compose configuration keeps the host-side RDP port bound to loopback. A
remote device therefore cannot connect directly to the host's RDP port. When a
device has a WireGuard route to the host and SSH is reachable over that route,
open an SSH local-forwarding tunnel from the device:

```sh
ssh -N -L 13370:127.0.0.1:3370 <ssh-user>@<host-lan-address>
```

Keep that command running, then point the RDP client on the same device to
`127.0.0.1:13370`. Close the SSH session when the TWS desktop is no longer
needed. Use the host's existing SSH authentication. Do not publish the Docker
RDP port on `0.0.0.0` or add a firewall rule that exposes RDP directly. If the
WireGuard route or SSH forwarding is unavailable, resolve that access path
before changing TWS settings or restarting the container. Never share IBKR
passwords or authentication codes through chat or command arguments.

The TWS desktop account is `abc`. Set its password with `RDP_PASSWORD` in the
selected protected TWS env file, normally `/etc/etrader/ib-tws.env`. The current
`tws-rdesktop` image ignores the legacy `PASSWD` variable. If `RDP_PASSWORD` is
unset, the image generates and persists its own desktop password under
`/config/.rdp_credentials`, then reapplies that password on every container
start. After changing the env-file key, recreate only the `ib-tws` service so
the image applies the configured password.

PR #721 is merged and its tested image is published. PR #725 remains Draft
until the exact TWS 10.53.1c and bridge pair passes supervised, read-only
Paper verification, followed by independent account/data checks. A preflight
pass is not a canary pass. The current blocker and rollout evidence are
tracked in [issue #12](https://github.com/excho0/ETrader/issues/12).

### Earlier rootless candidate preflight — 2026-12-20 (Asia/Jerusalem)

An earlier non-root preflight checked the image that was current at the time,
`ghcr.io/excho0/etrader/ib-bridge@sha256:a4fe47dced30c71ceb047f0342c9bc4468331b2514342e79148bedc04f3ee700`,
revision `af0e863ddc4724c1e3174d070b42b09f8b09616b`, against the TWS profile.
Candidate image metadata and active data-directory access passed with zero
candidate blockers. The candidate was not started. Current-runtime,
deployment-configuration, and loaded-systemd findings are recorded in the
following section.

### Earlier systemd launch recheck — 2026-12-20

After aligning the service checkout with merged `dev` revision
`4811bb2666c3b0446163b6be7e7b262e161d73ef`, a second rootless preflight ran
from the configured repository path and checked the loaded systemd wrapper.
Systemd launch validation reported zero blockers. The candidate image metadata
and active data-directory access also reported zero blockers, and the candidate
was not started. Four blockers remain elsewhere: three in the current runtime
(image revision mismatch, writable broker API, and unknown backend selection)
and one because the protected Production environment file could not be read to
resolve Compose. This validates the launch command and repository path only. It
does not validate protected settings or broker behavior. No service was
restarted.

### Earlier CI image and rootless preflight — 2026-12-20

Bridge CI run [#50602246282](https://github.com/excho0/ETrader/actions/runs/50602246282)
passed and published the image for source revision
`56377a026f7f581ff692669e15164afe0b6db82f`. The published multi-platform
image index is
`ghcr.io/excho0/etrader/ib-bridge@sha256:a59201a35fee286d5c81b949ac4c63a2554be1c125336056cd2231c4a2d7f865`.
GitHub artifact attestation verification succeeded for that exact digest.

A fresh rootless deployment preflight checked the exact image against the
existing bridge data directory. Candidate image and data checks had zero
findings, and the candidate was not started. The running bridge still has a
source revision mismatch. Production Compose remains unresolved because the
protected interpolation file is not readable by the unprivileged preflight.
Loaded systemd launch checks had zero findings. These results do not validate
the protected production environment, TWS API behavior, account identity, or
broker data, and do not authorize a restart or migration.

### Earlier protected Production preflight for the a592 candidate — 2026-12-20

A privileged, read-only preflight from the configured host checkout resolved
the protected Production Compose model for the exact CI-published candidate
above. Candidate image and data checks had zero findings, the loaded systemd
launch checks had zero findings, and the candidate was not started. Three
blockers remain:

- The running bridge revision does not match the candidate revision.
- The protected Compose model selects a different bridge image.
- The protected Compose model selects a different source revision.

The preflight did not print protected environment values. A prior preflight
invoked from a temporary worktree compared the loaded systemd unit against that
temporary path and reported three path/overlay findings. Those were invalid for
the configured host checkout and are superseded by this zero-finding systemd
check. The current Paper API handshake remains unestablished and no managed
account is visible. No service was restarted or changed, and no order or
cancellation was sent. Do not treat the candidate image/data pass as deployment
readiness.

### Earlier isolated connectivity attempt using the then-active image — 2026-12-20

The then-active digest-pinned bridge image was started as a disposable TWS-targeted
container with explicit `IB_BROKER_BACKEND=tws`, application-level read-only
enabled, Paper and LIVE order submission disabled, temporary authentication
tokens, a read-only root filesystem, tmpfs-only state, no published ports, and
container logging disabled. Authenticated readiness remained
`degraded/disconnected` with `retry_failed` and no managed account visible. The
candidate did not establish the IB API handshake. This does not validate the
TWS 10.53.1c candidate or the #721/#725 migration pair.

The broker-side TWS API read-only setting remains unsafe, so this was an
application-gated connectivity attempt, not proof of broker-enforced read-only
behavior. The temporary container was removed. Metadata checks confirmed the
active bridge and TWS remained running with zero restarts and unchanged images.
No order or cancellation was sent.

### Historical snapshot — 2026-12-18

The snapshot below records the earlier rootless checks and is superseded by the
privileged preflight above.

The current CI-published candidate is
`ghcr.io/excho0/etrader/ib-bridge@sha256:13b26f9bec159df39ec2e6c9a95b8d5289c0228b84cc5431f35af41ca08ee5d3`,
built from merged `dev` revision [`8c9ecda0adce1b36e9a54ecd545793d9393d8392`](https://github.com/excho0/ETrader/commit/8c9ecda0adce1b36e9a54ecd545793d9393d8392).
Bridge CI [#50194463307](https://github.com/excho0/ETrader/actions/runs/50194463307)
and CodeQL [#50194463341](https://github.com/excho0/ETrader/actions/runs/50194463341)
passed, and CI published provenance and SBOM attestations for this digest. A
fresh rootless preflight verified the image revision and user `10001:10001`,
with zero candidate image/data blockers. It did not start the candidate. The
same check found two active-runtime blockers, one unresolved protected Compose
configuration, and four loaded-systemd-unit blockers. The protected Compose
model could not be resolved without reading `/etc/etrader/production.env` as
root.

The loaded NixOS-generated unit is still the development launch configuration.
It points at `/home/void/projects/etrader/etrader-compose.env`; I did not read
that file. It does not yet enforce the Production overlay, protected
interpolation file, digest-pinned pull policy, or published-image-only startup.
The active bridge still reports an unknown image revision and `ENV` other than
`prod`. A fresh read-only MCP recheck found bridge health degraded and
disconnected, with `retry_failed` and no managed accounts. The application
policy blocks Paper and LIVE order submission. From inside the existing bridge
container, `ib-gateway:4002` does not resolve, while `ib-tws:7499` accepts TCP.
This is network reachability evidence only; an IB API handshake, account
identity, and account-risk data remain unverified. PR [#898](https://github.com/excho0/ETrader/pull/898)
adds per-endpoint probe results without initiating a broker session; that code
is in the published candidate but has not been deployed. A privileged,
read-only preflight is still needed to resolve the protected Compose model. The
candidate is not deployed, and no service or TWS session was restarted. A local
disposable canary of the `ib_async` 3.1 branch was attempted against the active
TWS and failed its API version check, as recorded below.

A historical disposable canary of the preceding candidate
(`sha256:9c3d1d68a73747a33f40c6884feee1bc8f5ea0d07abbcce918ea3da360667898`)
was run on 2026-12-15 with an explicit Paper target, `IB_READ_ONLY=true`, Paper and LIVE submission
disabled, a unique client ID, read-only root filesystem, tmpfs-only data, and a
loopback-only HTTP bind. Authenticated readiness returned `ready`, connected
Paper mode, and one managed account. One read-only SPY daily-history request
returned a single bar. That canary was stopped and removed; it did not use or
validate the current digest.

On 2026-12-16 the previous digest-pinned candidate
(`sha256:2e8f9ba8cfde0554a06394b76e80fdcd9a63d3517e405eceb349adadc2fbaa83`,
revision `1dae42be1f301f98f24c60d6da793f5686e8995b`) completed a separate
disposable Paper canary. It ran read-only with Paper and LIVE submission
disabled, ephemeral random auth tokens, a unique client ID, a read-only root
filesystem, tmpfs-only state, and no published ports. Authenticated health
returned ready/connected Paper with one managed account. Account risk returned
a request-scoped snapshot with one visible position and zero visible open
orders; broker-value freshness remained unverified and Paper submission stayed
disabled. The capability endpoint returned 18 rows. The container was removed
after the checks. This verifies basic connectivity and capability reporting
against the current TWS only; it does not establish per-contract entitlements,
data completeness, product risk, or compatibility with the separate `ib_async`
3.1/TWS 10.53 migration. No order or cancellation was sent.

On 2026-12-16, the exact head of Draft PR #721 was built locally as a non-root,
read-only Paper canary with both order switches disabled, ephemeral auth tokens,
tmpfs-only state, and no published ports. The container reached the active TWS
API endpoint, but the `ib_async` 3.1 handshake rejected server version 203
because its minimum is 226. Readiness remained disconnected and risk and
reconciliation observations were unavailable. The canary was stopped and
auto-removed; no order or cancellation was sent. The result does not test the
separate TWS image proposed in PR #725.

The remote OCI config for PR #725's exact pinned image
(`ghcr.io/gnzsnz/tws-rdesktop:10.53.1c@sha256:a32d973d0a052e750c6fa4c4cfac670fb226f1fc4b5329e9367289d4127bad80`)
reports version `10.53` and `IB_GATEWAY_VERSION=10.53.1c`. This verifies image
metadata only. The image has not been started or connected to the Paper account.

The latest privileged preflight was for the preceding image, not the candidate
above. It reported two active-runtime blockers: the running bridge image has
revision `unknown` and uses `ENV=dev`. Candidate image/data checks had zero
blockers, including the non-root access check against
`/home/void/.local/share/etrader/ib-bridge`. Protected Production Compose
resolved with zero blockers and matched that preceding candidate's digest and
source revision. This result does not cover the current candidate. A separate
rootless preflight confirmed zero candidate image/data blockers, but could not
resolve the protected Compose model. The current candidate has not received a
privileged preflight and was not started.

The loaded `etrader-compose.service` still has four blockers: it omits the
Production overlay and protected interpolation file, does not enforce the
digest-pinned pull policy, and permits local builds. The active host definition
is `/home/void/NixOS-Hyprland/hosts/CyberNode/config.nix`; it currently selects
the Production overlay, the existing bridge data path, and
`/etc/etrader/production.env`. A read-only NixOS build from this host flake on
2026-12-18 succeeded, and its generated unit passed
`systemd-analyze verify`. The active system still runs the older development
unit. The host-configuration worktree already contains unrelated uncommitted
changes, which were left untouched. The production target has not been
activated, and no service was restarted or changed by the preflight.

The latest sanitized host inspection (2026-12-16) finds the active bridge
running from the base `docker-compose.yml` as `etrader-ib-bridge:local`, with
`ENV=dev`, source revision `unknown`, and user `10001:10001`. Docker publishes
HTTP only on `127.0.0.1:8040`. Authentication is configured on and both local
bypasses are off; both token variables are present, and their values were not
read. However, `IB_READ_ONLY=false` and `ALLOW_PAPER_ORDERS=true`; the active
TWS API is also writable (`READ_ONLY_API=no`). The MCP policy currently blocks
Paper submission due to unresolved risk evidence, and LIVE submission is off.
The risk snapshot shows one visible position and no visible open orders, but
account-value freshness and complete reconciliation are unverified. Do not
submit orders through this runtime.

A fresh read-only NixOS build on 2026-12-16 reproduced the intended target at
`/nix/store/3xlzjm6bmjwfnqrcw5r3ap507wv5gbfs-nixos-system-CyberNode-26.11.20260626.e73de5b`;
its generated unit passes `systemd-analyze verify`. The active system and
profile still point to
`/nix/store/das5wwnpxkaz3r59r3llhk5y30d65x8y-nixos-system-CyberNode-26.11.20260626.e73de5b`.
The loaded unit uses `/home/void/projects/etrader/etrader-compose.env`; the
new target uses `/etc/etrader/production.env`. The earlier protected-config
findings were measured against the preceding image and require a new preflight
for the current digest. The target has not been activated, and no service was
restarted. Activation still requires an operator-approved maintenance window
because it will recreate the bridge and interrupt its broker session.

The active system is NixOS generation
`das5wwnpxkaz3r59r3llhk5y30d65x8y-nixos-system-CyberNode-26.11.20260626.e73de5b`.
The effective persistent journal policy is capped at 4 GiB, 100 files, and 90
days; the 2026-12-15 disk-usage check reported 3.9 GiB. The bridge and TWS
containers use Docker's rotating `local` log driver at 10 MiB × 5 files.

A metadata-only ACL audit found 74 journal files owned by `root:systemd-journal`
with mode `0640` and no world-read permission. Their ACLs grant effective read
to the `wheel` group; the current host login is a member of that group. This
allows host administrators to read journal records, even though the
`systemd-journal` group itself has no members. No journal or application-log
contents were read, copied, or deleted, and no ACL or mode was changed. Older
records still require a handling review because previous bridge logging may
have included sensitive broker data.

The last recorded anonymous probes of `/api/v1/health/details`,
`/api/v1/trading/contracts/capabilities`, and MCP `initialize` each returned
HTTP 401. Current container configuration has authentication enabled and both
localhost bypasses disabled, but those probes were not repeated in this check.
Fresh authenticated MCP health reports Paper target, disconnected with
`retry_failed`, and no managed account. TCP to TWS is reachable, but the API
handshake is not established. The active policy reports Paper and LIVE
submission disabled and unconfigured, and daily exposure accounting
unavailable. The contract-capability endpoint returns 18 rows, while the
generic supported instrument adapters remain stock and forex. Capability
metadata does not establish account entitlements, complete product risk, or
execution support. No account identifier or balance was copied here, and no
order was sent.

### Host-log access snapshot — 2026-12-20

The active NixOS host has effective persistent-journal settings
`SystemMaxUse=4G`, `SystemKeepFree=10G`, `SystemMaxFiles=100`, and
`MaxRetentionSec=90day`. `journalctl --disk-usage` reports 3.9 GiB in use.
Metadata inspection found 73 persistent journal files. All 73 are readable by
the current login because `/var/log/journal` grants traversal to `wheel` and
`void` belongs to that group. No journal contents were opened. This is an
access finding, not a review of historical record contents or an approval to
retain them.

Both broker and bridge containers use Docker's compressed `local` logging
driver with `max-size=10m` and `max-file=5`. Docker log-stream access is
available to the current login through its `docker` group membership. A
zero-line `docker logs --tail 0` request succeeded for both containers without
returning log entries.

The bridge data mount maps `/home/void/.local/share/etrader/ib-bridge` to
`/data/ib-bridge`; the host directory is mode `0700` and owned by UID:GID
`10001:10001`, so host user `void` cannot traverse or list it. A metadata-only
inspection inside the service container found seven data entries, including
two SQLite files; all are readable and writable by service UID:GID
`10001:10001`, with modes `0600`/`0700`. No file names or database contents
were printed. No permissions or retention settings were changed.

The remaining risk evidence is insufficient: account-value freshness,
account-wide FX coverage, and broker reconciliation are unverified. An
independently confirmed Paper account comparison and the full read-only smoke
test remain outstanding. These checks are separate from authentication and a
connected health result.

At the time of this 2026-12-20 host-log snapshot, the TWS environment
reported `READ_ONLY_API=yes`, but the API handshake was not established. This
network state was superseded by the connected Paper observation recorded at
the start of this runbook. The signed TWS 10.53.1c image remains unstarted.

### Historical host metadata — 2026-12-14 (superseded by the snapshot above)

The active bridge data bind source is `/home/void/.local/share/etrader/ib-bridge`.
The directory is mode `0700` and owned by service UID/GID `10001:10001`, so the
host login cannot directly read its SQLite databases or bridge log files; the
files inside the container are mode `0600`. The protected Production Compose
configuration now reuses this same path for the candidate, so the database
does not need to be copied or moved for the planned migration. Do not change
ownership or switch the bind path without a reviewed migration plan.

This paragraph records the 2026-12-14 snapshot and is superseded by the
2026-12-20 metadata audit below. At that time, notes reported TWS using
`journald` and no explicit journal caps. The current metadata check finds both
bridge and TWS on Docker's compressed `local` log driver with `max-size=10m`
and `max-file=5`. The currently effective persistent journal policy is
`SystemMaxUse=4G`, `SystemKeepFree=10G`, `SystemMaxFiles=100`, and
`MaxRetentionSec=90day`; usage is 3.9 GiB. No journal, SQLite, or application-log
contents were read. A fresh privileged deployment preflight resolved the protected Compose
configuration and checked the candidate image/data against the configured
active path `/home/void/.local/share/etrader/ib-bridge`: candidate image/data
and deployment configuration each had zero findings. The active runtime was
then reported with 14 findings; the newer 2026-12-15 privileged preflight above
reports two. Use the newest preflight before rollout.

The host is running NixOS `26.11.20260626.e73de5b`; its generated
`etrader-compose.service` is active. The 2026-12-14 configuration snapshot
showed `Storage=persistent` and rate-limit defaults without explicit journal
caps. The effective configuration checked on 2026-12-20 now includes the
limits recorded above. The host NixOS flake still pins ETrader to an older
local-path snapshot; evaluating it without an override fails with a NAR hash
mismatch. A read-only evaluation using the current ETrader checkout as an
input override generated `SystemMaxUse=4G`, `SystemKeepFree=10G`,
`SystemMaxFiles=100`, and `MaxRetentionSec=90day`. Those values are not active
until the host flake input is refreshed and a new system generation is
reviewed and applied. The NixOS config worktree has existing uncommitted
changes, so no lock refresh, rebuild, or system switch was performed. After
reviewing those changes, refresh only the ETrader input, dry-build the host
configuration, and verify the generated journal config before applying it in
an approved maintenance window. The deployment preflight is complete; it does
not apply the host journal limits or the NixOS generation.

The Production overlay is not active. The exact-digest candidate was started
once as an isolated, read-only Paper canary with a separate temporary data
directory and client ID 231. Authenticated MCP health reported Paper target
and connection, one managed DU account, and two supported instrument types;
zero orders were sent. The canary was stopped and its temporary data removed.
The independently confirmed expected-account comparison remains outstanding.
This did not deploy the Production overlay or change/restart the active bridge
or TWS. At the time of this 2026-12-14 snapshot, the active runtime still failed
14 checks; the current result is recorded above. The operator waived an
off-host database backup as a blocker for this small MCP deployment; the
rollout checklist must not hold the work on that item.

Production is still **not ready**. The active runtime has two remaining
preflight blockers: its image revision is unknown and it is running with
`ENV=dev`. Current Paper connectivity through the pinned `ib_async` 3.1.0
client establishes that the connected TWS session meets API server version 226.
That removes the protocol floor as a blocker for the active session. PR #725's
TWS 10.53.1c image update remains an optional candidate and needs an exact-pair
Paper canary if pursued. Other rollout gates include independent Paper-account
identity comparison, supervised production migration and post-migration
checks, and Paper account-value, FX-coverage and reconciliation gates (#8,
#103, #311, #314). The journal is bounded but was nearing its 4 GiB cap at the
last check.
An earlier image digest and the protected Compose configuration passed
preflight. That result does not apply to the current candidate and does not
validate broker identity, account values, permissions, or execution controls.
Rerun the command below for the current digest before deployment. Details and dated runtime evidence are tracked in
[issue #12](https://github.com/excho0/ETrader/issues/12).

Docker Compose labels confirm the active bridge and TWS were created from the
base `docker-compose.yml` only. The Production overlay's checked-in defaults are
read-only; Paper execution requires the explicit settings documented below.
A syntax-only Compose parse using the public example does not validate the
protected settings or authorize applying the overlay.

### Repeat the read-only preflight

From the repository root, run the preflight with the current candidate revision,
digest and intended data directory:

```sh
sudo python3 apps/ib-bridge/scripts/deployment_preflight.py \
  --bridge etrader-ib-bridge \
  --broker etrader-ib-tws \
  --expected-revision f39f8ab49bedd1042a878cd8f726b0b749728bcc \
  --candidate-image ghcr.io/excho0/etrader/ib-bridge@sha256:a4ce8542581304b2586829cfca57de390bb735ff0f33bba72f86e9b7606d88be \
  --candidate-data-dir /home/void/.local/share/etrader/ib-bridge \
  --deployment-env-file /etc/etrader/production.env --broker-profile tws \
  --systemd-unit etrader-compose.service
```

Run as root so Docker can read the protected interpolation file. The resolved
Compose model is inspected in memory; the report never prints its tokens or
account value. The report separates current runtime, proposed deployment, and
candidate image/data findings. It does not start the candidate; the candidate
data permission check uses a temporary no-network container. For the current
host, the protected configuration pins
`IB_BRIDGE_DATA_DIR=/home/void/.local/share/etrader/ib-bridge`, matching the
existing active mount. The preflight verifies access without starting the
candidate or copying data. New installations may choose a separate
`/var/lib/etrader-ib-bridge` path, provisioned for the candidate service
UID/GID. When validating the checked-in fresh-install example, pass
`--candidate-data-dir /var/lib/etrader-ib-bridge`; for this existing host, use
the active path shown in the command above. Do not add `--migration-source-dir`
while the active bridge is running. Stop it only in an approved maintenance
window after confirming the rollback plan.

The production overlay deliberately forces Paper mode. Once the operational and
risk prerequisites below are complete, use the additional
[`docker-compose.live-readonly.yml`](../docker-compose.live-readonly.yml) overlay
to observe a live account. It keeps the bridge read-only and both order
submission switches off; it does not make ETrader ready for live trading.

### NixOS systemd service

The `services.etrader.compose` module defaults to the base Compose file and a
local image build. Those defaults are for development; they do not enable the
Production overlay. For a new NixOS Production host, configure the service
explicitly:

```nix
services.etrader.compose = {
  enable = true;
  runtime = "docker";
  repoPath = "/srv/etrader";
  composeFiles = [ "docker-compose.yml" "docker-compose.production.yml" ];
  composeEnvFile = "/etc/etrader/production.env";
  profiles = [ "tws" "mcp" ];
  dataRoot = "/var/lib/etrader";
  bridgeDataDir = "/var/lib/etrader-ib-bridge";
  pullOnStart = true;
  buildOnStart = false;
};
```

Keep `/etc/etrader/production.env` root-owned and mode `0600`; reference it as
a runtime string path through `composeEnvFile`, which passes it to Compose with
`--env-file` and keeps its contents out of the Nix store. It supplies
interpolation values, including the approved image and source
revision, the distinct agent and execute tokens, the expected Paper account ID,
and the selected bridge and broker env-file paths. To avoid an extra file,
`IB_BRIDGE_ENV_FILE` may point back to `/etc/etrader/production.env`; this host
uses that arrangement. Keep the selected `/etc/etrader/ib-tws.env` (or
`ib-gateway.env`) root-owned, regular, and mode `0600` for broker login
credentials. A separate `/etc/etrader/ib-bridge.env` is optional when the
bridge runtime settings are intentionally split from Compose interpolation.
The production overlay does not fall back to untracked files in the checkout.
The privileged preflight blocks missing paths, symlinks, incorrect ownership,
and broader permissions.
For Paper order submission, explicitly set `IB_READ_ONLY=false`,
`ALLOW_PAPER_ORDERS=true`, and the selected TWS API setting to `no`; keep LIVE
submission disabled. Resolve the Production overlay with the privileged
preflight before switching the systemd unit. For an existing installation,
retain its active data paths until a data-copy check and preflight prove the
migration; do not replace them with the fresh-install paths in this example.

### Broker version gate for the ib_async 3 migration

The `ib_async` 3.1.0 migration merged in PR #721 and passed a disposable,
read-only Paper canary against the active TWS 10.50 session for selected REST
and MCP reads. The tested bridge image is published with digest
`sha256:90479b37baa12bd08890430ced07a0f3923be0cffe0d680e037e6a8c5584d852`.
The separate signed TWS 10.53.1c candidate in PR #725 has not been started or
paired with that image. Build and CI results do not verify that separate pair.

Upgrade and verify Paper first, during an approved maintenance window:

1. Record the current Paper TWS image/version and bridge image/revision so the
   broker and client can be rolled back together. The operator waived an
   off-host backup as a rollout blocker; it remains optional.
2. Verify the Paper TWS/Gateway version supports server version 226 or later.
   Upgrade the Paper gateway only, then confirm its API is listening on the
   intended loopback port.
3. With `IB_READ_ONLY=true`, `ALLOW_PAPER_ORDERS=false`, and
   `ALLOW_LIVE_ORDERS=false`, start the candidate against Paper and verify the
   exact expected managed Paper account, stable read-only connectivity,
   contract lookup, and the required broker data callbacks. Reconcile the
   broker UI state with the bridge observations; do not submit a test order.
4. If any check fails, stop the candidate and roll the Paper gateway back using
   the planned procedure. Record the gateway version, server version and
   observed checks in issue #208 before considering PR #725 for merge.

This migration does not authorize LIVE order submission. Keep the separate
live-readiness gates below open; the live read-only overlay is only for
observation after its own operational prerequisites pass.

### Standard Linux systemd service

For Ubuntu, Debian, Fedora or another distribution with systemd and Docker
Compose v2.24.4+, use the checked-in unit at
[`infra/systemd/etrader-compose.service`](../infra/systemd/etrader-compose.service).
It starts the Paper TWS and MCP profiles from `/srv/etrader` with the protected
`/etc/etrader/production.env`. Bridge tokens and settings can live in that same
file through `IB_BRIDGE_ENV_FILE`; TWS login credentials stay in the selected
broker env file. The unit runs as root so it can access the Docker socket and
root-owned secrets; restrict administrative access to the host.

Install the reviewed checkout at `/srv/etrader`, prepare the protected
interpolation and runtime env files, then complete the candidate, storage and
broker checks in this runbook and the Paper migration guide. Do not enable the
unit until the protected Compose configuration passes preflight and the rollout
has an approved maintenance window. Installing the file alone does not validate
those gates or restart anything.

```sh
sudo install -o root -g root -m 0644 infra/systemd/etrader-compose.service \
  /etc/systemd/system/etrader-compose.service
sudo systemctl daemon-reload
# After preflight and the approved rollout window:
sudo systemctl enable --now etrader-compose.service
```

For Gateway instead of TWS, change both `--profile tws` arguments to
`--profile gw` in the unit before installation. The production overlay reads
`/etc/etrader/ib-gateway.env` by default; if `IB_GATEWAY_ENV_FILE` is overridden,
keep the selected credentials file root-owned and mode `0600`. Confirm the
selected broker endpoint and read-only API setting in the protected Compose
configuration. Set `IB_BROKER_BACKEND=gateway` for this profile. TWS uses
`IB_BROKER_BACKEND=tws`. Production rejects `auto` and the preflight verifies
that the configured bridge backend matches the selected Compose profile. The
unit's `ExecStop` runs `docker compose down`, so stopping or disabling it takes
the selected ETrader containers down.

## Secure the deployment

Use [`docker-compose.production.yml`](../docker-compose.production.yml) as an
explicit production overlay. It requires a CI-published, digest-pinned bridge
image and pins both optional broker images by digest, and requires a protected
bridge env file. This prevents a broker image tag from changing the software
selected by a future rollout. Dependabot checks the Compose image references
weekly; review each digest update before deploying it. The checked-in Gateway
digest is a registry snapshot and has not been runtime-validated on this host.
The TWS digest matches the image currently used by the running container. The
overlay removes the local build path, replaces
host port bindings with loopback-only bindings, sets `ENV=prod`, forces auth on
and both bypasses off, defaults the broker API to read-only, and disables Paper
and LIVE order submission. Safe defaults are `IB_READ_ONLY=true`,
`ALLOW_PAPER_ORDERS=false`, `TWS_API_READ_ONLY=yes`, and
`GATEWAY_API_READ_ONLY=yes`. Production Paper execution is an explicit opt-in:
set `ALLOW_PAPER_ORDERS=true`, `IB_READ_ONLY=false`, and set only the selected
broker's API variable to `no` (`TWS_API_READ_ONLY` or
`GATEWAY_API_READ_ONLY`). Preflight requires those settings to agree, requires
the explicit Paper target and account binding, and always rejects LIVE order
submission. After startup, independently confirm the selected broker API
setting in the broker UI; preflight cannot verify actual runtime behavior.
Use one owner-only `/etc/etrader/production.env` based on
[`.env.production.example`](../.env.production.example) for Compose
interpolation and bridge runtime settings by setting `IB_BRIDGE_ENV_FILE` to
the same path. The example pins the latest verified CI candidate by digest and
pairs it with the source revision; it is not deployment approval. Its bearer
values remain deliberately invalid and must never be deployed. Keep TWS or
Gateway login credentials in the separate broker env file. A separate bridge
env file is optional if you choose to split non-token settings from the
interpolation file. The bootstrap command creates a root-owned mode-`0600`
file; run Compose commands that read it with `sudo`, as shown below.

The private template must contain the exact expected Paper account ID in
`IB_PAPER_ACCOUNT` before bootstrap; the preflight never prints the value. The
production overlay requires it, and the Paper order binding accepts only the
sole managed account that matches it. `IB_CLIENT_ID` defaults to `11`; keep it
unique from any other client connected to the same TWS/Gateway. Set
`IB_EXECUTION_OBSERVER_CLIENT_ID` to a second positive ID, distinct from
`IB_CLIENT_ID`, reserved for isolated account and execution observations. The
bootstrap and deployment preflight reject missing, invalid, or colliding IDs.
The bounded broker-execution observer uses this reserved ID for its isolated
connection. Neither check can verify that an external client is not already
using the reserved ID.

### Recreate only the bridge for authenticated Paper reads

Use this sequence to apply the Production image and close the unauthenticated
bridge surface while leaving the existing TWS container running. This causes a
short bridge outage; existing broker orders are not cancelled. Complete the
token/client migration first, review the protected Compose configuration with
the preflight above, and check open orders in TWS before the restart. Keep this
cutover read-only until the Paper account identity and risk gates are verified.

The command-line overrides below force the bridge to read-only mode even if the
protected file enables Paper execution. The Production overlay always disables
LIVE orders and both local auth bypasses. Do not remove these overrides to
enable Paper execution as part of this cutover.

```sh
compose=(sudo env IB_READ_ONLY=true ALLOW_PAPER_ORDERS=false docker compose \
  --project-directory . \
  --env-file /etc/etrader/production.env \
  -f docker-compose.yml -f docker-compose.production.yml \
  --profile mcp)
"${compose[@]}" config --quiet
"${compose[@]}" pull ib-bridge
"${compose[@]}" up -d --no-deps --no-build --force-recreate ib-bridge
```

`--no-deps` prevents Compose from starting or recreating TWS. Do not add the
`tws` or `gw` profile to this command. After the bridge is healthy, rerun the
deployment preflight against the live container. Confirm unauthenticated
requests to protected REST and MCP tools are rejected, then verify the agent
token can perform intended reads and cannot execute. Use the approved MCP
client or secret-handling method for token checks; do not place bearer values
in shell history, process arguments, logs, or terminal output. Compare the
observed Paper account with the independently confirmed expected account before
restoring authenticated clients. If startup or these checks fail, stop only
`ib-bridge`, keep TWS available for operator review, and manage open orders in
the broker UI. Do not restart the previous unauthenticated image as a rollback.

This narrow hardening step does not validate the ib_async/TWS upgrade, broker
API read-only mode, Paper account value freshness, FX coverage, product risk, or
LIVE readiness. TWS API write access is a separate broker-side control and is
not changed by this bridge-only command.

The base Compose file and production overlay configure Docker's `local` logging
driver for the bridge and broker containers, with compressed rotation capped
at five 10 MB files per container. This applies only when containers are
recreated with the selected Compose model. It does not change already running
containers or remove existing journal records; configure host access and system
journal retention separately. See Docker's
[local logging driver](https://docs.docker.com/engine/logging/drivers/local/).
Application file logs use a service-owned directory with mode `0700`; log files
and rotated files use mode `0600`. The service account must own the writable
log directory, and `LOG_FILE_NAME` must be a file name rather than a path.

Before migration, audit host journal metadata without printing journal entries:

```sh
sudo journalctl --disk-usage
sudo systemd-analyze cat-config systemd/journald.conf
sudo namei -l /var/log/journal
sudo find /var/log/journal -type f -name '*.journal' -printf '%m %u:%g %s bytes\n' | sort
getent group systemd-journal
```

This reports total use, effective configuration and filesystem access metadata;
it does not inspect journal contents. Review the effective `SystemMaxUse=`,
`SystemKeepFree=`, `SystemMaxFiles=` and `MaxRetentionSec=` settings against an
approved retention policy. `MaxRetentionSec=0` disables age-based deletion by
default; size limits depend on the host's available disk space. See the
[systemd journald configuration reference](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html).
Do not vacuum, delete or change permissions on existing records without an
approved retention and maintenance plan;
the current deployment's journal may contain sensitive broker data.

### Host journal access baseline

System journal files can contain broker account and position data. Keep access
to system journals with `root` and the `systemd-journal` group. Avoid named
ACL grants to broad groups such as `wheel` and `adm` or to Nix build users.
Operators who need system-journal access can use `sudo journalctl`. Per-user
journal files may retain user-specific ACLs for their owning user.

Verify effective access as the service host user without printing journal
contents. A count of zero means that user cannot read system-journal files
directly:

```sh
sudo -u void find /var/log/journal -type f ! -name 'user-*' -readable -printf . | wc -c
sudo getfacl -cp /var/log/journal
sudo journalctl --disk-usage
```

On the production host, the `wheel`, `adm`, and `nixbld23` ACL grants were
removed from existing journal files, and `wheel` and `adm` were removed from
the journal directory's default ACL on 2026-12-22. Metadata verification found
zero system-journal files readable by `void` without `sudo`; sixteen
per-user-journal files remained readable under user-specific ACLs. Sudo access
to `journalctl` remained available. No journal contents were read or removed,
retention limits were unchanged, and no service was restarted. Recheck effective
ACLs after host configuration changes.

The NixOS Compose module sets explicit defaults of `SystemMaxUse=4G`,
`SystemKeepFree=10G`, `SystemMaxFiles=100`, and `MaxRetentionSec=90day` when
enabled. A host configuration may override these defaults to match its approved
retention policy. The effective host configuration inspected on 2026-12-14 contained only
`Storage=persistent`, with no explicit size, free-space, file-count, or age
limits. A fresh check on 2026-12-20 confirms the four limits above are now
effective and journal usage is 3.9 GiB. Do not assume module defaults are active
on another host until they appear in `systemd-analyze cat-config`.
On NixOS 26.11 these values are generated from
`services.journald.settings.Journal`; verify the effective merged file with
`systemd-analyze cat-config systemd/journald.conf` after a separately approved
host configuration switch. Applying a smaller limit may remove older journal
archives, so apply this only after reviewing the retention impact and scheduling
maintenance.

Production startup permits either read-only mode or an explicitly enabled
Paper-only execution mode. LIVE submissions and Paper margin what-if remain
disabled.
The overlay uses Compose's `!override` and `!reset` tags, which require Docker
Compose v2.24.4 or newer ([Compose merge reference](https://docs.docker.com/reference/compose-file/merge/)).

Validate the resolved model without changing running containers:

```sh
sudo docker compose --project-directory . \
  --env-file /etc/etrader/production.env \
  -f docker-compose.yml -f docker-compose.production.yml \
  --profile mcp --profile tws config --quiet
```

Use `--profile gw` instead of `--profile tws` and replace `ib-tws` with
`ib-gateway` when the selected backend is Gateway. Before recreating either
service, run the candidate data-volume access check in step 3 of the
[Paper hardening migration](paper-security-migration.md). Resolve
`candidate_data_dir_access_unsafe` against the exact data directory resolved by
the production Compose model; do not use the post-recreate check below as the
first test of UID/GID access. A failed mount check can leave the bridge in a
restart loop before it can serve requests.

Only after client-token migration, file and image checks, preflight review and
the scheduled maintenance window should you recreate the
bridge and broker service together so the loopback mappings take effect:

```sh
compose=(sudo docker compose --project-directory . \
  --env-file /etc/etrader/production.env \
  -f docker-compose.yml -f docker-compose.production.yml \
  --profile mcp --profile tws)
"${compose[@]}" config --quiet
"${compose[@]}" pull ib-bridge
"${compose[@]}" up -d --no-build --force-recreate ib-tws ib-bridge
```

After recreation, run the deployment preflight again against the recreated
containers using the source revision paired with the image digest in the
protected interpolation file. The preflight compares the running image label to that revision; deploy the
digest as well, because the label is self-reported metadata.

```sh
approved_revision="$(sudo sed -n 's/^APPROVED_BRIDGE_REVISION=//p' /etc/etrader/production.env)"
candidate_image="$(sudo sed -n 's/^IB_BRIDGE_IMAGE=//p' /etc/etrader/production.env)"
candidate_data_dir="$(sudo docker compose --project-directory . \
  --env-file /etc/etrader/production.env \
  -f docker-compose.yml -f docker-compose.production.yml \
  --profile mcp --profile tws config --format json | \
  jq -er '.services["ib-bridge"].volumes[] | select(.target == "/data/ib-bridge").source')"
sudo python3 apps/ib-bridge/scripts/deployment_preflight.py \
  --expected-revision "$approved_revision" \
  --candidate-image "$candidate_image" \
  --candidate-data-dir "$candidate_data_dir" \
  --bridge etrader-ib-bridge --broker etrader-ib-tws \
  --deployment-env-file /etc/etrader/production.env --broker-profile tws \
  --systemd-unit etrader-compose.service
```

The preflight also starts a disposable, network-isolated container with the
candidate image's configured UID/GID and checks read/write access to the
resolved data mount, including existing files and subdirectories. The bounded
walk rejects symlinks and non-regular entries. Its root filesystem is read-only;
the probe performs no writes to the host directory. Provision a service-owned
mount for the candidate UID/GID before rollout if this check fails. It does not
change ownership or permissions.

Earlier host findings — 2026-12-10

A read-only preflight of the preceding candidate
(`sha256:a1f0219d436fcb18ba41155036f469d08090a4429bdb539e40cd036faf6511ec`)
recorded 19 blockers. A separate read-only runtime diagnosis at that time
observed the bridge restarting with UID:GID `10001:10001`, while
`/data/ib-bridge` was mode `0700` and owned by host UID:GID `1000:100`. The last
800 bridge log lines contained 21 `PermissionError` entries for the `logs` path;
raw log lines were not displayed. These observations are historical and do not
prove the current host or current candidate state. Do not change ownership or
permissions in place. Provision and verify a service-owned mount only after an
approved maintenance window and reviewed migration plan are ready.

Historical runtime diagnosis — 2026-12-13

Read-only inspection confirms the active bridge uses the local
`etrader-ib-bridge:local` image and runs as UID:GID `10001:10001`. The host
directory mounted at `/data/ib-bridge` is owned by UID:GID `1000:100` with mode
`0700`, so the container user cannot traverse it. A filtered traceback
inspection exposed only source frames and the exception type, not log
messages: startup raises `PermissionError` in `Path.mkdir()` while preparing
the private log directory under that mount. This mount-root permission is the
direct cause consistent with the observed restart. The `logs` subdirectory is
also owned by `1000:100` with mode `0755`, and its existing files are root-owned
with mode `0644`; these would still fail the logger's private ownership checks
once the parent is accessible. The active bridge reports `ENV=dev`.

The preflight for the prior image candidate on 2026-12-13 returned 21 blockers, including
the absent `/var/lib/etrader-ib-bridge` candidate directory and inaccessible
active mount. This is historical evidence; it made no changes to permissions,
containers, data, or broker settings. The active mount is now confirmed
accessible for the pinned candidate at its existing home-directory path; keep
using that path for this host. The operator has waived an off-host backup as a
rollout blocker. Review the rollback plan and use an approved maintenance
window before changing the active mount.

A conservative Paper deployment also does not resolve account-value freshness or
FX exposure and cannot authorize LIVE orders.

- Bind the bridge, broker API and remote desktop ports to loopback or an explicitly
  trusted private network. Restrict host access and never expose the broker API or
  desktop directly to the public internet.
- Set `AUTH_ENABLED=true`; use different, long random values for
  `AUTH_AGENT_TOKEN` and `AUTH_EXECUTE_TOKEN`. From a trusted checkout, create
  a private working copy of the Compose interpolation template:
  ```sh
  install -d -m 0700 "$HOME/.etrader-private"
  install -m 0600 .env.production.example "$HOME/.etrader-private/production-template.env"
  # Edit the private copy: set IB_PAPER_ACCOUNT to the exact expected DU account ID.
  sudo install -d -o root -g root -m 0700 /etc/etrader
  sudo install -o root -g root -m 0600 \
    "$HOME/.etrader-private/production-template.env" \
    /etc/etrader/production-template.env
  sudo python3 apps/ib-bridge/scripts/bootstrap_production_env.py \
    --template /etc/etrader/production-template.env \
    --output /etc/etrader/production.env
  sudo rm /etc/etrader/production-template.env
  sudo stat -c '%U:%G %a %n' /etc/etrader/production.env
  ```
  The bootstrap requires a private template owned by the invoking user. Because
  it runs under `sudo`, first stage the template as `root:root` mode `0600` so
  the ownership check succeeds; it refuses unresolved Paper-account
  placeholders. It generates both credentials independently, creates a new
  root-owned file with mode `0600`, refuses to overwrite an existing production
  file, and never prints the generated values. Remove the staged template after
  successful generation. Retrieve
  the credentials only through the host's
  approved secret-handling method when coordinating clients. Production rejects
  invalid bearer syntax, short credentials and obvious repetition; this sanity
  check cannot prove randomness. Rotate nonconforming tokens before deploying.
  Disable
  `MCP_HTTP_LOCALHOST_AUTH_BYPASS` and `MCP_STDIO_AUTH_BYPASS` on shared or
  network-accessible hosts. Store secrets in protected runtime files, not Git,
  logs, screenshots, shell history, issues or PRs.
- Update clients with the correct token before enforcing authentication. Confirm
  unauthenticated requests fail, the agent token cannot execute, and only the
  intended execution client has the execute token. Test from outside the host as
  well as locally; proxies and container networks affect the observed client IP.
- Record the CI-published image digest and approved source commit. Before rollout, verify the exact
  image with `gh attestation verify oci://ghcr.io/excho0/etrader/ib-bridge@sha256:<digest> -R excho0/ETrader`
  and confirm its provenance identifies the approved source revision. The candidate
  in `ROADMAP.md` has verified provenance and SBOM attestations but has not had a
  fresh host preflight. Maintain a rollback procedure, and
  validate backups and restore of the paper and live databases separately. SQLite
  backups must be consistent, including any WAL data; use SQLite's backup API or
  stop the writer before copying. Keep backups encrypted and access-controlled.
- The production overlay removes the local build path and selects the
  CI-published image. Apply it only with the coordinated command above; the
  bridge and selected broker container must both be recreated for host port
  bindings to take effect. Preflight and broker/client checks remain mandatory.

### Rotate the IBKR Paper Trading password

IBKR broker login credentials are separate from the bridge's bearer tokens. If
the Paper Trading password must be rotated, use IBKR's
[Paper account password reset](https://www.interactivebrokers.com/support/faq/content/change-password-paper-account-28229874):
log into the live Client Portal, then open **User menu → Settings → Account
Settings → Account Configuration → Paper Trading Account** and choose **Reset
Paper Trading Password**. Confirm the correct Paper username in the portal.

Update the password only in the protected env file selected by
`IB_TWS_ENV_FILE` (or `IB_GATEWAY_ENV_FILE` for Gateway); keep the file owner-only
and never put the value in Git, chat, screenshots, shell history, or command
output. Schedule the broker-container restart because it will disconnect the
Paper TWS/Gateway session. After restart, confirm the UI is in Paper trading
mode, the API reconnects, and the bridge still has both order-submission switches
off. Inspect any Paper orders in the broker UI; a restart does not establish
their status.

All new Paper submissions are temporarily blocked until broker account-value freshness
and account-wide FX exposure are independently verified. The local receipt time
of an account summary is not proof that its underlying values are current. Existing
orders are not canceled by this block; manage them in the broker UI.

OCA exit submission requires a one-use pair-specific approval and an exact
account/session/contract match. Both leg attempts are journaled before broker
effects. If either send or its acknowledgement is uncertain, the parent intent
remains unresolved and blocks retries; ETrader does not automatically retry or
cancel either leg. Reconcile both broker references in TWS/Gateway before any
operator recovery. Existing broker orders are not changed by this gate. The
source path remains blocked by the independent account-value and account-wide
FX gate until broker freshness and currency coverage are verified. Supervised
Paper verification and independent review are still required. See
[issue #319](https://github.com/excho0/ETrader/issues/319) and
[#311](https://github.com/excho0/ETrader/issues/311).

Production configuration requires `RISK_ALLOW_ORDERS_WITHOUT_QUOTE=false`. Keep
this explicit even for limit orders: an order price can estimate notional, but it
does not establish a current market or valid trading session.

## Create, encrypt, and verify bridge database backups

The repository includes a SQLite online-backup helper that writes a separate,
quarantined database, plus an OpenPGP helper that encrypts only a verified
quarantined backup. Each SQLite database is consistent on its own; sequential
backups of separate Paper and LIVE databases are not a cross-database atomic
snapshot. These commands do not select an off-host destination or replace a
restore rehearsal. Use a protected staging directory on an encrypted volume,
and obtain the encryption-capable recipient's full fingerprint and recovery
key through the organization's approved secret-handling process. Import only
the public encryption key on the backup host. Keep the private recovery key
separate from both this host and the uploaded backup.

From a trusted checkout, set `SOURCE_DIR` to the active bridge data directory
and `BACKUP_DIR` to a protected staging directory. This loop handles each
standalone `*.sqlite3` database separately, preserving Paper and LIVE files as
separate artifacts when both exist:

```sh
set -eu
umask 077
SOURCE_DIR=/path/to/active/bridge-data
BACKUP_DIR=/path/to/protected/encrypted-volume/etrader-backup-staging
BACKUP_RECIPIENT_FINGERPRINT=FULL_OPENPGP_FINGERPRINT
mkdir -m 0700 "$BACKUP_DIR"
found=false
for source in "$SOURCE_DIR"/*.sqlite3; do
  [ -f "$source" ] || continue
  found=true
  name="$(basename "$source")"
  quarantined="$BACKUP_DIR/$name.quarantined.sqlite3"
  encrypted="$BACKUP_DIR/$name.quarantined.sqlite3.gpg"
  python3 apps/ib-bridge/scripts/quarantined_backup.py "$source" "$quarantined"
  python3 apps/ib-bridge/scripts/encrypt_backup.py \
    "$quarantined" "$encrypted" --recipient "$BACKUP_RECIPIENT_FINGERPRINT"
  sha256sum "$encrypted" > "$encrypted.sha256"
done
[ "$found" = true ]
```

Before upload, decrypt each artifact to a new temporary file in the protected
staging directory using the independently held recovery key. Verify the
quarantine metadata without printing database rows:

```sh
verify="$BACKUP_DIR/verify.sqlite3"
gpg --batch --no-tty --decrypt --output "$verify" "$encrypted"
python3 - "$verify" <<'PY'
import sqlite3
import sys
from pathlib import Path

path = Path(sys.argv[1]).absolute()
with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
    assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
    assert db.execute('SELECT phase FROM execution_guard WHERE slot=1').fetchone() == ('unknown',)
    assert db.execute('SELECT quarantine FROM etrader_backup_info').fetchone() == ('broker_reconciliation_required',)
print('integrity and quarantine verified')
PY
rm -- "$verify"
```

Upload only the encrypted artifact and checksum file to the approved off-host
destination. After downloading them back, run `sha256sum --check` on each
checksum file and rehearse restoration into an isolated data directory. Never
restore these files over the active database: quarantine deliberately requires
broker reconciliation before execution can resume. Apply the organization's
retention and access-control policy to the remote copy. Do not delete the local
staging copy until the remote copy and restore rehearsal both pass.

A copy on another local disk is a second local copy, not an off-host backup.
This optional backup procedure is a recovery recommendation, not a deployment
gate for this installation; document the accepted recovery risk if skipped.

## Cross-process execution guard

Paper order submission, reduction, position close and cancellation paths acquire a durable execution guard before evaluating account and position risk. The guard is stored in the bridge SQLite database and paired with a POSIX liveness lock file. Database transactions end before broker I/O; guard ownership and database identity are checked again at broker side-effect boundaries.

This coordinates only updated bridge processes that share the same reliable local SQLite database and lock-file semantics. Upgrade all workers together. Separate databases, older bridge processes, other broker API clients, manual TWS/Gateway activity, broker-side races, and network or distributed filesystem behavior are outside this guarantee. The guard does not establish freshness or completeness of broker account observations. Order replacement remains disabled, and OCA submission remains blocked pending its separate risk and recovery controls.

A process exit can leave a durable guard. Do not delete the database row or lock file manually. Use the authenticated guard status diagnostic to inspect its phase and unresolved submission intents. Recovery is limited to an inactive `pre_effect` guard when the liveness lock can be acquired and there are no unresolved intents; the recovery is written to the audit log. The operator label is self-reported.

Treat `effect_possible`, unknown or legacy phases, a changed or missing lock, and any unresolved intent as manual investigation. Reconcile broker orders, executions, account and position state before any recovery decision, and keep submissions blocked until the outcome is independently understood. A missing broker record does not prove that an order was never accepted.

## Broker startup synchronization limits

The pinned `ib_async` startup path accepts only bounded initial observations.
The bridge caps each of these callback streams at 2,000 rows: positions,
portfolio updates, open orders, completed orders, account values and
multi-account updates. It also caps their combined callback count at 5,000,
limits each retained record to 8,192 characters and 100 items per collection,
and rejects wire records over 512 fields or 8,192 characters. Exceeding a
limit fails the connection attempt before accepting the partial startup state.

Each startup request uses `IB_CONNECT_TIMEOUT_SECONDS` (10 seconds by
default). A timeout, callback error, overflow, or broker-object change prevents
the bridge from declaring the connection ready. Automatic execution-history
startup loading is disabled because it retains unbounded history in the shared
broker cache; execution observations use the separate bounded observer and
require a reserved `IB_EXECUTION_OBSERVER_CLIENT_ID`.

When `IB_READ_ONLY=true`, `ib_async` does not request open or completed orders
as part of its startup synchronization. Query open orders explicitly after
connection and reconcile them with broker state; an empty startup cache does
not prove that no orders exist. Order visibility is limited to the active IB
API session.

These controls bound selected startup callbacks and records. They do not prove
that the entire broker connection, transport buffers, later observations or
all library caches have a global memory bound. If startup fails at a limit,
keep order submission disabled, inspect broker state and the sanitized
connection error, then verify the expected Paper callback volume before
changing any cap. Do not treat a healthy startup as proof of order safety or
broker-data completeness. The running deployment must be migrated and checked
separately; editing this runbook or the `dev` branch does not change it.

## Diagnose IBKR market-data entitlement failures

An unavailable or delayed quote is not a zero-price quote. If IBKR reports an
entitlement error (for example, error 10089), check the data subscription and
API acknowledgement for the exact username logged into TWS or IB Gateway. A
quote visible in the trading platform does not by itself prove that the same
feed is licensed for API use; exchanges can distinguish on-platform and
off-platform data.

1. Sign in to the IBKR Client Portal as the username used by the running TWS or
   Gateway session. Open **Settings → Market Data Subscriptions** and check
   that the required region, product and live/delayed service is active for
   that username. Review IBKR's [Market Data API Acknowledgement](https://www.interactivebrokers.com/docs/market-data/compliance/api-acknowledgement)
   so that this username is authorized to request data through the API. After
   changing the acknowledgement or subscription, log out of active IBKR
   platforms and sign in again before retesting.
2. Check the **Paper username separately**. Market-data subscriptions are
   provisioned per username. Either subscribe that user where eligible or
   confirm that it is linked to the intended live user's market-data sharing
   arrangement. IBKR documents that one live user may share with one Paper
   user, and that TWS/Gateway sessions must run on the same machine for this
   sharing path. Do not infer Paper API entitlement from the live platform's
   quote display.
3. Check API connectivity separately from data entitlement: confirm that the
   selected TWS/Gateway session allows socket API clients, that the bridge is
   pointed at the intended Paper or live host and port, and that the session's
   API read-only policy matches the approved phase. API connectivity does not
   grant market-data or trading permissions; market-data access does not grant
   order permissions.
4. Use ETrader's read-only quote path to confirm whether the response is
   `live`, `delayed` or `unavailable`. Resolve entitlement errors with IBKR's
   Client Portal or Market Data support. Do not disable read-only mode, infer a
   price from an error, or treat delayed data as live data to make a check pass.

See IBKR's [Market Data & Users](https://www.interactivebrokers.com/docs/market-data/market-data-users),
[TWS Data vs API Data](https://ibkrcampus.com/docs/general/market-data-subscriptions/tws-data-vs-api-data),
and [General API FAQ](https://www.interactivebrokers.com/support/faq/articles/general-api-629297841)
for the current subscription, Paper-sharing, and API-data requirements. These
requirements are account- and username-specific; a successful contract lookup
or connection handshake does not establish quote entitlement.

## Test before connecting a live account

1. Run the automated tests and lint, then complete a paper-account smoke test of
   reads, approvals, submissions, modifications, cancellations, fills, exits,
   reconnection and restart recovery. Reconcile local state with the broker.
2. Confirm market data permissions and whether quotes are live or delayed. Verify
   portfolio values, currency conversion, position sizing and every configured
   limit against the broker using representative multi-currency cases. IBKR's
   [account summary definition](https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary)
   describes `GrossPositionValue` in terms of stock and equity-option positions;
   it is not a complete FX exposure measure. Nonzero observed FX positions block
   the order risk guard. FX cash balances and broker position completeness still
   require independent valuation and reconciliation, even when no FX position is
   observed. For a redacted diagnostic from a disposable, uniquely identified
   Paper API client, configure the Paper endpoint, select an unused nonzero
   `IB_CLIENT_ID`, set `IB_TARGET_MODE=paper`, `IB_READ_ONLY=true`,
   `ALLOW_PAPER_ORDERS=false`, `ALLOW_LIVE_ORDERS=false` and
   `ENABLE_PAPER_MARGIN_PREVIEW=false`, `RISK_ALLOW_ORDERS_WITHOUT_QUOTE=false`, then run
   `uv run python -m scripts.paper_fx_ledger_probe` from `apps/ib-bridge`.
   It issues a separate `$LEDGER:ALL` request and reports
   only callback counts; aggregate rows, missing tags and a successful request
   do not establish account ownership, complete balances, valuation or permission
   to trade. The script cancels its subscription and disconnects afterward.
3. Review daily exposure, concurrent submissions, order modifications and all
   bypass paths. Test failure cases, missing data and restart recovery. Establish
   monitoring and alerting for disconnects, errors, orders, fills and risk blocks.
4. Verify account permissions and identify the exact live account in IBKR. Have an
   operator available at TWS or Gateway to inspect and cancel orders if needed.

## Connect live in read-only mode

The following is for observing the account, not enabling real orders:

1. Log in to the **live** IBKR session in the selected TWS or Gateway backend and
   enable its API in read-only mode. Complete any IBKR authentication prompts in
   the broker UI; never share passwords or authentication codes with an agent.
2. In the bridge runtime environment set `IB_TARGET_MODE=live`,
   `IB_READ_ONLY=true`, `ALLOW_LIVE_ORDERS=false`, `ALLOW_PAPER_ORDERS=false`,
   `ENABLE_PAPER_MARGIN_PREVIEW=false` and
   `RISK_ALLOW_ORDERS_WITHOUT_QUOTE=false`. Use an explicit live target, not
   `auto`. Configure
   the correct host and live port for the chosen backend. With Compose-managed
   TWS, the bridge connects to `ib-tws:7498`; the host loopback port `7496` maps
   to that container port. For a host TWS session, the usual live API port is
   `7496`. Verify the actual TWS API setting and Docker port mapping. Do not run
   the paper and live broker backends together
   unless their routing is deliberately isolated and verified.
   The production overlay forces Paper mode, so include the dedicated
   `docker-compose.live-readonly.yml` overlay instead of editing order switches.
   First resolve the current production blockers and complete the Paper
   hardening migration. After an operator has selected the authenticated live
   IBKR session and confirmed the broker API itself is read-only, validate and
   recreate only the bridge:

   ```sh
     compose=(sudo docker compose --project-directory . \
     --env-file /etc/etrader/production.env \
     -f docker-compose.yml -f docker-compose.production.yml \
     -f docker-compose.live-readonly.yml \
     --profile mcp --profile tws)
   "${compose[@]}" config --quiet
   "${compose[@]}" up -d --no-build --force-recreate ib-bridge
   ```

   Use `--profile gw` when the configured broker is IB Gateway. Do not recreate
   TWS/Gateway in this step; it can interrupt the login session and require
   interactive authentication. The overlay must resolve to live mode,
   `IB_READ_ONLY=true`, and both order switches `false` before it is applied.
3. After bridge recreation, check that the authenticated diagnostics endpoint
   `/api/v1/health/details` reports
   `connected=true` and `connected_mode=live`, then independently verify the
   account identifier in the IBKR UI. Check account currency, balances, positions
   and open orders against the broker. Do not treat a configured port alone as
   proof of the account identity or mode. A `ready` diagnostic describes only
   a stable broker connection and account observation; it is not approval to trade
   or proof that the deployment and risk controls are production-ready.
4. Resolve any mismatch, missing valuation or unclear quote freshness before
   proceeding. Live submission remains disabled until the risk-control and
   operational reviews above are complete and a separately reviewed implementation
   exists. Current code hard-blocks live orders even if `ALLOW_LIVE_ORDERS` is true;
   changing this flag alone cannot enable them.

## Incident response

If connectivity, order state or account identity is uncertain, stop issuing new
orders. Inspect and, when necessary, cancel orders in the broker UI; the bridge
may be disconnected or lack visibility of orders from another session. Confirm
the broker's positions and order states before restarting automation. Preserve
logs and relevant database backups for investigation without publishing secrets.
