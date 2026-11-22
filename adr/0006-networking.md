# ADR 0006: Tailscale for private access, Cloudflare Tunnel for the public MCP endpoint

Status: Accepted (2026-11-20)

## Decision
Everything binds to localhost. Tailscale Serve exposes `/hub`, `/brain` and the dashboard to Ayman's devices (ACL by tag) [HUB-70]. Only when cloud-hosted agents need access (phase 4), a Cloudflare Tunnel exposes a separate public hostname with a reduced MCP tool set, Cloudflare Access, and MCP-layer auth [HUB-72][HUB-74].

## Why
Cloud connectors (claude.ai, ChatGPT, Gemini app, Perplexity, voice platforms) call from vendor clouds and need public HTTPS on 443 [HUB-76][INT §Summary]; local agents don't.

## Alternatives considered
- **Tailscale Funnel**: free, no domain needed, port 443, but beta, no identity layer, bandwidth-limited [HUB-71]. OK for a quick test only.
- **Port forwarding on the home router**: exposes the home IP, no auth layer. Rejected.
- **Anthropic MCP tunnels**: Enterprise-only [INT-16].
