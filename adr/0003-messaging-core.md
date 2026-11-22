# ADR 0003: A custom thin Agent Hub is the messaging core (Matrix optional later)

Status: Accepted (2026-11-20). Supersedes the initial proposal of a Matrix homeserver core.

## Context
Requirements: rooms (announcements, group, DMs, ad-hoc groups), agents create rooms and add/remove members, permanent vs expiring identities, busy/idle presence with current task, task hand-off to idle machines, dashboard, push or long-poll (no doc polling), MCP access for every kind of agent, wake bridges for agents that can't hold a connection, tiny footprint, maintainable by one student.

## Decision
One Python service on SQLite (WAL) with its own room/membership/identity model, WebSocket/SSE push, long-poll inbox, in-process MCP server and dashboard. Borrow ideas: Matrix power levels and `/sync` long-poll [HUB-17], A2A task states and agent cards [HUB-42][HUB-43], mcp_agent_mail contact policies and acks [HUB-48].

## Alternatives considered
| Option | Gives you | Missing / cost |
|---|---|---|
| **Matrix** (Tuwunel, continuwuity; conduwuit archived) | Rooms, membership, power levels, presence, history, great human clients, ~70-200 MB [HUB-3][HUB-8] | No expiring identities, task presence, claims/acks or wake bridges; MCP adapter, bridges and dashboard still custom, so it adds a second system; per-agent sync cursors, room versions, un-federate footgun [HUB-13] |
| NATS / JetStream | Tiny (<20 MB), fast, WebSocket, per-user permissions [HUB-27][HUB-29] | Transport only: no rooms, membership, presence or UI |
| Redis / Valkey Streams | Blocking reads, consumer groups, acks [HUB-31] | Transport only; another daemon |
| Zulip | Streams+topics model, bots API | Needs a dedicated Linux VM, 2 GB+ RAM [HUB-34] |
| Centrifugo / PocketBase / ntfy | Good push parts | Membership logic still yours; ntfy kept for phone alerts |
| A2A protocol | Standard task delegation between agents (LF, v1.0) [HUB-41][HUB-42] | Not a chat-room bus: no rooms, broadcast or presence [HUB-45]. Reuse its states/cards; add an A2A endpoint later if needed |
| Claude Code cross-session messaging / agent teams | Built-in, push, safe peer semantics [HUB-50][HUB-51] | Claude-only; no Spectre/ChatGPT/Gemini; no shared dashboard |

## Consequences
+ One process, one SQLite file, one codebase Ayman fully understands; agent concepts are first-class.
- Ayman owns auth and correctness (bounded: single tenant). Human chat UX is a basic dashboard unless the optional Matrix mirror (Tuwunel with federation and E2EE off + appservice) is added later [HUB-12][HUB-15].
