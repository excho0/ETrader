<div align="center">
  <img src="assets/etrader-mark.png" alt="ETrader logo" width="112" height="112" />
  <h1>ETrader</h1>
  <p><strong>Your own bridge between trading agents and Interactive Brokers.</strong></p>
  <p>One controlled REST and MCP service for exploring accounts, market data, and trading workflows.</p>

  <p>
    <a href="https://github.com/excho0/ETrader/actions/workflows/bridge-ci.yml"><img src="https://github.com/excho0/ETrader/actions/workflows/bridge-ci.yml/badge.svg?branch=dev" alt="Bridge CI" /></a>
    <a href="https://github.com/excho0/ETrader/actions/workflows/codeql.yml"><img src="https://github.com/excho0/ETrader/actions/workflows/codeql.yml/badge.svg?branch=dev" alt="CodeQL" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License" /></a>
    <a href="ROADMAP.md"><img src="https://img.shields.io/badge/roadmap-in%20progress-orange" alt="Roadmap in progress" /></a>
  </p>
</div>

> [!CAUTION]
> **ETrader is under active development and is not ready for production or LIVE trading.** Start with a paper account. The bridge defaults to read-only and order submission is disabled. Do not connect real-money accounts for order execution.

## The short version

ETrader runs on infrastructure you control and gives compatible agents a consistent way to talk to IBKR. REST and MCP share one application-owned broker session, with explicit authentication and risk controls around the trading surface.

```text
Agent  ── REST / MCP ──>  ETrader bridge  ── IB API ──>  Gateway or TWS  ──>  Paper account
```

Gateway and Trader Workstation (TWS) are alternative broker backends. The bridge can run beside them in Docker Compose or directly on a host.

## What you can do

- Inspect account, position, order, and execution state through REST or MCP.
- Explore broker-supported contracts and request quotes and history, subject to IBKR permissions and market-data subscriptions.
- Preview and validate selected trading workflows behind explicit risk and authorization checks.
- Run the bridge with IB Gateway or TWS using Docker Compose, or use the provided NixOS modules.

Contract discovery does **not** mean every discovered product can be quoted or traded. Product, venue, market-data entitlement, and operation support vary; some execution paths and product-specific risk controls remain incomplete. See the [roadmap](ROADMAP.md) and [contract support work](https://github.com/excho0/ETrader/issues/18).

## Try it with Paper

For standard Linux installations, see the concise [Linux + Docker Compose
guide](docs/linux-compose-install.md). It explains how the local Paper setup
differs from the separately hardened Production deployment.

### 1. Prepare the local configuration

```sh
git clone https://github.com/excho0/ETrader.git
cd ETrader
cp .env.example .env
cp ib-gateway.env.example ib-gateway.env
cp apps/ib-bridge/.env.example apps/ib-bridge/.env
```

### 2. Set up Gateway and secrets

Edit `ib-gateway.env` with your **paper-account** login. Keep `TRADING_MODE=paper`, set `TWS_READ_ONLY_API=yes`, and replace the example VNC password. Keep all runtime `.env` files private; they are ignored by Git.

In `apps/ib-bridge/.env`, keep the paper, read-only, and order-disabled defaults. Replace both placeholder bearer tokens with different random values. For example, run this locally twice and use one output for each token:

```sh
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

The read token and execute token grant different access. Keep the execute token especially private. Never paste credentials into issues, logs, screenshots, or chat.

### 3. Start the stack

```sh
docker compose --profile gw --profile mcp up -d --build
docker compose ps
docker compose logs -f ib-gateway ib-bridge
```

On first startup, Gateway may need a one-time review through its VNC interface on port `5900`.

### 4. Check the bridge

```sh
curl -i http://localhost:8040/api/v1/health
```

Open [`http://localhost:8040/docs`](http://localhost:8040/docs) for the REST API. The MCP endpoint is `http://localhost:8040/mcp/`. Compose binds the bridge, Gateway API, and VNC ports to host loopback by default; do not expose broker or desktop ports to the public internet.

Stop the stack with `docker compose down --remove-orphans`. Persistent state remains in `data/` by default.

### Prefer TWS or an existing broker session?

For Compose-managed TWS, copy `ib-tws.env.example` to `ib-tws.env`, configure paper credentials, set `READ_ONLY_API=yes`, then start with:

```sh
docker compose --profile tws --profile mcp up -d --build
```

Stop the current backend before switching between Gateway and TWS. To run the bridge against an IB Gateway or TWS already on the host, configure `apps/ib-bridge/.env` for that endpoint and start the bridge directly:

```sh
uv --directory apps/ib-bridge sync
uv --directory apps/ib-bridge run uvicorn app.main:app --host 127.0.0.1 --port 8040
```

## Project map

| Path | What's inside |
| --- | --- |
| `apps/ib-bridge/` | FastAPI REST API, MCP server, broker integration, and risk controls |
| `docs/` | Deployment, security migration, and operational notes |
| `infra/nix/` | NixOS modules for the bridge stack and standalone Gateway |
| `docker-compose*.yml` | Local, production, and read-only LIVE configuration overlays |
| `ROADMAP.md` | Readiness status, milestones, and remaining exit criteria |

## Read this next

- [Production readiness roadmap](ROADMAP.md) — current progress and blockers.
- [Production runbook](docs/production-runbook.md) — deployment safeguards and verification steps.
- [Paper security migration](docs/paper-security-migration.md) — hardening an existing Paper setup.
- [Paper account update probe](apps/ib-bridge/docs/paper-account-update-probe.md) and [margin preview notes](apps/ib-bridge/docs/paper-margin-preview.md) — broker-specific behavior.
- [Open issues](https://github.com/excho0/ETrader/issues) · [Milestones](https://github.com/excho0/ETrader/milestones) · [Discussions](https://github.com/excho0/ETrader/discussions)

## Development

The bridge uses Python managed by `uv`. Root convenience scripts use Node.js and pnpm `10.16.1`.

On NixOS, enter `nix develop` before using the commands below. The dev shell
provides the native libraries needed by Python wheels such as NumPy.

```sh
pnpm run ib-bridge:setup
pnpm run ib-bridge:lint
pnpm run ib-bridge:test
pnpm run ib-bridge:build
```

Compose shortcuts include `compose:up`, `compose:up:mcp`, `compose:up:gw`, `compose:up:tws`, `compose:ps`, `compose:logs`, and `compose:down`. Use one broker backend at a time.

## Help improve it

Bug reports and pull requests are welcome. Include your operating system, Docker/Compose or Nix versions, the selected paper backend, and relevant **redacted** logs. Never include account credentials, tokens, account numbers, or unredacted trading data.

## License

ETrader's original project code is released under the [MIT License](LICENSE). Third-party images, libraries, and bundled components retain their own licenses.
