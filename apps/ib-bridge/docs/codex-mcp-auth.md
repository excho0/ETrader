# Staging Codex MCP read authentication

The running bridge and clients do not automatically adopt this configuration.
Before any migration, inventory clients, take and independently verify a fresh
protected backup, arrange rollback and select a maintenance window. Keep Paper
order submission and LIVE disabled until their separate gates are satisfied.

On Linux, provision a dedicated **read-scope** token from the bridge's agent credential in
an owner-only directory (`0700`) and a regular, single-link owner-only file
(`0600`). Do not put a token in the command, configuration, shell history, logs,
or repository. The helper rejects relative paths, symlinks, hard links,
non-regular files, unsafe permissions, malformed credentials and oversized input.
A user or privileged process able to read the token file can still use it.

For a *local* streamable HTTP MCP server, the Codex configuration supports a
header helper. Install the reviewed helper at a stable, owner-controlled absolute
path, then stage an entry such as:

```toml
[mcp_servers.etrader]
url = "http://127.0.0.1:8040/mcp/"
http_headers_helper = "/absolute/path/to/python3 /absolute/path/to/codex_mcp_header_helper.py /absolute/path/to/read-token"
```

Replace each placeholder with the appropriate absolute path. The helper emits an
Authorization header to its caller; treat its standard output as secret. OAuth
or an explicit bearer token may take precedence over this helper. See the
[Codex configuration reference](https://developers.openai.com/codex/config-reference/).

Test a fresh Codex MCP connection against an isolated authenticated bridge:
verify anonymous requests fail, the read credential can initialize and read,
and execution attempts fail. Confirm all legitimate clients and broker session
state before replacing the running bridge; preserve the previous configuration
and image for rollback. Existing sessions may retain old connections, so a
successful standalone HTTP test is not proof of the desktop client's migration.
Do not apply the fragment to an unauthenticated bridge as a claim of security.
