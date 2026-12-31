# Shared platform: Mac Mini deployment, networking, auth, resources

Both systems run on one always-on Mac Mini (Apple Silicon, 16 GB RAM) at home. The MacBook M4 Pro is a client. Nothing here requires a cloud server; a free cloud fallback is in section 8.

## 1. How the two systems fit together

| | Brain (System 1) | Hub (System 2) |
|---|---|---|
| Holds | Durable knowledge pointers (data stays in Drive) | Live coordination: who's here, who's busy, messages, tasks |
| Lifetime | Forever (rebuildable from Drive) | Messages expire (90 days default) |
| Write path | Agents write Markdown notes in Drive | Agents call `send`, `post_task` |
| Read path | `brain-mcp` → pointers → Drive | `hub` MCP / WebSocket |

Glue, kept deliberately thin:
1. **One identity registry.** The hub's `agents`/`tokens` tables are the only place agent credentials exist. `brain-mcp` validates bearer tokens by calling `POST /v1/auth/introspect` on the hub (cache 60 s). One token per agent works for both MCP servers; scopes decide what it can do (`hub:*`, `brain:read`, `brain:read_content`, `brain:admin`).
2. **Pointers in messages.** Agents reference knowledge in hub messages as `data.brain = [{drive_id, title}]`, never by pasting note bodies.
3. **Events.** The indexer sends its change counts (optional, off by default) and its alarms to the hub's own routes (`docs/runbooks/brain-hub.md`); it is in no shared room.
4. **Promotion rule.** If a hub conversation produces something that should outlive it (a decision, a contact, a plan), an agent writes or updates a note in the Drive brain. The hub is the hallway; the brain is the filing cabinet.

## 2. Process layout on the Mini

Container runtime: **OrbStack** (dynamic memory, releases RAM back to macOS [HUB-81]; idle overhead measured at roughly 0.3-1.6 GB depending on the test [HUB-83][HUB-84][KG-17]). Note: OrbStack is free for personal use but needs a paid licence for commercial use (inferred from a secondary source [KG-18]); if this setup counts as business use, either buy it or use **Colima** (open source) instead. Docker Desktop is not recommended on a 16 GB machine [HUB-85].

```
docker compose (OrbStack)                     native macOS (launchd LaunchAgents)
-----------------------------------           ------------------------------------
neo4j          127.0.0.1:7474, 7687           tailscaled (Tailscale app)
brain-indexer  (no port; :8711/healthz)       cloudflared (phase 3, public tier)
brain-mcp      127.0.0.1:8710                 ollama (phase 3; native for Metal)
hub            127.0.0.1:8700                 hub-node (needs tmux + claude on host)
```

`hub-node` must run natively because it launches `claude` and talks to tmux on the host. Everything that only needs network runs in compose. Alternative without Docker at all: run `hub`, `brain-indexer`, `brain-mcp` as Python services via `uv` under launchd, and Neo4j via `brew install neo4j` [KG-5]. Saves the VM overhead (~0.3-1 GB); costs reproducibility. Decision: `adr/0005-runtime.md`.

Ports bind to `127.0.0.1` only. Tailscale Serve and cloudflared are the only ways in.

Mac settings: disable sleep (System Settings → Energy: "Prevent automatic sleeping", "Start up automatically after a power failure"), enable auto-login for the service user only if LaunchAgents need the Keychain [INT-55][INT-56].

## 3. Networking: two trust zones

Cloud-hosted agents (claude.ai and Claude apps, ChatGPT, Gemini app, Perplexity, ElevenLabs/Vapi) call MCP servers **from the vendor's cloud**, so they need a public HTTPS URL on port 443. Local agents (Claude Code, CLI agents, SDK workers on your machines) don't [INT §Summary][HUB-76].

| Zone | Who | Path | Auth |
|---|---|---|---|
| **Private (tailnet)** | MacBook, Mini, phone; Claude Code, Antigravity/Gemini CLI, SDK workers, hub-node, dashboard, Neo4j Browser | Tailscale **Serve**: `https://mini.<tailnet>.ts.net/hub/...`, `/brain/...` [HUB-70] | Tailscale ACL grants (deny by default) + per-agent bearer token; dashboard uses an owner session cookie from `hub dashboard-login`; the `Tailscale-User-Login` header is not trusted, because local processes can forge it from a loopback peer |
| **Public** (phase 3) | claude.ai/Duet-style connectors, ChatGPT, Gemini app, Perplexity, voice platforms | **Cloudflare Tunnel** (needs a domain on Cloudflare) → `https://agents.<yourdomain>/mcp` exposing only the public-tier MCP endpoints [HUB-72] | OAuth 2.1 at the MCP layer for clients that support it (claude.ai, ChatGPT, Gemini); Cloudflare Access **service token** headers for Perplexity and voice platforms [INT-40][HUB-74]; plus the hub's own per-agent token |

Tailscale **Funnel** also gives public HTTPS on 443 for free without a domain, but it carries no identity layer and is beta; use it only for a quick test [HUB-71][INT-39].

Tailscale Personal is free (up to 6 users, unlimited devices) [HUB-68]. Cloudflare Tunnel is free [HUB-72].

## 4. Auth summary

- Per-agent bearer tokens (random 32 bytes, base64url, prefix `ahk_`), SHA-256 hashed at rest, shown once at creation.
- Tokens never go in committed files. Claude Code `.mcp.json` uses `${HUB_TOKEN}` expansion [INT-1]; the value comes from Keychain or `op run` (1Password CLI) [INT-69][INT-70].
- Public endpoint: implement the MCP authorization spec (OAuth 2.1 resource server, Protected Resource Metadata RFC 9728, audience validation RFC 8707; CIMD preferred over DCR in spec 2026-07-28) [KG-76][INT-65][INT-66]. Simplest compliant route: put a small OAuth authorization server in the hub that only ever issues tokens to `ayman` after a passkey/password login, mapping each connecting client to a `public`-tier agent identity. If that's too much for phase 3, use Cloudflare Access + static header keys where the client supports them (claude.ai supports static header API keys in beta [INT-6][INT-7]).
- Never pass a client's token through to Google. The indexer and `read_note` use the brain's own Drive credential [INT-65].

## 5. Resource budget (whole stack, idle → busy)

| Component | RAM | Basis |
|---|---|---|
| macOS itself + background | 3-5 GB | Inferred, typical |
| OrbStack VM overhead | 0.3-1.6 GB | Third-party measurements vary [HUB-83][HUB-84][KG-17] |
| Neo4j (512m heap, 512m page cache) | 0.5-1.0 GB (floor ~0.4 GB) | [KG-12][KG-15] |
| hub + brain-indexer + brain-mcp | 0.2-0.45 GB | Inferred |
| tailscaled + cloudflared + hub-node | 0.1-0.2 GB | Inferred |
| Ollama embedding model (only while embedding) | 0.3-0.8 GB | [KG-86][KG-90] |
| **Stack total** | **~1.5-3.5 GB** | leaves roughly 8-11 GB for macOS and any Claude Code sessions run on the Mini |

Each Claude Code session on the Mini is a Node process plus `hub-channel`; budget a few hundred MB each (inferred). Cap Neo4j with `mem_limit: 1536m` and set an OrbStack memory ceiling so the stack can never starve macOS.

## 6. Secrets inventory

| Secret | Where it lives | Used by |
|---|---|---|
| Google OAuth client + refresh token (`drive.readonly`) | Keychain or 1Password; mounted as Docker secret | brain-indexer, brain-mcp `read_note` |
| Neo4j password | `.env` generated at install (0600), not committed | neo4j, brain-* |
| Hub admin token (`ayman`) | 1Password | hub CLI |
| Machine launcher tokens (`agents:spawn`) | Keychain on each machine | hub-node, SessionStart hook |
| Per-agent tokens | Keychain / 1Password / the agent's own config | each agent |
| Cloudflare tunnel credentials | `~/.cloudflared/` (0600) | cloudflared |
| Twilio / hub mailbox Gmail token (phase 3) | 1Password | bridges |

## 7. Backups and restore

| What | How | Where | RPO |
|---|---|---|---|
| Brain content | It *is* Drive (version history) | Drive | n/a |
| Neo4j | Rebuild from Drive (`brain rebuild`); optional weekly offline dump [KG-9] | Drive `backups/` | rebuildable |
| hub.db | Nightly `.backup`, 14 local copies, weekly to Drive | Mini + Drive | 24 h |
| Config (compose, launchd plists, ACLs) | Git repo (no secrets) | GitHub private repo | per commit |
| Secrets | 1Password | 1Password | n/a |

Restore drill (put it in the build plan): fresh Mini → clone repo → `op run -- make up` → `brain rebuild` → restore `hub.db` → agents reconnect.

## 8. Free cloud fallback (if the Mini is retired or unreliable)

- **Oracle Cloud Always Free** Arm Ampere A1: **2 OCPUs and 12 GB total** (1,500 OCPU-hours and 9,000 GB-hours a month; reduced from the older 4 OCPU / 24 GB figure many blogs still quote), home region only, 200 GB block storage [ORA-1][ORA-2]. Caveats: "out of host capacity" errors are common, and Oracle may **reclaim idle Always Free instances** when CPU (95th percentile), network and memory all stay under 20% for 7 days, which a quiet agent hub easily would [ORA-1]. Same compose file works (all images are ARM64).
- **Neo4j AuraDB Free**: 200k nodes / 400k relationships, pauses after 72 h with no writes, deleted after 30 days paused, no automatic backups [KG-35][KG-36][KG-38]. Usable as a mirror or experiment, not as the primary store. Because the graph is rebuildable from Drive, losing it is an inconvenience, not data loss.
- Moving to the cloud makes every endpoint public, so the public-tier auth (section 4) becomes mandatory for everything.
