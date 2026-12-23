# Install ETrader on standard Linux

You do not need NixOS to run ETrader. On Ubuntu, Debian, Fedora, or another
standard Linux distribution, Docker Compose runs the bridge and an IBKR Paper
backend as containers. Use your distribution's supported Docker Engine and
Compose plugin installation instructions before continuing.

This guide is for a local or single-host **Paper** setup. It keeps the bridge
read-only by default and does not enable LIVE trading.

## 1. Get the project and local configuration

```sh
git clone https://github.com/excho0/ETrader.git
cd ETrader
cp .env.example .env
cp ib-gateway.env.example ib-gateway.env
cp apps/ib-bridge/.env.example apps/ib-bridge/.env
```

Edit `ib-gateway.env` with the IBKR **Paper** login and replace its example VNC
password. Keep `TRADING_MODE=paper` and `TWS_READ_ONLY_API=yes`.

Edit `apps/ib-bridge/.env` and replace the example agent and execute tokens with
two different random values. Keep authentication enabled and leave Paper order
submission disabled until the account and risk checks are complete. Keep these
files private; never commit them or paste their contents into a ticket or chat.

## 2. Start the Paper stack

```sh
docker compose --profile gw --profile mcp up -d --build
docker compose ps
docker compose logs -f ib-gateway ib-bridge
```

On first startup, review Gateway's one-time login prompt through its VNC
interface on port `5900`. The Compose file binds the bridge, broker API, and
VNC ports to host loopback by default. Keep them off the public internet.

Check the bridge locally:

```sh
curl -i http://localhost:8040/api/v1/health
```

The REST docs are at `http://localhost:8040/docs`; the MCP endpoint is
`http://localhost:8040/mcp/`. Stop the stack with
`docker compose down --remove-orphans`. The default persistent state is stored
under `data/` in the checkout.

## 3. Choose TWS instead of Gateway

If you want the IBKR Trader Workstation container, configure `ib-tws.env` from
`ib-tws.env.example`, set `READ_ONLY_API=yes`, replace the example
`RDP_PASSWORD` with a private desktop password, and start the TWS profile:

```sh
cp ib-tws.env.example ib-tws.env
docker compose --profile tws --profile mcp up -d --build
```

Stop the active broker backend before switching between Gateway and TWS.

## Local setup versus Production

For a local Paper setup, the private `.env` files and Compose commands above are
enough; `/etc/etrader` is not required. A hardened single-host Production
deployment uses a root-owned environment file, a pinned and verified image,
system service management, and additional preflight and recovery checks. Those
steps are deliberately separate because they change the host's service and
data layout. A ready-to-install systemd unit for a standard Linux host is at
[`infra/systemd/etrader-compose.service`](../infra/systemd/etrader-compose.service).
It expects the checkout at `/srv/etrader`, the protected Compose interpolation
file at `/etc/etrader/production.env`, and the TWS profile. Install and enable it
only after completing the [Production runbook](production-runbook.md) and its
[Paper migration procedure](paper-security-migration.md); installing the unit
does not perform the migration preflight or make the active deployment safe.

ETrader is still under active development and is not ready for LIVE order
submission. A successful install or healthy connection does not establish
account identity, data entitlements, complete risk controls, or permission to
trade. See the [readiness roadmap](../ROADMAP.md).
