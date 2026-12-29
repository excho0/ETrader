"""Run an isolated, read-only Paper image canary. Never submits orders."""
import argparse
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import time
import warnings


def run_canary(image: str, revision: str, network: str, client_id: int, observer_id: int,
               expected_account: str | None = None) -> dict:
    if not re.fullmatch(r"ghcr\.io/excho0/etrader/ib-bridge@sha256:[0-9a-f]{64}", image):
        raise ValueError("A digest-pinned ETrader image is required")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("A full source revision is required")
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]+", network) or
            not all(type(i) is int and 0 < i < 2147483647 for i in (client_id, observer_id))
            or client_id == observer_id):
        raise ValueError("An explicit network and two distinct unused client IDs are required")
    if expected_account is not None and not re.fullmatch(r"DU[A-Za-z0-9]{4,62}", expected_account):
        raise ValueError("A valid independently confirmed Paper account is required")
    name = "etrader-paper-canary-" + secrets.token_hex(8)
    env = os.environ.copy()
    env.update(AUTH_AGENT_TOKEN=secrets.token_urlsafe(40), AUTH_EXECUTE_TOKEN=secrets.token_urlsafe(40))
    settings = dict(ENV="prod", AUTH_ENABLED="true", MCP_HTTP_LOCALHOST_AUTH_BYPASS="false",
                    MCP_STDIO_AUTH_BYPASS="false", IB_BROKER_BACKEND="tws", IB_TWS_HOST="ib-tws",
                    IB_TWS_PORT="7499", IB_TARGET_MODE="paper", IB_READ_ONLY="true",
                    ALLOW_PAPER_ORDERS="false", ALLOW_LIVE_ORDERS="false",
                    ENABLE_PAPER_MARGIN_PREVIEW="false", IB_CLIENT_ID=str(client_id),
                    IB_EXECUTION_OBSERVER_CLIENT_ID=str(observer_id), DATABASE_PATH="/tmp/etrader.sqlite")
    cmd = ["docker", "run", "-d", "--rm", "--name", name, "--network", network,
           "--read-only", "--tmpfs", "/tmp:rw,nosuid,size=64m,mode=1777",
           "--tmpfs", "/app/data:rw,nosuid,size=64m,mode=1777", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges"]
    for key, value in settings.items():
        cmd.extend(["-e", key + "=" + value])
    for key in ("AUTH_AGENT_TOKEN", "AUTH_EXECUTE_TOKEN"):
        cmd.extend(["-e", key])
    probe = """import json, os, urllib.request, urllib.error
headers={'Authorization':'Bearer '+os.environ['AUTH_AGENT_TOKEN']}
out={}
for path in ['health/details','trading/broker/reconcile','trading/instruments/supported']:
 req=urllib.request.Request('http://127.0.0.1:8040/api/v1/'+path,headers=headers)
 data=json.load(urllib.request.urlopen(req,timeout=12))
 if path=='health/details':
  out['health']={k:data.get(k) for k in ['status','connected','connected_mode','build_revision']}
  accounts=data.get('managed_accounts') or []
  out['account_count']=len(accounts)
  out['_managed_accounts']=accounts
 elif path.endswith('reconcile'):
  out['reconciliation']={k:data.get(k) for k in ['healthy','reconciliation_complete']}
 else: out['instrument_type_count']=len(data.get('supported_instrument_types') or [])
print(json.dumps(out))
"""
    try:
        # Docker may create the container before the CLI times out. Always
        # attempt cleanup of our randomly named container after this call.
        result = subprocess.run(cmd + [image], env=env, capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError("Canary container could not start")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            result = subprocess.run(["docker", "exec", name, "python", "-c", probe],
                                    capture_output=True, text=True, timeout=45)
            if result.returncode == 0:
                data = json.loads(result.stdout)
                health = data.get("health", {})
                if health.get("connected") and health.get("connected_mode") == "paper":
                    if health.get("build_revision") != revision or data.get("account_count") != 1:
                        raise RuntimeError("Canary revision or account count did not match")
                    # Compare in this process. Never pass the expected identity
                    # into Docker's persistent container configuration.
                    accounts = data.pop("_managed_accounts", None)
                    matched = expected_account is not None and accounts == [expected_account]
                    if expected_account is not None and not matched:
                        raise RuntimeError("Paper account did not match the independently supplied identity")
                    return data | {"independent_account_verified": matched, "authorizes_trading": False}
            time.sleep(2)
        raise RuntimeError("Paper connectivity was not verified before timeout")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("image", "revision", "network"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--client-id", type=int, required=True)
    parser.add_argument("--observer-id", type=int, required=True)
    parser.add_argument("--confirm-account", action="store_true",
                        help="Prompt privately for the Paper account independently verified in TWS")
    args = parser.parse_args()
    try:
        confirm = vars(args).pop("confirm_account")
        account = None
        if confirm:
            if not sys.stdin.isatty() or not sys.stderr.isatty():
                raise ValueError("A terminal is required for private account input")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                account = getpass.getpass("Independently verified Paper account: ")
        print(json.dumps(run_canary(**vars(args), expected_account=account)))
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError, getpass.GetPassWarning, EOFError) as exc:
        print(json.dumps({"status": "unavailable", "error_type": type(exc).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
