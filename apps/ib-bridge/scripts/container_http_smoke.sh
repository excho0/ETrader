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
uvicorn app.main:app --host 0.0.0.0 --port 8040 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
ready=false
for attempt in $(seq 1 30); do
    if curl --fail --silent --output /dev/null http://127.0.0.1:8040/api/v1/health; then
        ready=true
        break
    fi
    sleep 0.2
done
[ "$ready" = true ]
base=http://127.0.0.1:8040/api/v1/trading
[ "$(curl --silent --output /dev/null --write-out '%{http_code}' "$base/instruments/supported")" = 401 ]
[ "$(curl --silent --output /dev/null --write-out '%{http_code}' -H "Authorization: Bearer $AUTH_AGENT_TOKEN" "$base/instruments/supported")" = 200 ]
[ "$(curl --silent --output /dev/null --write-out '%{http_code}' -X POST -H "Authorization: Bearer $AUTH_AGENT_TOKEN" "$base/orders/cancel-all")" = 403 ]
printf '%s\n' 'Isolated non-root HTTP smoke passed'
