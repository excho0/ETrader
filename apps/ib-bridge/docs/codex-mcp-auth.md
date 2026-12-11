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

## MCP resource binding

`MCP_HTTP_RESOURCE_SERVER_URL` is the canonical protected-resource URI the
bridge expects MCP HTTP clients to address. The static verifier associates both
configured bearer tokens with that URI, and the MCP auth middleware rejects a
token presented for a different resource. Configure the URI to match the URL
the client actually uses, including the public scheme, host and path when a
reverse proxy is involved; do not leave a loopback default when clients connect
through a different public endpoint.

These are opaque static bearer tokens, not per-client signed tokens with an
embedded `aud` claim. Resource validation binds the token to the configured MCP
resource at this server; it does not distinguish clients or limit use by the
token holder to a particular user. Keep the tokens secret, use the read token
for ordinary MCP access, and expose the execute token only to a separately
controlled client that needs order execution. The agent token currently also
has diagnostics and preview scopes, but does not have the execute scope.

The current auth tests verify the configured resource and reject an alternate
resource through the MCP SDK's resource check. They do not replace a fresh
HTTP-level client migration test after SDK upgrades; keep that and connected
deployment verification open under issue #202 and issue #12.

Test a fresh Codex MCP connection against an isolated authenticated bridge:
verify anonymous requests fail, the read credential can initialize and read,
and execution attempts fail. Confirm all legitimate clients and broker session
state before replacing the running bridge; preserve the previous configuration
and image for rollback. Existing sessions may retain old connections, so a
successful standalone HTTP test is not proof of the desktop client's migration.
Do not apply the fragment to an unauthenticated bridge as a claim of security.
