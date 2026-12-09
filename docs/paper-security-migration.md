# Paper deployment hardening migration

This is a proposed, operator-coordinated migration, not a record that the running
system has been changed. The existing deployment has been observed with public
host bindings and disabled authentication. Confirm its current state first.
Do not use this procedure to enable real-money orders.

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
3. Create a consistent, encrypted, access-controlled backup using SQLite's
   backup API or a stopped writer. Restore a copy in isolation and verify the
   restore without enabling execution. Record the recovery key and off-host
   destination separately; do not put account data or secrets in GitHub.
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

1. Set the bridge to the explicit Paper target with `IB_TARGET_MODE=paper`,
   `IB_READ_ONLY=true`, `ALLOW_PAPER_ORDERS=false`, `ALLOW_LIVE_ORDERS=false`,
   and `ENABLE_PAPER_MARGIN_PREVIEW=false`. Enable authentication and use the
   staged tokens;
   set both MCP bypass flags to `false`. Apply the reviewed loopback port
   bindings. For Compose-managed TWS, verify the bridge targets `ib-tws:7499`
   inside the private Compose network; for an external broker, verify its
   actual host, port and firewall separately.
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
   uv run python scripts/deployment_preflight.py \
     --expected-revision "$APPROVED_BRIDGE_REVISION" \
     --candidate-image "$IB_BRIDGE_IMAGE" \
     --candidate-data-dir "$candidate_data_dir" \
     --bridge etrader-ib-bridge --broker etrader-ib-tws
   ```

   The preflight verifies the digest-pinned candidate's revision and non-root
   UID/GID, then uses a disposable, network-isolated container to check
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
plan a migration of the existing directory after the verified backup and stop of
all writers. Check the actual host's user-namespace mapping, ownership and mode;
container UID 10001 does not necessarily map to host UID 10001 in rootless or
user-namespace-remapped Docker. Do not recursively change ownership of an
unverified path. The broker's own data directories are separate and must not be
changed by this procedure.

Test read-only startup and the backup restore with the chosen mount and identity
before reconnecting. If the bridge cannot write its database or logs, keep
submission disabled and follow the prepared rollback. Replacing an image does
not cancel outstanding broker orders. This proposed change has not been applied
to the running deployment.
