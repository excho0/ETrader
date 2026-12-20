# Paper deployment hardening migration

This is a proposed, operator-coordinated migration, not a record that the
running system has been changed. It was written for an earlier deployment with
public host bindings and disabled authentication; that is not the current host
state. The 2026-12-15 checks found loopback-only bindings, enabled token
authentication, disabled localhost bypasses, and HTTP 401 for anonymous REST
and MCP initialization. Confirm current state with the
[production runbook](production-runbook.md) and a fresh privileged preflight
before choosing any rollout procedure. Do not use this procedure to enable
real-money orders.

This migration path intentionally leaves the bridge read-only and Paper order
submission off. The current policy also blocks Paper submissions pending
account-value freshness, complete FX coverage, and broker reconciliation; this
document does not remove those gates.

## Before the maintenance window

1. Review and merge the security and deployment changes, record the exact image
   digest and configuration to be deployed, and plan for clients to lose access
   when ports are restricted and authentication is enabled. Confirm an operator
   can use the broker UI directly throughout the window. Use a checkout of the
   approved `dev` commit and confirm `git rev-parse HEAD` equals the approved
   source revision; do not deploy from an unrelated or stale checkout.
2. Stop automated order generation. In the Paper broker UI independently inspect
   the account, open orders and positions; decide how outstanding orders will be
   managed during the window. Disconnecting the bridge does not cancel orders.
3. A consistent, encrypted, access-controlled backup is recommended for
   recovery, but the operator has waived it as a deployment blocker. If skipped,
   record that the current Paper database may not be recoverable after a failed
   migration. Never put account data or secrets in GitHub.
4. Generate distinct high-entropy agent and execution tokens with a trusted
   secret manager. Store them in a protected runtime file and stage the agent
   token in authorized readers. Give the execution token only to the designated
   operator; never put tokens in shell history, logs, PRs or chat. Keep a tested
   rotation procedure. Static bearer tokens have no independent audience claim;
   do not reuse them across services or environments.
5. Record the existing image digest, network configuration, environment-file
   locations and volume mappings without exposing secret values. Prepare a
   rollback configuration that keeps authentication enabled, both bypasses off,
   all broker and bridge ports restricted, and order submission disabled. A
   rollback must not automatically restore the old exposed configuration.

## Staged Paper rollout

### Why there are two data paths

`dataRoot` is the parent for the vendor-managed Gateway and TWS settings
directories; the NixOS module derives `IB_GATEWAY_DATA_DIR` and
`IB_TWS_DATA_DIR` from it. `bridgeDataDir` is separate and becomes
`IB_BRIDGE_DATA_DIR`, the bridge's SQLite state and application-log directory.
The bridge runs as UID/GID `10001:10001` by default, so this directory is
private to that service account and is not directly readable by the host login
unless an operator deliberately configures access.

The two paths may share a parent directory, but they have separate contents,
permission needs and migration lifecycles. For a regular Linux Compose deployment,
configure the equivalent `IB_GATEWAY_DATA_DIR`, `IB_TWS_DATA_DIR`, and
`IB_BRIDGE_DATA_DIR` values in the Compose environment. Keep the bridge path
service-owned (commonly under `/var/lib/etrader-ib-bridge`) and do not switch an
active database to a new path without stopping the writer, copying the SQLite
state consistently, and checking ownership before restart.

For NixOS deployments, the ETrader Compose module sets
`services.etrader.compose.bridgeDataDir` to `/var/lib/etrader-ib-bridge` by
default. `systemd-tmpfiles` creates that dedicated directory as mode `0700`
owned by the configured bridge UID/GID (`10001:10001` by default), and the
systemd unit passes the same path to Compose as `IB_BRIDGE_DATA_DIR`. This is a
new mount location; it does not copy the existing bridge database. Restore the
verified backup into this directory and confirm the restored files are
readable and writable by the candidate UID/GID before starting the bridge.
Do not point the option at the existing live directory: tmpfiles changes that
directory's owner and mode, and does not recursively change its contents.

1. Set the bridge to the explicit Paper target and selected broker with
   `IB_TARGET_MODE=paper`, `IB_BROKER_BACKEND=tws` for TWS or
   `IB_BROKER_BACKEND=gateway` for Gateway,
   `IB_READ_ONLY=true`, `ALLOW_PAPER_ORDERS=false`, `ALLOW_LIVE_ORDERS=false`,
   and `ENABLE_PAPER_MARGIN_PREVIEW=false`. Enable authentication and use the
   staged tokens;
   set both MCP bypass flags to `false`. Apply the reviewed loopback port
   bindings. For Compose-managed TWS, verify the bridge targets `ib-tws:7499`
   inside the private Compose network. In TWS, open Global Configuration → API
   → Settings, enable “ActiveX and Socket Clients”, verify the Paper socket
   port is 7499, and keep “Read-Only API” checked. These broker-side controls
   are separate from the bridge's `IB_READ_ONLY` and order-submission flags.
   See [IBKR's TWS API settings guide](https://www.interactivebrokers.com/docs/tws-api/doc/api-settings).
   For an external broker, verify its actual host, port and firewall
   separately. Production rejects the `auto` backend because it can connect
   to a different broker service than the one selected for the deployment.
2. Set `IB_BRIDGE_IMAGE` to the immutable CI-published image reference
   `ghcr.io/excho0/etrader/ib-bridge@sha256:<approved-digest>` and
   `IB_BRIDGE_ENV_FILE` to the protected runtime environment file. From the
   approved repository checkout, pull and recreate only the bridge:

   ```sh
   docker compose --profile mcp pull ib-bridge
   docker compose --profile mcp up -d --no-build ib-bridge
   ```

   Apply this during the maintenance window. The bridge disconnects from the
   broker during recreation; existing orders are not cancelled. Keep TWS or
   Gateway running and manage any orders in its UI. If the broker container also
   requires a configuration change, coordinate that separately because it can
   interrupt the broker session and require interactive sign-in.
3. Before recreating the bridge, run the candidate volume check from
   `apps/ib-bridge` on the host. It may still report blockers for the running
   configuration; resolve `candidate_data_dir_access_unsafe` before downtime:

   ```sh
   candidate_data_dir="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data/ib-bridge"}}{{.Source}}{{end}}{{end}}' etrader-ib-bridge)"
   sudo python3 apps/ib-bridge/scripts/deployment_preflight.py \
     --expected-revision "$APPROVED_BRIDGE_REVISION" \
     --candidate-image "$IB_BRIDGE_IMAGE" \
     --candidate-data-dir "$candidate_data_dir" \
     --bridge etrader-ib-bridge --broker etrader-ib-tws \
     --deployment-env-file /etc/etrader/production.env --broker-profile tws \
     --systemd-unit etrader-compose.service
   ```

   The preflight resolves the protected production Compose model in memory and
   checks its risk settings without printing tokens or account values. It
   verifies the digest-pinned candidate's revision and non-root UID/GID, then
   uses a disposable, network-isolated container to check
   read/write access to the data directory and existing entries without
   writing to them. After recreation, run the same command again to check the
   deployed revision and complete runtime configuration. The source label is
   self-reported, so deploy the exact CI-published digest as well. Use the
   actual broker container name if different. Resolve every reported blocker;
   the inspection does not prove firewall reachability, token strength or
   account identity.
4. Verify from the relevant host and client networks that unauthorized REST and
   MCP access is denied, an agent credential can perform intended reads, and an
   agent credential cannot invoke execution. Verify remote access is denied or
   limited to the explicitly approved private path. Consider Docker networks,
   reverse proxies and other API clients separately from host port bindings.
5. Reconnect read-only and independently confirm in the broker UI that the
   selected account is Paper and matches the bridge's observed account. Check
   open orders, positions and currency in both places without publishing values.
   Verify disconnect, restart and reconnection behavior, monitoring and alerts.
   A matching observation is not proof of complete broker reconciliation.

## Failure and rollback

If authentication, account identity, connectivity or order state is uncertain,
keep automation and submissions disabled. Use the broker UI to inspect and
manage any outstanding orders; do not assume the bridge can see or cancel them.
Preserve sanitized diagnostics and the protected backup for investigation.

Restore the previously recorded image only with the prepared restricted network
and authenticated, read-only configuration. Re-run the access, Paper identity
and order-state checks before restoring read clients. If safe rollback cannot be
verified, keep the bridge offline and manage the account directly in the broker
UI. Do not restore live or Paper execution merely to make a health check pass.

After a successful read-only migration, Paper execution still requires separate
review and broker-backed tests of the risk controls and recovery paths. Live
observation and its remaining prerequisites are described in the
[production runbook](production-runbook.md); real-money execution remains
blocked on the unresolved readiness work.

## Non-root bridge image and volume ownership

The proposed bridge image runs as numeric UID/GID `10001:10001`, rather than root.
Its image-local data directories are prepared for that identity, but a host bind
mount hides those directories and retains host ownership. Before recreating the
bridge, provision a **new** empty data directory for that identity or explicitly
plan a migration of the existing directory after stopping all writers and
reviewing the accepted recovery risk. Check the actual host's user-namespace mapping, ownership and mode;
container UID 10001 does not necessarily map to host UID 10001 in rootless or
user-namespace-remapped Docker. Do not recursively change ownership of an
unverified path. The broker's own data directories are separate and must not be
changed by this procedure.

Test read-only startup and the backup restore with the chosen mount and identity
before reconnecting. If the bridge cannot write its database or logs, keep
submission disabled and follow the prepared rollback. Replacing an image does
not cancel outstanding broker orders. This proposed change has not been applied
to the running deployment.

## Copying the existing bridge data to a new UID-owned directory

Use this copy procedure only if the selected data directory fails the
candidate's ownership, mode, or read/write preflight checks. On the current host,
`/home/void/.local/share/etrader/ib-bridge` is mode `0700`, owned by UID/GID
`10001:10001`; the 2026-12-15 candidate preflight passed its data-access check.
No data copy or path change is currently needed. Keep the original directory's
ownership unchanged. For a future migration that requires a new directory,
schedule a maintenance window and review the recovery risk before copying the
stopped bridge data into a separate target:

1. Record the active source mount and choose a new, empty target on the same
   host. Verify the target is on the intended filesystem and that Docker's user
   namespace maps container UID/GID `10001:10001` as expected. Stop only the
   bridge during the approved window and confirm no other process writes to the
   source.
2. Create the target with restrictive permissions, copy all data, and assign
   ownership only on the new target. Substitute the reviewed absolute paths;
   keep the source path unchanged:

   ```sh
   sudo install -d -m 0700 /path/to/new/etrader-ib-bridge-data
   sudo cp -a /path/to/current/etrader-ib-bridge-data/. /path/to/new/etrader-ib-bridge-data/
   sudo chown -R 10001:10001 /path/to/new/etrader-ib-bridge-data
   sudo chmod 0700 /path/to/new/etrader-ib-bridge-data
   ```

   Confirm that the copy contains no symlinks, sockets, devices or other special
   files. The comparison below intentionally rejects those entries.
3. With the bridge still stopped, run the normal preflight command with
   `--candidate-data-dir` set to the new target and add
   `--migration-source-dir` with the exact active source path. The preflight
   requires the bridge to be in Docker's `exited` state, mounts both directories
   read-only into a disposable container with no network, compares the complete
   relative path set and SHA-256 of every file, and probes the target using the
   candidate UID/GID. Look for `data_migration_copy_verified` and the absence
   of `candidate_data_dir_access_unsafe` or
   `data_migration_copy_unverified`. Other blockers are expected while the
   bridge is deliberately stopped and production settings remain unresolved;
   this copy check does not approve deployment.
4. Only after reviewing the report, update the protected environment file to
   point `IB_BRIDGE_DATA_DIR` at the new target. Retain the untouched source and
   verified backup through the rollback period. Start the bridge only within
   the approved window, then run preflight again **without**
   `--migration-source-dir` and complete the read-only Paper identity,
   connectivity, restart and order-state checks above. If any check fails,
   stop the bridge and follow the prepared rollback; do not enable submissions.

The read-only comparison proves that the two directories matched at the time
of inspection. It does not prove that the source remained unchanged during the
copy or that the candidate can safely start. Post-start checks remain required;
backup and restore drills are optional recovery measures for this deployment.
