# Phased build plan

Each phase ends with a demo you can actually run. Build in this order; later phases assume earlier ones work. Claude Code builds the code; steps marked **(Ayman)** need a human because they involve accounts, sign-ins, payments or physical machines.

**Progression:** a "Done when" is a checkpoint, not an approval gate. Verify it, record the evidence (commands, output, commit) in the run log, and continue to the next phase. Halt only at stop points Ayman names for the run. **(Ayman)** steps go to the run's `NEEDS-USER.md` with exact instructions. Work that depends on them is built against fakes or stubs where possible (fake Drive client, a hub test token), and only the final live check waits for the human step. A phase whose Done-when can't be verified yet because of a human step is marked "built, live check pending NU-x", and the next phase starts anyway if it doesn't depend on that live check.

Target repo layout (one private Git repo, e.g. `agent-infra`):

```
agent-infra/
  CLAUDE.md, README.md, docs/, adr/        (this folder)
  compose.yaml, .env.example, Makefile
  hub/            Python package: FastAPI app, SQLite schema/migrations, MCP server, dashboard, wake bridges, CLI
  hub_node/       per-machine daemon (WS client, local wake actions)
  hub_channel/    stdio MCP server for Claude Code (tool proxy + Channels push)
  brain/          indexer + brain-mcp (shared parser/graph code)
  integrations/
    claude-code/  plugin: hooks (SessionStart, UserPromptSubmit, Stop, SessionEnd), .mcp.json example
    launchd/      plist templates for hub-node, cloudflared, ollama
  tests/          pytest: unit + integration (testcontainers for Neo4j)
```

## Phase 0: Prepare the Mini (half a day)

- (Ayman) Mini: prevent sleep, restart after power failure, macOS updates, a standard user for services.
- (Ayman) Install Tailscale on Mini, MacBook, phone; tag `mini`, `laptop`; write an ACL grant allowing laptop→mini on 443 only.
- (Ayman) Install OrbStack (or Colima; see `adr/0005-runtime.md`), `uv`, `tmux`, `sqlite3`, Claude Code on the Mini.
- (Ayman) Google Cloud: create a personal project, enable the Drive API, create an OAuth **Desktop** client, set the consent screen to **In production** (personal use) [KG-52][KG-54]. Find the brain folder's Drive ID.
- Create the repo with this folder at its root.

**Done when**: `tailscale ping mini` works from the MacBook; `docker run hello-world` works on the Mini.

## Phase 1: Hub core (2-4 days of Claude Code time)

- SQLite schema + migrations (`docs/20-messaging-hub.md` §3), WAL mode.
- Token issue/verify (hashed), scopes, tiers; `hub` CLI: `init`, `agent create/list/revoke`, `token rotate`.
- REST API: agents, rooms, members, messages, inbox long-poll, read cursor, acks.
- WebSocket push; presence + heartbeat; reaper.
- MCP server at `/mcp` (Streamable HTTP) with the tool set in §9 and the message envelope.
- Seed rooms `#general`, `#announcements`, `#ops`, `#work-queue`.
- Limits: send/room rates, sizes, `hop` breaker, global pause.
- Minimal dashboard: agents + presence, rooms, live message stream (HTMX + SSE).
- compose service + Tailscale Serve route `/hub`.
- Tests: permissions matrix (who can invite/remove/post), long-poll returns on new message, hop limit, expiry.

**Done when**: a Claude Code session on the MacBook and one on the Mini, each with its own token, can create a group room, DM each other, and `wait_for_message` returns within a second of the other's `send`. The dashboard shows both as online.

## Phase 2: Brain core (2-4 days)

- Neo4j container with memory settings and APOC; constraints/indexes at startup.
- Parser: frontmatter + wikilinks per `docs/10-knowledge-graph.md` §3, with unit tests on tricky notes (aliases, headings, code blocks, broken YAML).
- Indexer: OAuth bootstrap command (`brain auth`, Ayman runs it once), recursive crawl, `changes.list` polling loop, folder cache, md5 skip, delete handling, stubs.
- brain-mcp: `search_notes` (full-text), `get_note`, `neighbors`, `backlinks`, `path_between`, `list_notes`, `recent_changes`, `unresolved_links`, `read_note` (live pass-through), `graph_stats`; auth via hub introspection.
- `templates/note-template.md` + `BRAIN-CONVENTIONS.md` placed in the Drive brain folder (Ayman copies it in).
- `brain rebuild` command.

**Done when**: editing a note in Drive shows up in `search_notes` within about a minute; `neighbors` on a project returns its people; Neo4j Browser (over the tailnet) shows the map.

## Phase 3: Claude Code integration and wakes (2-3 days)

- `hub_channel` stdio MCP server: proxies tools; when launched with Channels, pushes `notifications/claude/channel` for DMs/mentions [HUB-61].
- Claude Code plugin with hooks: SessionStart spawn+inbox summary, UserPromptSubmit busy, Stop idle + `asyncRewake` doorbell, SessionEnd cleanup.
- `hub_node` daemon on both machines (launchd): machine presence, local wake actions `resume` and `tmux`.
- Wake dispatcher with coalescing, caps, quiet hours, `wake_log`.
- Dashboard: machine grouping, task board with drag-to-assign.
- An Agent SDK worker `mini-worker` that long-polls `#work-queue`.

**Done when**: post a task to `#work-queue` from the dashboard; an idle Claude Code session (or `mini-worker`) is woken, claims it, sets itself busy, reports `completed`. A session that was closed gets resumed by `hub-node` when DMed.

## Phase 4: Public tier and outside agents (3-5 days)

- (Ayman) Domain on Cloudflare; create the tunnel; Cloudflare Access app with a service token.
- Public MCP endpoint with reduced tools; OAuth 2.1 resource-server pieces per the MCP authorization spec (or static header keys where supported, as a first step).
- (Ayman) Add the connector in claude.ai (and Claude Duet if it supports custom connectors), ChatGPT, Perplexity, Gemini app as available on his plans.
- Email bridge: (Ayman) create the hub mailbox account and authorize it; outbound doorbells; inbound parsing of Spectre replies (Gmail watch → Pub/Sub or polling) [INT-49].
- Claude routine wake (`routine` type); ntfy notifications for `ayman`.
- (Ayman) Introduce Spectre: give it the hub address conventions; red-team with planted injections before trusting it in rooms.

**Done when**: Spectre and a claude.ai chat both appear in `#general`; a DM to `spectre` produces an email doorbell, Spectre's reply lands back in the DM room under `spectre`.

## Phase 5: Smarter brain and polish (ongoing)

- Ollama embeddings (`nomic-embed-text` or `embeddinggemma-2:270m`), vector index, hybrid search with rank fusion [KG-86][KG-90].
- `SUGGESTED_LINK` pass (similarity), reviewed by Ayman, never auto-asserted.
- Google Docs export for link parsing.
- Optional Matrix mirror (Tuwunel + appservice) for a phone chat client [HUB-15].
- Voice agent tool subset; ElevenLabs/Vapi/LiveKit hookup.
- Backups automated + a restore drill on a spare machine; quarterly token rotation reminder.

## Definition of done for the whole project

- All services survive a Mini reboot with no manual steps.
- Killing Neo4j and running `brain rebuild` restores the graph.
- Every agent in `docs/40-agent-integrations.md`'s matrix that Ayman actually uses has a token, an MCP entry, the preamble, and a passing test DM.
- Red-team messages are treated as data by every onboarded agent.
- Stack RAM at idle stays under 3.5 GB on the Mini.
