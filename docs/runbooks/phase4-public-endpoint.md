# Runbook: the public MCP endpoint (Phase 4, TASK-022)

A separate ASGI app inside the hub process on **127.0.0.1:8720** (`HUB_PUBLIC_PORT`), off unless
`HUB_PUBLIC_ENABLED=true`. It is the ONLY thing the Cloudflare tunnel forwards (NU-9). The private
app on :8700 (dashboard, REST, full MCP, /internal) is never exposed.

## Paths (everything else is 404)
| Path | What |
|---|---|
| `POST /mcp` | hub tools, **reduced set** (public/external tiers) |
| `POST /brain/mcp` | narrow proxy to brain-mcp (:8710); its own per-token rules still apply (no `read_content` for public tokens) |
| `GET /.well-known/oauth-protected-resource`, `.../mcp`, `.../brain/mcp` | RFC 9728 Protected Resource Metadata |

## Authorization (spec checked 2026-11-21)
Follows the MCP authorization specification **2026-07-28**
(<https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization>; `latest` serves the same text):
OAuth 2.1 resource server; MCP servers MUST publish Protected Resource Metadata (RFC 9728); a missing or invalid
token gets `401` + `WWW-Authenticate: Bearer resource_metadata="<url>", scope="<scopes>"`; the token travels only in
the `Authorization` header, never the query string; the server MUST validate the token was issued for it (audience,
RFC 8707). Dynamic Client Registration is deprecated there in favour of Client ID Metadata Documents (the
authorization server, TASK-023, handles that).
Beyond the spec: only `public`/`external` identities are accepted (an `owner`/`local` token gets the same 401 and
an `auth.deny tier_not_public` audit row); tokens carry an optional `audience` (`tokens.audience`): an
audience-bound token works ONLY on the resource it names, and is refused on the private endpoints. Static
per-agent tokens (no audience) work on both for public/external identities (the "static header keys" first step).
Per-agent rate limit (`HUB_PUBLIC_RATE_PER_MIN`, default 60), 64 KB body cap, Host must be the public host or loopback.

## Settings (`.env.example`)
`HUB_PUBLIC_ENABLED` · `HUB_PUBLIC_PORT` (8720) · `HUB_PUBLIC_BASE_URL` (https origin, e.g. `https://agents.example.com`) ·
`HUB_PUBLIC_AUTHORIZATION_SERVERS` (default: the base URL itself, where TASK-023's AS lives) · `HUB_PUBLIC_RATE_PER_MIN` ·
`HUB_PUBLIC_MAX_BODY_BYTES` · `HUB_PUBLIC_BRAIN_URL` (http://127.0.0.1:8710/mcp, empty = no brain proxy).

## Verify
`uv run pytest tests/public` (route allowlist, PRM documents, 401 shape, tier/audience, reduced tools, limits, a real
uvicorn start). Live (after NU-9): `curl -si https://<host>/mcp` shows the 401 + resource_metadata;
`curl -s https://<host>/.well-known/oauth-protected-resource/mcp`; `curl -si https://<host>/v1/agents` is 404.
Known limits: the root PRM document describes the `/mcp` resource; the brain proxy is a second connector URL.

## Audience binding reaches every resource (review of 5c39173)
`POST /v1/auth/introspect` takes the `resource` the caller serves and returns the token's `audience`: a token bound
to an audience is active ONLY for that resource; audience-less (static) tokens stay active for their tier. brain-mcp's
private listener asks with no resource (audience-bound tokens are refused there); the hub's public proxy adds
`X-Hub-Resource: <origin>/brain/mcp` plus `X-Hub-Proxy-Key` (the brain service token, from
`HUB_BRAIN_SERVICE_TOKEN_FILE`), and brain-mcp believes the resource header only with that key (tailscaled and
cloudflared both connect from loopback, so the peer address proves nothing). Without the key file the proxy adds no
assertion and audience-bound tokens fail closed at brain-mcp.

## Until the authorization server is on (TASK-023, `HUB_PUBLIC_OAUTH_ENABLED`)
`authorization_servers` is `[]` and connectors that need the OAuth discovery flow (claude.ai/ChatGPT custom
connectors) cannot connect: only clients that let you set a static `Authorization: Bearer <per-agent token>` header
work (hub: `hub agent create <id> --kind <kind> --tier public`). Bare `/.well-known/oauth-protected-resource`
describes the origin (RFC 9728); `/mcp` and `/brain/mcp` have their own documents. Loopback Host names are accepted
only from loopback peers that did not come through the tunnel (no X-Forwarded-For / CF-Connecting-IP).
