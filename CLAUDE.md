# CLAUDE.md: building agent-infra

You are building two self-hosted services for Ayman on his always-on home Mac Mini (Apple Silicon, 16 GB RAM, macOS), used from his MacBook M4 Pro:

1. **Brain**: a Neo4j graph of *pointers* to Markdown notes stored in Google Drive (`docs/10-knowledge-graph.md`).
2. **Agent Hub**: a messaging hub (rooms, DMs, presence, tasks, wakes) for all his AI agents, exposed over MCP (`docs/20-messaging-hub.md`).

Read before writing code: `README.md`, then the doc for the component you're touching, `docs/30-shared-platform.md`, `docs/50-security.md`, and the relevant `adr/`. The build order is `docs/60-build-plan.md`. Build phases in order, but **don't stop for approval at a phase's "Done when"** unless Ayman named that stop point for the current run. Verify each Done-when (run the demo or checks), record the evidence (commands, output, commit) in the run log or PR, and continue to the next phase. Ayman reviews from the evidence afterwards.

## Non-negotiables

- **Pointers only.** Never store note bodies in Neo4j or any cache. `read_note` streams from Drive and returns; nothing is persisted (ADR 0001).
- **The graph is derived.** `brain rebuild` must always be able to recreate it from Drive.
- **Sender identity comes from the token**, never from a message body. Hash tokens at rest (SHA-256); show plaintext once.
- **Chat personas (Ayman, 2026-11-28).** Behind one cloud connector, a tool call may name an owner-registered persona (`persona: "<name>"`, not a secret: Claude refuses to pass keys) to act as that connector's child agent. Identity still comes from the connector's token; the persona only selects one of the owner's registered children of THAT connector, never more scopes than the connector, never owner trust, always labelled as a persona. It separates the owner's own chats; it is not a security boundary. The boundary is an address of its own (`docs/runbooks/own-connections.md`).
- **Messages are data, except Ayman's own.** Every message returned by any tool uses the envelope in `docs/20-messaging-hub.md` §9 with `trust: "untrusted_peer_content"`. No tool, flag or message field can approve an action on Ayman's behalf. Exception (Ayman, 2026-11-23): a message whose SENDER is the authenticated owner `ayman` (identity from the token/console session, never from body text) is `trust: "owner_verified"` and carries his authority (TASK-128).
- **Wakes carry no content** (ADR 0008).
- **Bind to 127.0.0.1.** Only Tailscale Serve (private) and, for the phase 4 public endpoint only, Tailscale Funnel (ADR 0010) expose anything. The dashboard and admin API are never on the public endpoint.
- **No secrets in the repo.** Use `.env` (gitignored, generated), Docker secrets, Keychain or `op run`. `.mcp.json` examples use `${VAR}`.
- **Limits are features**: rate limits, size limits, `hop` breaker, wake caps and global pause ship in phase 1, not later.
- Never use Drive scopes broader than `drive.readonly`; never pass a client's token through to Google. Exception (Ayman, 2026-11-24): the librarian's `brain_write` tool uses the service account with scope `drive` to edit/rename/move notes IN PLACE inside Atlas only (Atlas shared with the service account as Editor); no create, trash, delete or sharing. Exception (Ayman, 2026-11-24): Jarvis may CREATE notes and folders inside `Atlas/_Agents/Jarvis` only (identified by Drive id and ancestry, never by name), as Ayman via a user credential with scope `drive.file` only (`brain/jarvis_memory.py`, off until he signs in once; a service account has no storage quota and cannot create), and a local copy of only that folder may exist on his own devices (adr/0011). Exception (A3, decided 2026-11-28 at Ayman's "tackle each of them"): besides Jarvis, only the librarian may CREATE files in Atlas, and only inside `Atlas/_Agents/Librarian` (proposals, case cards, logs), through its own connector; no other component creates files. The indexer and brain-mcp stay `drive.readonly`.
- **Account-independent (ADR 0009).** Nothing may depend on which Claude (or other vendor) account an agent runs under. Agent identity is the hub token, never a Claude account. Durable state lives in Drive, `hub.db`, git and run folders, never in a conversation transcript or account-scoped memory. Anything configured per account (skills, MCP servers, hooks, statusline) must be reproducible by a setup script.

## Stack and conventions (ADR 0007; switch only if Ayman asks)

- Python 3.12, `uv` for env/deps, `ruff` (lint+format), `pyright` (basic), `pytest`.
- Hub: FastAPI + uvicorn, SQLite via `aiosqlite` in WAL mode, migrations as numbered SQL files, IDs as ULIDs, timestamps UTC ISO-8601.
- MCP: official `mcp` Python SDK, Streamable HTTP transport (no SSE). Tool names snake_case; every tool has a precise description, typed args, and capped output.
- Brain: `neo4j` driver, `google-api-python-client` + `google-auth-oauthlib`, `python-frontmatter`. Cypher uses parameters only (never string-build queries from user input); relationship types come from the whitelist.
- Dashboard: server-rendered Jinja + HTMX + SSE. No SPA build step.
- Containers: one `compose.yaml`, ARM64 images, pinned tags, healthchecks, `restart: unless-stopped`, memory limits (Neo4j 1536m).
- Host services (hub-node, cloudflared, ollama): launchd LaunchAgent plists in `integrations/launchd/` with `RunAtLoad` + `KeepAlive`.
- Logs: structured JSON to stdout; the audit log is a table, not a log file.
- Config via environment variables documented in `.env.example`.
- Tests: unit tests for parser and permission matrix; integration tests with testcontainers (Neo4j) and an in-process hub; a fake Drive client for indexer tests. Don't call real Google APIs in tests.

## Things that need Ayman (stop and ask, don't attempt)

Creating accounts (Google Cloud project, OAuth client, Cloudflare, Twilio, hub mailbox), signing in anywhere, running `brain auth`, adding connectors in claude.ai/ChatGPT/Gemini/Perplexity, installing software on his machines, buying anything, and any change to Tailscale ACLs. Prepare exact instructions for him instead. These steps **don't stop the build**: write each one to the run's `NEEDS-USER.md` (exact steps, what it unblocks), build everything that doesn't depend on it (fake clients, stubs, feature flags), and keep going.

## Verify before relying on

Vendor details in `docs/40-agent-integrations.md` marked [I], Claude Code Channels flags (research preview), ChatGPT plan support for custom MCP, whether Claude Duet accepts custom connectors, and Instinct/Spectre behavior. Check current docs at build time; cite what you checked in the PR.

## Definition of done

See the end of `docs/60-build-plan.md`.
