#!/bin/sh
# Run only inside a disposable --network none container with synthetic credentials.
set -eu
[ "$(id -u)" = 10001 ]
[ "$(id -g)" = 10001 ]
[ "${ENV:-}" = prod ]
[ "${AUTH_ENABLED:-}" = true ]
[ "${AUTH_AGENT_TOKEN:-}" = synthetic-agent-token-0123456789 ]
[ "${AUTH_EXECUTE_TOKEN:-}" = synthetic-execute-token-0123456789 ]
[ "${IB_TARGET_MODE:-}" = paper ]
[ "${IB_READ_ONLY:-}" = true ]
[ "${AUTO_CONNECT_ON_STARTUP:-}" = false ]
[ "${ALLOW_PAPER_ORDERS:-}" = false ]
[ "${ALLOW_LIVE_ORDERS:-}" = false ]
[ "${ENABLE_PAPER_MARGIN_PREVIEW:-}" = false ]
[ "${MCP_HTTP_LOCALHOST_AUTH_BYPASS:-}" = false ]
[ "${MCP_STDIO_AUTH_BYPASS:-}" = false ]
http_status() {
    python - "$1" "${2:-GET}" "${3:-}" <<'PYHTTP'
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

request = Request(sys.argv[1], method=sys.argv[2])
if sys.argv[3]:
    request.add_header("Authorization", f"Bearer {sys.argv[3]}")
try:
    with urlopen(request, timeout=2) as response:
        print(response.status)
except HTTPError as error:
    print(error.code)
PYHTTP
}
uvicorn app.main:app --host 0.0.0.0 --port 8040 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
ready=false
for attempt in $(seq 1 30); do
    if [ "$(http_status http://127.0.0.1:8040/api/v1/health)" = 200 ]; then
        ready=true
        break
    fi
    sleep 0.2
done
[ "$ready" = true ]
base=http://127.0.0.1:8040/api/v1/trading
[ "$(http_status "$base/instruments/supported")" = 401 ]
[ "$(http_status "$base/instruments/supported" GET "$AUTH_AGENT_TOKEN")" = 200 ]
[ "$(http_status "$base/orders/cancel-all" POST "$AUTH_AGENT_TOKEN")" = 403 ]
printf '%s\n' 'Isolated non-root HTTP smoke passed'
