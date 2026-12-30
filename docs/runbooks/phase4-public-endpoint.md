# Runbook: the public MCP endpoint (Phase 4, TASK-022)

A separate ASGI app inside the hub process on **127.0.0.1:8720** (`HUB_PUBLIC_PORT`), off unless
`HUB_PUBLIC_ENABLED=true`. It is the ONLY thing Tailscale Funnel publishes (ADR 0010; Cloudflare Tunnel is not used). See "Publishing it with Tailscale Funnel" below. The private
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
Per-agent rate limit (`HUB_PUBLIC_RATE_PER_MIN`, default 60), 64 KB body cap, Host must be the public host (loopback Host names only with `HUB_PUBLIC_ALLOW_LOOPBACK=true`: set it temporarily for a local `curl http://127.0.0.1:8720` smoke test, then unset it).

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
tailscaled connects from loopback for Serve and Funnel alike, so the peer address proves nothing). Without `HUB_BRAIN_SERVICE_TOKEN_FILE` (or
with a loose-mode file) the proxy adds no assertion, so **audience-bound brain tokens fail closed** at brain-mcp.

## Until the authorization server is on (TASK-023, `HUB_PUBLIC_OAUTH_ENABLED`)
`authorization_servers` is `[]` and connectors that need the OAuth discovery flow (claude.ai/ChatGPT custom
connectors) cannot connect: only clients that let you set a static `Authorization: Bearer <per-agent token>` header
work (hub: `hub agent create <id> --kind <kind> --tier public`). Bare `/.well-known/oauth-protected-resource`
describes the origin (RFC 9728); `/mcp` and `/brain/mcp` have their own documents. Loopback Host names are accepted
only when `HUB_PUBLIC_ALLOW_LOOPBACK=true` (off in production) and only from loopback peers that did not come through Funnel or any proxy (none of `hub.auth.limiter.PROXY_HEADERS`: X-Forwarded-For/-Host/-Proto, Forwarded, Tailscale-Funnel-Request, CF-Connecting-IP, ...).

## The authorization server (TASK-023, `HUB_PUBLIC_OAUTH_ENABLED=true`)
Spec: MCP authorization 2026-07-28 (authorization, authorization-server-discovery and client-registration pages).
OAuth 2.1 authorization code + **PKCE S256 only**; public clients only (no secrets); clients register with a **Client ID
Metadata Document** (`client_id` = an https URL, fetched SSRF-safely: https/443 only, no IP literals, the host must
resolve ONLY to public addresses and the connection is pinned to that address, no redirects, 5 s, 16 KB, JSON, the
document's `client_id` must equal the URL, `redirect_uris` must be https or loopback http, `redirect_uri` must match
exactly). Dynamic Client Registration is deliberately not offered (deprecated in this spec). Endpoints on the public host:
`/.well-known/oauth-authorization-server` (RFC 8414), `/oauth/authorize`, `/oauth/token`, `/oauth/revoke` (RFC 7009),
`/oauth/poll`. `resource` (RFC 8707) may be the origin, `<origin>/mcp` or `<origin>/brain/mcp`; the token's audience is
the canonical resource. `iss` is returned on authorization responses (RFC 9207).

**Consent is out of band (what is feasible without an IdP):** the owner never types credentials on the public host.
`/oauth/authorize` shows the connector a waiting page with a 6-character approval code; the owner approves in the
PRIVATE dashboard (Connections panel: matches the code, picks scopes `hub:read/send/tasks`, `brain:read`, per-domain
`brain:read:<domain>`, and the connector kind), which creates (or re-uses) one `public`-tier agent per client (ADR 0009);
the waiting page then receives the code. Access tokens last 1 h, bound to the public resource; refresh tokens last 30 days
and ROTATE; see "How a sign-in ends" below. Revoke from the
dashboard (agent + all tokens + refresh) or by RFC 7009. Hashes only at rest; ≤20 pending requests; per-IP limits.
Proposal for later: a WebAuthn passkey on the public consent page if approving from off-tailnet is needed.
Known limits: the approval relies on the owner comparing the code and the client host; scopes granted are not narrowed
per token (they belong to the connector's agent).

### How a sign-in ends
One sign-in is one **family**: the refresh tokens descended from one approved request, and the access token issued with each. An
agent can hold several (hub and Brain address, a second device or account, a reconnect). Whatever ends one leaves the others alone
(`hub/oauth/families.py`):

| Reason | When |
|---|---|
| replay | a rotated refresh token, or a sign-in code, is used again: the server cannot tell the app from a thief (RFC 9700) |
| disconnected | the app signs out with its refresh token (RFC 7009); its access token stops at once |
| expired | not used for 30 days. An hourly check finds it; nobody has to try the token |
| superseded | "Finish move" closed the old shared address |
| closed | you closed an agent's new address before the move was finished |
| revoked | you revoked the agent in the dashboard |

- A token of a sign-in that is already over is refused with a plain 400 and changes nothing.
- One exception to "replay": a retry with the last rotated token, when nothing issued after it was ever used, is a lost response
  and only gets a fresh pair.
- **At the same moment**: a code used twice at once is a replay like any other: the first gets a pair, the second ends that
  sign-in, and you are told. Two refreshes with one token at once are the lost-response case: the later one in line gets the pair
  that works, the earlier pair is dead. There is no grace time. An app that keeps the dead pair ends its sign-in with the next use
  of it, and you are told where to reconnect: it can end, but never without a word.
- **You are told once, when the agent's LAST sign-in ends**: why, which personas went with it, and where to reconnect. The agent's
  card, and that of each persona behind it, says "Disconnected: reconnect in <app>" until there is a new sign-in. While another
  sign-in lives nothing is sent, except for a replay: that one is a line without a push, because it may mean a copied token.
- Sign-ins that ran out more than two days before the hub noticed (its first check on an old database, or after it was off) are one
  line for all of them, without a push. Revoking an agent yourself is not reported back to you. A sign-in that is about to run out
  is announced once, 5 days ahead, without a push.
- The Connections panel lists each live sign-in (address, since when, last refreshed) and the connector's last hub tool call. An
  app that refreshes but never calls is signed in and NOT working. An older sign-in cannot be ended on its own there: it runs out
  after 30 days without use, or sign out in that app.
- A client that registered itself keeps its registration for a year after its last use, and always while a sign-in of it lives. If its
  row is gone it must register again: it is never let in without its secret.
- "Finish move" (on an agent's page: "Retire the old way in") is refused until the agent has made a tool call through its own address. It is safe while the old connector is still switched on in the app: its refused refreshes cannot cut the new address.
  While a move is open, an agent counts as disconnected only when both ways in are gone. The move: [own-connections.md](own-connections.md).

### Live smoke test (TASK-066)
`HUB_TOKEN_ADMIN=<owner token> scripts/oauth-smoke.sh [--base https://<host>] [--keep]`, run on the Mini, proves the connector path without Ayman connecting anything: discovery, a test client `oauth-smoke-<marker>`, authorize with PKCE, approval through the private dashboard route (what the Security page does), token, then over the PUBLIC `/mcp`: tools/list (public-tier tools only), whoami (tier public, only the approved scopes) and one DM to ayman, then revoke and a 401 check. There is no Dynamic Client Registration (clients are Client ID Metadata Documents): by default the script seeds the test client into the hub's client cache (`--db`, default the production hub.db), which skips only the document fetch; pass `--client-id https://host/client.json` with a document you host to exercise the real fetch. Exit 0 pass, 1 a check failed, 2 setup. Nothing secret is printed. Without `--keep` it revokes the connection and removes the seeded client.

### Rate limits and pending caps (review of 7e1b91a)
Separate per-IP budgets: authorize 10/min, token 30/min, revoke 30/min; polling is limited per REQUEST id (40/min, the page
polls every 2 s) plus 240/min per IP, and a 429 on poll is "slow down", never terminal (the page backs off and retries).
Pending requests are capped per client (3) and per IP (5) with the OLDEST evicted, plus a global 50. The client-metadata fetch
has a 10 s overall deadline, at most 4 in flight, and a local-TLS test proves the certificate is checked against the
client_id host name while connecting to the pinned address. A client whose name or redirect URIs differ from what the owner
approved shows "CHANGED" with old vs new redirect URIs and needs a confirmation tick. The consent card shows the client host
first, the self-declared name second, and says the 6-character code is a confusion check, not authentication.
Still to do on the Mini once Funnel is live (NU-1): one live check of a real client's metadata URL over Funnel.

## Publishing it with Tailscale Funnel (ADR 0010, TASK-032)
No domain, no Cloudflare. Funnel gives the Mini a stable public name `https://<mini>.<tailnet>.ts.net` (port 443) that forwards
ONLY `http://127.0.0.1:8720`. The private app (:8700) and brain-mcp (:8710) are exposed to the tailnet only, by Tailscale Serve on
port **8443** (`/` -> the hub, so the dashboard's absolute redirects such as `/dashboard/login` work; `/brain` -> brain-mcp); 8443 is never funnelled. Funnel ports are 443, 8443 and 10000 only; one port is one exposure.

Prerequisites (Ayman, NU-1): Tailscale installed and logged in on the Mini, MagicDNS + HTTPS certificates enabled, Funnel allowed for the
node in the tailnet policy (`nodeAttrs` with `funnel`; the CLI prints the admin link if it is not).

0. On the Mini tailscaled runs in USERSPACE mode as a LaunchAgent (`integrations/launchd/install-tailscaled.sh`, custom socket, no TUN interface, no sudo); its CLI is `~/.local/bin/ts`. `scripts/tailscale-expose.sh` (and `prod.sh status`, and the hub's periodic check) use `$TAILSCALE_BIN`, else `~/.local/bin/ts`, else `tailscale` on PATH. The script only needs `status --json`, `serve status --json` and funnel/serve to `http://127.0.0.1:<port>`, which userspace tailscaled serves itself.
1. `scripts/tailscale-expose.sh apply --ssh --vnc` (the production flags: a bare `apply` closes the ssh/screen-sharing forwards) installs exactly: `tailscale funnel --bg --https=443 http://127.0.0.1:8720` and
   `tailscale serve --bg --https=8443 http://127.0.0.1:8700` (root) and `... --set-path=/brain http://127.0.0.1:8710` (it also removes an old `/hub` mount), then runs `check`, and prints the public base URL.
   It is idempotent and CHECKS FIRST: if the current exposure already violates the rules (a foreign funnel, an extra path, a wrong target) it refuses and changes nothing, telling you to run `off` / remove it. `scripts/tailscale-expose.sh off` removes what it installed, which includes EVERY serve handler on 8443 (`tailscale serve --https=8443 off`), foreign tailnet-only ones too.
2. `scripts/tailscale-expose.sh check` (also run by `scripts/prod.sh status`) exits 1 with `FAIL ...` if anything other than
   `<node>:443 -> http://127.0.0.1:8720` is funnelled: another port (8443, 10000), another path, another target (:8700, :8710, a
   directory), a TCP forward, or a funnel in a foreground session. `check --require` also fails (exit 3) when nothing is published.
3. In `prod.env`: `HUB_PUBLIC_BASE_URL=https://<mini>.<tailnet>.ts.net` (no trailing slash, exactly what `apply` printed),
   `HUB_PUBLIC_ENABLED=true`, `HUB_PUBLIC_OAUTH_ENABLED=true`; `scripts/prod.sh restart hub`.
4. Live checks from OUTSIDE the tailnet (phone on cellular, or any other network):
   - `curl -si https://<name>/.well-known/oauth-protected-resource` -> 200 JSON whose `resource` is that origin.
   - `curl -si https://<name>/mcp -X POST -d '{}'` -> 401 with `WWW-Authenticate: Bearer resource_metadata=...`.
   - `curl -si https://<name>/` , `/v1/agents`, `/dashboard`, `/healthz` -> 404 (only the public routes exist).
   - `curl -si https://<name>:8443/healthz` -> must NOT connect from outside the tailnet; from a tailnet device it answers.
   - `tailscale funnel status` shows only `443 -> http://127.0.0.1:8720`.

Header facts (checked against tailscale/tailscale `ipn/ipnlocal/serve.go`, 2026-11-22): for everything Serve or Funnel proxies,
tailscaled SETS `X-Forwarded-For` (the client address), `X-Forwarded-Host` and (over TLS) `X-Forwarded-Proto`, replacing any value the client sent;
for Funnel it also sets `Tailscale-Funnel-Request: ?1` and deletes client-supplied `Tailscale-User-*` headers. The hub therefore classifies a
request as proxied if ANY proxy header is present, never as a trusted loopback caller (auth-failure limiter, Host rules), and uses the rightmost
X-Forwarded-For entry only when it is a real non-loopback address (otherwise the source is `proxied-unknown`, rate limited like anyone).

The public app has no legitimate direct local caller: with `HUB_PUBLIC_ALLOW_LOOPBACK=false` (default; true only in tests/dev) it refuses loopback Host names and does not exempt a direct loopback peer from the failed-auth limiter, so a Funnel relay that ever lost its proxy headers gains nothing. Every `HUB_EXPOSURE_CHECK_INTERVAL_S` (default 6 h, only when the public endpoint is on) the hub runs `scripts/tailscale-expose.sh check` and posts ONE generic system message to #ops on failure (repeated at most daily, plus a "recovered" message). brain-mcp's `/internal/cache/clear` answers 404 to any proxied request (only the hub calls it, directly: keep `HUB_BRAIN_MCP_URL` on `http://127.0.0.1:8710`, never the Serve URL, or revocation cache clears silently 404). Live checks still owed (NU-1): with a real funnel and a curl that sends its own `X-Forwarded-For`, confirm the value, its position, `Tailscale-Funnel-Request`, and that client-supplied copies are replaced.

Cloudflare Tunnel bits (`CF-Connecting-IP` handling) are kept as harmless extra proxy markers; nothing here needs cloudflared.
Not verified live (Tailscale is not installed yet): the exact CLI output and the header set on a real Funnel request: re-check on first run.
