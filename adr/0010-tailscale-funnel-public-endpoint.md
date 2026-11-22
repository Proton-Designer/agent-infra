# ADR 0010: Tailscale Funnel instead of Cloudflare Tunnel for the public MCP endpoint

Status: Accepted (2026-11-22, Ayman). Supersedes the Cloudflare part of ADR 0006.

## Decision
The public MCP endpoint (the hub's separate public app on 127.0.0.1:8720, Phase 4) is published with **Tailscale Funnel** on the Mini's stable `https://<mini>.<tailnet>.ts.net` name (port 443). Funnel forwards ONLY 127.0.0.1:8720. The private app (:8700: dashboard, REST, admin, full MCP) and brain-mcp stay tailnet-only through **Tailscale Serve** on a different port (8443) and are never funnelled. No domain is bought; Cloudflare is not used.

## Why
- Ayman declined buying a domain. Cloudflare quick tunnels (`trycloudflare.com`) get a new random URL on every restart, which breaks every connector and invalidates OAuth (issuer and audience are the URL); Cloudflare documents them as testing-only.
- Funnel gives a free, stable public HTTPS name and needs no extra component: Tailscale is already required for private access (ADR 0006).
- The public app does not rely on an edge identity layer: it is an OAuth 2.1 resource server + authorization server with owner approval on the dashboard, public/external tiers only, audience-bound tokens, rate and size limits (docs/runbooks/phase4-public-endpoint.md).

## Consequences
- No Cloudflare Access in front: the MCP-layer auth is the only gate. Keep the public route allowlist (everything else 404) and the tier/audience checks; the red-team tests stay mandatory.
- tailscaled connects from loopback for both Serve and Funnel, so the peer address proves nothing; proxy-origin detection must use the headers Funnel sets, not CF-Connecting-IP only.
- The public name reveals the tailnet name. Funnel bandwidth is limited (ample for MCP traffic).
- Funnel ports are 443/8443/10000 only; one port = one exposure, so private Serve must never share the funnelled port.
- Exposure config lives in a script in the repo (reproducible, ADR 0009), with a check that fails if anything other than 127.0.0.1:8720 is funnelled.
