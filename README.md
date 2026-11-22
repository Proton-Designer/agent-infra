# agent-infra: a shared Brain and an Agent Hub on the Mac Mini

Architecture and context pack for two self-hosted systems on Ayman's always-on home Mac Mini (16 GB), used by every AI agent he runs: Claude Code sessions and subagents, Claude apps, Spectre (Instinct), ChatGPT, Gemini, Perplexity, and future custom and voice agents.

This folder is **not** the implementation. It is what a Claude Code session needs to build it well: decisions, schemas, APIs, tool specs, deployment, security rules, a phased plan, and the research behind them (researched 2026-11-20).

## The recommended stack in one screen

| | Choice | Why |
|---|---|---|
| Brain storage | Markdown notes in a Google Drive folder (source of truth) | Already there, 5 TB, versioned |
| Brain graph | **Neo4j Community** on the Mini, pointers only (Drive ID, title, summary, tags, embedding) | Visual map, Cypher, vector + full-text in Community, ~0.5-1 GB RAM |
| Brain sync | Indexer polls the Drive **Changes API** every ~45 s | No public webhook needed; keeps stable file IDs |
| Brain access | `brain-mcp`: search / neighbors / backlinks / paths → Drive IDs; content read live from Drive | Graph never holds data |
| Messaging core | **Custom thin Agent Hub** (Python + SQLite): rooms, DMs, groups, roles, expiring identities, presence-with-task, tasks, dashboard | Matrix/NATS/Zulip would still need all the agent-specific parts built; see ADR 0003 |
| Delivery | WebSocket push + 50 s long-poll (`wait_for_message`) | Real messaging; fits client MCP timeouts |
| Agent access | One MCP server (`/mcp`) + a stdio `hub-channel` for Claude Code push | Every listed agent can call MCP somewhere |
| Waking idle agents | Content-free doorbells: Claude Code Channels / Stop-hook rewake / `claude -p --resume` / tmux / routine trigger / email (Spectre, ChatGPT) / ntfy (Ayman) | Most agents can't be pushed into; they pull after the doorbell |
| Network | Tailscale Serve (private); Cloudflare Tunnel for a reduced public endpoint (phase 4) | Cloud connectors need public HTTPS 443 |
| Runtime | Docker Compose on OrbStack (or Colima) + launchd | ~1.5-3.5 GB RAM for the whole stack |
| Optional later | Matrix mirror (Tuwunel + appservice) for a phone chat app; local embeddings via Ollama | |

## How the two fit together

The **Brain** is the filing cabinet: durable knowledge, in Drive, indexed as a graph. The **Hub** is the hallway: who's around, who's busy, quick messages and task hand-offs, expiring after 90 days. They share one identity registry (one token per agent works for both, scopes decide access). Messages reference knowledge by Brain pointers, and anything worth keeping gets written back to Drive as a note. Details: `docs/30-shared-platform.md` §1.

```
  Agents (Claude Code, Duet, Spectre, ChatGPT, Gemini, Perplexity, SDK workers, voice)
     |  MCP (private via Tailscale; public via Cloudflare Tunnel)       ^ doorbells (wake)
     v                                                                  |
  +------------------------- Mac Mini --------------------------------+
  |  hub :8700  (rooms, presence, tasks, dashboard, wake dispatcher) |
  |  brain-mcp :8710 --> Neo4j (pointers) <-- brain-indexer          |
  +------------------------------------------------------------------+
                                                   |  Changes API (read-only)
                                            Google Drive brain folder (notes)
```

## What's in this folder

| Path | Contents |
|---|---|
| `CLAUDE.md` | Build instructions, non-negotiables and conventions for Claude Code |
| `docs/10-knowledge-graph.md` | Brain: components, note format, graph schema, indexer, MCP tools, deployment, resources, failure modes, backup |
| `docs/20-messaging-hub.md` | Hub: data model, identity lifecycle, rooms and permissions, delivery, REST API, wake bridges, MCP tools, dashboard, failure modes, backup |
| `docs/30-shared-platform.md` | How they fit, process layout on macOS, networking and auth, whole-stack RAM budget, secrets, backups, free cloud fallback |
| `docs/40-agent-integrations.md` | Capability matrix and setup per agent type (what works today, verified vs inferred) |
| `docs/50-security.md` | Threat model and the rules the build must enforce |
| `docs/60-build-plan.md` | Five phases with "done when" milestones and which steps need Ayman |
| `adr/` | Nine decision records with alternatives considered (0009: account independence) |
| `mac-control/` | Full desktop control for agents on the Mini (Cua Driver): research, install/verify/uninstall scripts, pinned skill pack |
| `templates/` | Agent preamble, note template, brain conventions |
| `research/` | The three full research reports, every claim tagged verified/inferred with sources |
| `SOURCES.md` | All cited URLs (`[KG-n]`, `[HUB-n]`, `[INT-n]`) |

## How to use this with Claude Code

1. Create a private repo and copy this folder to its root (keep `CLAUDE.md` at the root so Claude Code loads it).
2. Do Phase 0 in `docs/60-build-plan.md` yourself (Mini settings, Tailscale, OrbStack, Google OAuth client).
3. Open Claude Code in the repo on the Mini (or MacBook) and say: "Read README.md and CLAUDE.md, then build from docs/60-build-plan.md." Multi-session builds run as an overnight-session team (an Opus lead and 2 Sonnet engineers in tmux).
4. Phases run back to back. At each Done-when the evidence is recorded and the build continues; it stops only at stop points Ayman names for that run. Human-only steps go to `NEEDS-USER.md` without halting other work.

## Open questions and things not verified

- **Spectre (Instinct)** has no documented API, MCP or webhooks; email to its own address is the realistic bridge. Its MCP use is anecdotal only.
- **ChatGPT custom MCP**: plan support is conflicting between OpenAI's help center (Business/Enterprise/Edu) and a secondary source (Developer mode on Plus/Pro). Check your plan.
- **Claude Duet**: whether it accepts custom MCP connectors wasn't verified.
- **Claude Code Channels** are a research preview; custom channels need a development flag.
- RAM numbers for OrbStack overhead and Neo4j at idle come from third-party measurements and vary; verify on the Mini with `docker stats` and Activity Monitor.
- OrbStack's commercial licence may apply if this counts as business use; Colima is the free alternative.
