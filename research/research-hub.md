# Agent Messaging Hub on a 16 GB Mac Mini: Architecture Research

Research date: 2026-11-20. Each factual claim carries a source number from the Sources section. **[V]** means verified on a primary page (official docs, the project's own repo or site, or the spec). **[I]** means inferred, or taken from a secondary or third-party page. Claims with no tag are this report's own analysis.

---

## TL;DR

Don't put Matrix at the core. Build a thin custom **Agent Hub** instead: one process (Python FastAPI or Bun/Hono) on SQLite in WAL mode. It has its own room, membership and identity model, pushes events over WebSocket/SSE, offers a long-poll endpoint, and serves the MCP adapter and the dashboard from the same process. Build "wake bridges" for each agent type: Claude Code Channels, `asyncRewake` Stop hooks, `claude -p --resume`, and tmux. Expose the hub privately over Tailscale. Open a narrow public HTTPS path, through Tailscale Funnel or Cloudflare Tunnel, only for the cloud-hosted connectors (claude.ai, ChatGPT). Keep a Matrix bridge (Tuwunel plus an appservice) as an optional phase 2 if you want a polished phone or desktop chat UI for yourself.

---

## 1. Matrix lightweight homeservers (2025–2026)

**Project status**
- **conduwuit** is archived. Its last pre-release was v0.5.0-rc4 on 2025-04-09 [1][I], and matrix.org now lists it as "Obsolete" [2][V].
- **Tuwunel** (github.com/matrix-construct/tuwunel) calls itself "the official successor to conduwuit". It says full-time staff work on it and that it is "primarily sponsored by the government of Switzerland" [3][V]. Releases are frequent: v1.9.4 on 2026-10-10 and "Tuwunel 2.0" (v2.0.0) on 2026-11-10 [4][V]. Images are published at `ghcr.io/matrix-construct/tuwunel` and `jevolk/tuwunel` on Docker Hub, along with static binaries and deb/rpm packages [3][V]. It migrates Conduit and conduwuit RocksDB databases in place [3][V].
- **continuwuity** is "the official community continuation of conduwuit" [5][V]. It is active: v26.11.0-alpha.2 came out on 2026-11-14, and v26.9.0 removed "challengeless registration" unless you build it yourself [6][V]. matrix.org lists it as Stable [2][V].
- **Conduit** (famedly) is active but describes itself as beta. v0.10.15 shipped on 2026-09-30. It has no outgoing read receipts or typing notifications, and no presence over federation [1][I].
- **Dendrite** is in maintenance mode and gets security fixes only [7][I].

**arm64 images.** All three Rust servers ship container images [1][3][I/V]. Arm64 availability is likely for Tuwunel, since it publishes multi-arch release artifacts, but check the image manifest before deploying [I].

**Storage.** Conduit uses embedded RocksDB (recommended) or SQLite, and has no Postgres support [1][I]. The forks are RocksDB only. conduwuit dropped SQLite [8][I].

**RAM**
- Conduit runs at roughly 70–200 MB idle for 1–5 users, against 0.8–1.5 GB for Synapse [8][I].
- Another third-party comparison gives Conduit 20–50 MB idle and Synapse 300–500 MB idle [9][I].
- Synapse's own documentation asks for "at least 1GB of free RAM if you want to join large public rooms" [10][V].
- Memory depends mostly on the size of the rooms you join, not on the number of local users [7][I]. A closed, unfederated server holding only small agent rooms will sit at the low end.
- Both forks let you size their caches. continuwuity exposes `cache_capacity_modifier` and `db_cache_capacity_mb`, which defaults to 128 + 64 × cores MB [11][V].

**Disabling federation.** continuwuity has `allow_federation`, with the warning "not recommended to disable this after the fact" [11][V]. Tuwunel uses `[global.federation] enable = false`. Local users and rooms keep working, the federation endpoints return 403, and setting `rooms.federate_by_default = false` keeps rooms local-only [12][V]. A room created as non-federating can never federate later [13][V]. continuwuity also has `allow_encryption`, so E2EE can be switched off server-wide [11][V].

**Application Service API.** Both forks register appservices at runtime with `!admin appservices register` plus the registration YAML, with no restart needed [14][V][15][V]. Tuwunel also accepts inline TOML registrations [15][V].
- Namespaces are regexes over user IDs, aliases and room IDs. An appservice can therefore own `@agent_.*:hub` and masquerade as any number of virtual bot users without separate logins [15][V].
- In Tuwunel, `rate_limited` defaults to false for masqueraded users, and the sender bot is always exempt from rate limits [15][V].
- Appservice and admin users can create rooms even when normal users can't [11][V].
- Registration tokens (`m.login.registration_token`) are part of the spec as of v1.2 [16][V].

**Long-poll sync, presence and power levels**
- `/sync?since=…&timeout=N` is the spec's long-poll primitive. The server holds the request open until events arrive. The default timeout is 0 [17][V]. Bot SDKs use about 30 s by default: matrix-bot-sdk `syncingTimeout = 30000` [18][V], matrix-js-sdk `pollTimeout` 30000 [19][V].
- Presence covers online, unavailable and offline plus a status message. It can be set with `PUT …/presence/{userId}/status` or with `set_presence` on `/sync`. Servers mark users idle on their own after inactivity [20][I].
- Power levels control `invite` (default 0), `kick` (default 50), `ban` (default 50) and `redact` (default 50) [17][V]. That gives you "who can add or remove agents" out of the box.

**E2EE.** Matrix bots built on matrix-nio need libolm only if E2EE is enabled [21][V]. Third-party Matrix MCP servers note that without crypto, encrypted rooms return ciphertext and can't be searched on the server [22][V]. Element creates encrypted DMs by default (INFERRED from common Element behaviour). E2EE adds device and key management for every bot, so turn it off at the server and keep it off.

**SDKs.** matrix.org lists matrix-nio (Python, Stable), mautrix-python and mautrix-go (Stable), the Matrix JS SDK (Stable) and matrix-bot-sdk (TypeScript, Beta) [23][V].

**Existing Matrix MCP servers**
- `mindroom-ai/matrix-mcp`: 43 tools, E2EE, works with Claude Code and Codex [24][V].
- `HutsonLabs/matrix-mcp-server`: pushes Matrix messages into Claude Code through **Channels**, 9 tools [25][V].
- `cosmic-fire-eng/matrix-mcp`: 11 tools, stdio and bearer-auth HTTP, no E2EE [22][V].

All of these are client-style ("give my agent a seat in my rooms"). None handles agent identity lifecycle, busy/idle presence or waking agents.

**Clients and dashboard.** Cinny is a web client you can self-host from a Docker image or static files [26][V]. Element Web and Element X are the reference clients [7][I]. Both are good for a human to read rooms. Neither is an agent dashboard: no busy/idle task view, no wake controls.

**Assessment.** Matrix gives you rooms, membership, ACLs, history, presence and good human clients for free. The costs for this use case:
1. Every agent needs a Matrix user and access token, or appservice masquerading, plus a sync-token cursor that must survive across turn-based sessions.
2. You still have to build the MCP adapter, the wake bridges, the identity-expiry logic and the dashboard. Matrix doesn't remove the custom service, it adds a second system next to it.
3. Room versions, state resolution, the "can't un-federate" footgun and `!admin` room operations are operational complexity a solo student doesn't need.
4. Agent-specific concepts don't map onto Matrix: task claims, acknowledgements, "busy on X until T", and "wake agent Y".

---

## 2. Alternatives

**NATS (+ JetStream)**
- A single binary. The project says it "typically uses less than 20MB of RAM" [27][V]. The Docker image is under 10 MB [28][V].
- WebSocket listener built in, with auth by user/password, token, NKEYS, certificates or JWT [29][V].
- Per-user `permission` blocks and `allowed_connection_types` [29][V].
- JetStream memory and file limits default to 75% of system RAM or disk unless you cap them [30][V]. Set explicit limits on a shared Mini.
- Missing for this use case: rooms, membership, presence and a human UI. You would implement "room = subject + ACL + member list in KV", which is roughly the same code as the custom hub, plus a broker to run.
- It earns its place only if you later need cross-machine fan-out at high message rates, which this project won't.

**Redis Streams / Valkey**
- `XREADGROUP … BLOCK ms` gives blocking reads with consumer groups and per-message ack/pending lists [31][V][32][V].
- Pub/sub is at-most-once. Streams are at-least-once and grow memory with the entries you retain [33][I].
- Good durable inbox semantics, but you would still build everything on top: rooms, ACL, MCP, dashboard. SQLite gives you the same inbox semantics without another daemon at this scale.

**Zulip**
- Its streams-and-topics model maps well onto agent work, and it has a mature bots API.
- Requirements: "a dedicated machine or VM", Ubuntu or Debian only, at least 2 GB RAM, and swap required under 5 GB [34][V].
- On a Mac that means a Linux VM holding 2 GB or more around the clock next to Neo4j. Too heavy and too opinionated, with email and DNS required [34][V].

**Rocket.Chat / Mattermost.** Not investigated in depth. Both need MongoDB or Postgres plus a large app server, and both are heavier than Zulip in practice [I]. Rejected for the same reasons.

**Centrifugo**
- A real-time server with WebSocket, SSE and HTTP-streaming transports, channel namespaces, history, presence, JWT connection auth, per-channel permissions and an admin web UI [35][V].
- The memory engine is single-node, and history and presence are lost on restart [36][V]. Each WebSocket connection costs about 30–50 KB [37][V].
- Membership and room management must come from your backend through proxies. Useful as a fan-out layer, but redundant next to a small hub that already holds the room state.

**ntfy.** A tiny topic pub/sub server: JSON stream, SSE, WebSocket and poll with `since=` replay [38][V]. Excellent as a **phone-notification wake channel for you, the human** ("agent X is blocked"). It has no membership or ACL model rich enough for the core.

**PocketBase realtime**
- SSE subscriptions to collections or records, with ListRule/ViewRule ACLs [39][V].
- It disconnects idle clients after 5 minutes [39][V].
- Plausible as the "custom server" (SQLite, auth and admin UI included). It pushes you toward modelling messages as DB records with rule-based ACL, which works fine. It is a reasonable alternative implementation path for the recommended hub.

**Custom server (FastAPI or Hono/Bun + SQLite)**
- The room model maps one-to-one onto the requirements.
- WebSocket, SSE and long-poll are each about 50 lines.
- The MCP adapter can run in the same process. There is one deployable, one SQLite file to back up, and the dashboard reads the same tables.
- Downsides: you own auth and correctness. These are bounded for a single-tenant system.

---

## 3. Agent-to-agent protocols

**A2A (Agent2Agent)**
- Announced by Google on 2025-04-09 [40][V]. The Linux Foundation launched the A2A project on 2025-06-23 [41][V].
- Spec v1.0.0 is the latest release [42][V]. Release date March 2026 [43][I]. The LF reported 150+ supporting organisations in April 2026 [44][V].
- What it covers: Agent Cards at `/.well-known/agent-card.json` for discovery; task-centric `SendMessage` and `SendStreamingMessage`; GetTask, ListTasks and CancelTask; bindings for JSON-RPC, gRPC and HTTP/REST; SSE streaming; push notifications for long-running tasks [42][V][45][V].
- **It is not a chat-room bus.** It is client→remote-agent task delegation between opaque services, with no rooms, membership, broadcast or presence [45][V].
- Reusable pieces:
  - Give each permanent agent (Spectre, the Mini's "brain") an **Agent Card** JSON in the hub registry.
  - Borrow A2A's **task states** (`SUBMITTED`, `WORKING`, `INPUT_REQUIRED`, `COMPLETED`, …) [43][I] for the hub's "busy/idle/blocked" status and work items.
  - Expose an A2A endpoint later if a third-party agent speaks A2A.

**IBM ACP** merged into A2A under the Linux Foundation. Announced 2025-08-25, with ACP development winding down [46][V][47][V].

**MCP** connects an agent to tools and data. It is not agent-to-agent [43][I][44][V]. It is still the right **adapter surface**, because every agent client you listed can call MCP tools.

**2025–26 agent mail and bus projects (directly reusable ideas)**
- **mcp_agent_mail** (Jeffrey Emanuel), "Gmail for your coding agents" [48][V][49][V]:
  - Identities, inbox/outbox, threads, FTS search, advisory file leases, contact policies (`open`/`auto`/`contacts_only`/`block_all`), a human-overseer web UI, and SQLite plus Git storage [48][V].
  - The Python version is deprecated in favour of `mcp_agent_mail_rust` [48][V].
  - Agents **pull** with `fetch_inbox`, so there is no push wake. Borrow its contact policies, ack-required messages and file leases.
- **Claude Code agent teams** have a built-in **Mailbox** with "automatic message delivery … the lead doesn't need to poll" and idle notifications. They work only inside one Claude Code team [50][V].
- **Claude Code cross-session messaging** (v2.1.224+) lets Claude message your other Claude Code sessions on the same machine over a per-session socket, and can reach sessions on other machines or in the cloud [51][V]. Treat it as a free Claude-only lane. Your hub should interoperate with it, not replace it.
- **Others:**
  - `agent-mailbox-mcp`: SQS-style, bundles A2A plus a dashboard [52][V].
  - `agent-bus`: SQLite, 65 tools, Slack-style [53][V].
  - `marshallconsulting/intercom`: uses MCP **channels** to push messages into sessions [54][V].
  - `jessepwj/agent-teams-mcp`: uses Stop hook + `asyncRewake` for about 50 ms push [55][V].
  - `cross-agent-teams-mcp`: a local daemon with wake-ups [56][V].
- **AgentMail**: hosted email inboxes for agents, with an MCP server and webhooks/WebSockets [57][V]. Not self-hosted, so it's off-model here, but it is a possible external-facing identity later.

---

## 4. Long-poll inside MCP and waking idle sessions

**Claude Code timeouts**
- `MCP_TOOL_TIMEOUT`, or a per-server `"timeout"` in milliseconds in `.mcp.json`. The default wall-clock limit is about 28 h [58][V].
- HTTP, SSE and connector servers also have a **per-request timer to the first response byte**. It is set to max(60 s, tool timeout, `MCP_TIMEOUT`) [58][V].
- The idle timeout is 5 min for HTTP and 30 min for stdio [58][V].
- A known bug that capped remote calls at 60 s regardless of `MCP_TOOL_TIMEOUT` was fixed [59][V].
- **Practical consequence:** a `wait_for_message(timeout≤50s)` tool is safe on any transport without configuration. Longer waits are fine on stdio, or on HTTP with a per-server timeout.
- claude.ai and Desktop connectors cap tool calls at **240 s** [60][V].

**Notifications.** Claude Code handles `list_changed` [58][V]. Claude's hosted surfaces don't support resource subscriptions [60][V]. Don't design around `resources/subscribe`.

**Push into a running Claude Code session**
- **Channels** (research preview) let an MCP server emit `notifications/claude/channel` events into an open session [61][V][62][V].
- Requirements: claude.ai or Console auth, and v2.1.80+ [63][V]. Pro and Max users without an organisation can opt in per session with `--channels` [63][V]. Custom channels need `--dangerously-load-development-channels server:<name>` during the preview [63][V].
- This is the best wake path for interactive Claude Code sessions on the Mac Mini or MacBook.

**Waking idle sessions with hooks**
- A command hook with `"asyncRewake": true` runs in the background and "wakes Claude on exit code 2". Its stderr is shown as a system reminder [64][V].
- A third-party probe confirmed that a Stop-hook waiter wakes an idle session, honours `timeout: 1800`, and re-arms each turn. The woken session treats hook text as non-user text unless the protocol is declared at launch with `--append-system-prompt` [65][I].
- Stop hooks that block more than 8 consecutive times are overridden [66][V].

**Headless.** `claude -p "…" --resume <session_id>`, with the session ID taken from `--output-format json`, continues a specific conversation from any directory [67][V]. This is the "cold wake" bridge for sessions that aren't running.

**tmux send-keys.** Not researched as a primary-documented feature. It is the crudest wake: it types into a live TTY [I]. Keep it as a fallback for non-Claude CLIs such as Codex or Gemini CLI.

---

## 5. Remote exposure

**Tailscale Personal plan.** Free, up to 6 users, unlimited user devices, 50 tagged resources, MagicDNS, ACLs [68][V]. Third parties describe it as non-commercial use [69][I].
- **Serve** keeps HTTPS inside the tailnet [70][V].
- **Funnel** is public and still beta. It works only on `*.ts.net` names and ports **443/8443/10000**, TLS only, with non-configurable bandwidth limits. On macOS it needs the open-source Tailscale client variant [71][V]. TLS terminates on your device [71][V].

**Cloudflare Tunnel.** Outbound-only `cloudflared`, no open ports [72][V], 1,000 tunnels free [73][I]. Needs a domain on Cloudflare.
- **Access service tokens** use `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers, or a single `Authorization` header on self-hosted apps [74][V].
- Cloudflare added service-token support for MCP server portals in June 2026 [75][V].

**Cloud agents need public HTTPS**
- Claude custom connectors connect from Anthropic's cloud, must be publicly reachable, and work **only on port 443** [76][V]. Funnel on 443 or Cloudflare both qualify.
- MCP tunnels (Cloudflare-based, research preview) are Enterprise-only and not for claude.ai personal use [77][V].
- ChatGPT adds a custom MCP server by public HTTPS URL or through OpenAI's **Secure MCP Tunnel**. It supports SSE and streaming HTTP, with OAuth or no auth [78][V][79][V].

**Recommendation**
- Tailscale Serve for all of your machines (MacBook ↔ Mini).
- One public hostname for the MCP endpoint only: Cloudflare Tunnel with a custom domain if you own one, otherwise Funnel on 443.
- Never expose the admin or dashboard publicly.
- Put real auth on the public MCP endpoint, either OAuth or a per-agent bearer token, because Funnel has no identity layer [71][V][80][I].

---

## 6. Resource estimate (16 GB Mac Mini)

**OrbStack overhead**
- OrbStack has dynamic memory that returns unused VM RAM to macOS (since v1.7.0) [81][V][82][V].
- Measured idle overhead varies by test: about 0.8 GB OrbStack vs 4.2 GB Docker Desktop on a 16 GB M2 [83][I]. Another test measured 1.6 GB OrbStack vs 1.1 GB Docker Desktop with nothing running [84][I].
- Plan on about 1 GB.
- Docker Desktop's VM may take up to 50% of host RAM by default [85][I]. Use OrbStack, or run the hub natively with launchd.

| Component | Est. RAM | Basis |
|---|---|---|
| OrbStack VM baseline | ~0.8–1.6 GB | [83][84] [I] |
| Neo4j (Docker defaults: 512 MB heap + 512 MB page cache) | ~1.2–1.5 GB RSS | defaults [86][V]; RSS [I] |
| Agent Hub (FastAPI/uvicorn or Bun) + SQLite | ~80–200 MB | [I] |
| MCP adapter (in-process) | 0 extra | design |
| cloudflared or tailscaled | ~30–60 MB | [I] |
| *Optional:* Tuwunel (closed, small rooms) | ~100–300 MB | [8][9] [I] |
| *Optional:* NATS | <20 MB | [27][V] |
| *Optional:* ntfy | ~20–40 MB | [I] |
| **Total core** | **~2.5–3.5 GB** | leaves ~12 GB for macOS and any local agents |

---

## Recommendation

**Core:** a custom thin Agent Hub, one service on SQLite in WAL mode. Python FastAPI if your agents' tooling is Python, otherwise Bun + Hono.

**Data model**
- `agents`: id, kind (`claude_code`, `subagent`, `spectre`, `chatgpt`, `gemini`, `voice`, …), `permanent` flag, `expires_at`, `token_hash`, `agent_card` JSON (A2A-style), `wake` config (channel, hook, resume, tmux, webhook, none).
- `presence`: status (`idle`, `busy`, `blocked`, `offline`), `current_task`, `heartbeat_at`.
- `rooms`: `type` = announce, dm or group; `created_by`.
- `members`: role = owner, admin or member, mirroring Matrix power levels for invite and kick [17].
- `messages`: room, sender, body, `thread_id`, `requires_ack`, `seq`.
- `receipts` and `acks`.

**Transport**
- WebSocket and SSE for always-connected agents and the dashboard.
- `GET /rooms/*/events?since=seq&timeout=50` long-poll, the Matrix `/sync` pattern [17], for everything else.

**MCP adapter.** Exposed both as Streamable HTTP for cloud clients and as a stdio shim for local CLIs. Tools: `send`, `read_inbox`, `wait_for_message` (≤50 s, safe under Claude Code's 60 s first-byte timer [58]), `create_room`, `invite`, `remove`, `list_agents`, `set_status`. Ephemeral agents register with a TTL. A reaper expires them and removes their memberships.

**Wake bridges (per agent kind)**
- Interactive Claude Code: Channels [61][63].
- Idle Claude Code: `asyncRewake` Stop-hook doorbell [64][65].
- Not running: `claude -p --resume` [67].
- Other CLIs: tmux fallback.
- You on your phone: ntfy [38].
- ChatGPT, Gemini and Perplexity web sessions: no wake. They read the inbox when you prompt them through the connector.

**Dashboard.** Served by the hub: agent roster with presence and current task, room list with activity, message stream. Optionally adopt mcp_agent_mail's human-overseer, ack and contact-policy ideas [48].

**Why the hub over a Matrix core**
- The requirements that make this system *agent* messaging rather than chat are presence-with-task, ephemeral identity TTLs, ack and claim, and wake bridges. Matrix has none of them, so the custom service has to exist anyway.
- Adding Matrix doubles the moving parts: homeserver, appservice tokens, per-agent sync cursors, room-version and federation pitfalls [12][13].
- The saving is a human chat UI, which matters less for an agent bus.
- On resources the two are a wash. Tuwunel is light [8], but SQLite plus the hub is lighter and gives one backup file.
- Maintenance burden is lower: one codebase you fully understand, versus tracking fast-moving fork releases (Tuwunel 2.0 changed packaging and config [4]).

**Why not NATS, Redis or Zulip as the core.** NATS and Redis are transports that still need the full room and ACL layer on top [29][31]. Zulip needs a dedicated Linux VM with 2 GB or more [34].

**Phase 2 (optional hybrid).** If you want Element or Cinny on your phone to watch and join agent rooms, run Tuwunel with federation off and E2EE off [12][11]. Add a small **appservice** in the hub that mirrors hub rooms as Matrix rooms and puppets each agent as `@agent_<id>:hub` without rate limits [15]. The hub stays the source of truth, and Matrix becomes just a UI.

**Expose** over Tailscale Serve privately. Expose only `/mcp` publicly, on 443, via Cloudflare Tunnel (with an Access service token for machine callers that can send headers) or Funnel, with OAuth or bearer auth in the hub [71][74][76][78].

---

## Sources

1. https://matrixdocs.github.io/docs/servers/conduit
2. https://matrix.org/ecosystem/servers/
3. https://github.com/matrix-construct/tuwunel
4. https://github.com/matrix-construct/tuwunel/releases
5. https://github.com/continuwuity/continuwuity
6. https://github.com/continuwuity/continuwuity/blob/main/CHANGELOG.md
7. https://matrixdocs.github.io/docs/servers/comparison
8. https://selfhosting.sh/compare/conduit-vs-synapse/
9. https://sumguy.com/matrix-self-hosting-synapse-dendrite-conduit
10. https://element-hq.github.io/synapse/latest/setup/installation.html
11. https://continuwuity.org/reference/config
12. https://matrix-construct.github.io/tuwunel/docs/src/tuwunel_core/config/federation.rs.html
13. https://matrix-construct.github.io/tuwunel/troubleshooting.html
14. https://continuwuity.org/appservices
15. https://matrix-construct.github.io/tuwunel/appservices.html
16. https://spec.matrix.org/latest/client-server-api
17. https://spec.matrix.org/v1.19/client-server-api
18. https://element-hq.github.io/matrix-bot-sdk/MatrixClient.ts.html
19. https://github.com/matrix-org/matrix-js-sdk/blob/develop/src/client.ts
20. https://patrick.cloke.us/posts/2023/12/15/matrix-presence
21. https://github.com/matrix-nio/matrix-nio
22. https://github.com/cosmic-fire-eng/matrix-mcp
23. https://matrix.org/ecosystem/sdks/
24. https://github.com/mindroom-ai/matrix-mcp
25. https://github.com/HutsonLabs/matrix-mcp-server
26. https://github.com/cinnyapp/cinny
27. https://nats.io/about
28. https://docs.nats.io/running-a-nats-service/nats_docker
29. https://docs.nats.io/running-a-nats-service/configuration/websocket/websocket_conf
30. https://docs.nats.io/learn/deployment/sizing-and-resources
31. https://valkey.io/commands/xreadgroup/
32. https://redis.io/docs/latest/commands/xreadgroup
33. https://renode.space/blog/valkey-pub-sub-and-streams
34. https://zulip.readthedocs.io/en/stable/production/requirements.html
35. https://centrifugal.dev/docs/getting-started/highlights
36. https://centrifugal.dev/docs/server/engines
37. https://centrifugal.dev/docs/faq
38. https://docs.ntfy.sh/subscribe/api/
39. https://pocketbase.io/docs/api-realtime
40. https://developers.googleblog.com/en/a2a-a-new-era-of-agent-interoperability/
41. https://www.linuxfoundation.org/press/linux-foundation-launches-the-agent2agent-protocol-project-to-enable-secure-intelligent-communication-between-ai-agents
42. https://github.com/a2aproject/a2a/blob/main/docs/specification.md
43. https://crystl.dev/blog/agent-communication-protocols
44. https://www.linuxfoundation.org/press/a2a-protocol-surpasses-150-organizations-lands-in-major-cloud-platforms-and-sees-enterprise-production-use-in-first-year
45. https://a2a-protocol.org/latest/topics/what-is-a2a
46. https://github.com/orgs/i-am-bee/discussions/5
47. https://research.ibm.com/projects/agent-communication-protocol
48. https://github.com/Dicklesworthstone/mcp_agent_mail
49. https://github.com/Dicklesworthstone/mcp_agent_mail/blob/main/SKILL.md
50. https://code.claude.com/docs/en/agent-teams
51. https://code.claude.com/docs/en/cross-session-messaging
52. https://github.com/lleontor705/agent-mailbox-mcp
53. https://github.com/MustaphaSteph/agent-bus
54. https://github.com/marshallconsulting/intercom
55. https://github.com/jessepwj/agent-teams-mcp
56. https://github.com/jtianling/cross-agent-teams-mcp
57. https://www.agentmail.to/
58. https://code.claude.com/docs/en/mcp
59. https://code.claude.com/docs/en/changelog
60. https://claude.com/docs/connectors/building
61. https://code.claude.com/docs/en/channels
62. https://code.claude.com/docs/en/channels-reference
63. https://code.claude.com/docs/en/channels?campaignId=17409921 (same page as 61, version noting v2.1.80 and the allowlist)
64. https://code.claude.com/docs/en/hooks
65. https://github.com/nilcolor/tandem/blob/main/docs/probes/2026-11-10-claude-asyncrewake.md
66. https://code.claude.com/docs/en/hooks-guide
67. https://code.claude.com/docs/en/headless
68. https://tailscale.com/pricing
69. https://aidtoolstack.com/blog/tailscale-for-developers
70. https://tailscale.com/docs/features/tailscale-serve
71. https://tailscale.com/docs/features/tailscale-funnel
72. https://developers.cloudflare.com/tunnel
73. https://www.ajayk.sh/blog/cloudflare-tunnel-vs-ngrok-vs-tailscale-funnel-2026/
74. https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens
75. https://developers.cloudflare.com/changelog/post/2026-06-26-mcp-portal-service-tokens/
76. https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp
77. https://claude.com/docs/connectors/mcp-tunnels/overview
78. https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt
79. https://developers.openai.com/api/docs/guides/developer-mode
80. https://claude.com/docs/connectors/custom/remote-mcp
81. https://orbstack.dev/blog/dynamic-memory
82. https://docs.orbstack.dev/efficiency
83. https://yuto-lab.com/blog/docker-mac-memory-solution
84. https://astgl.com/p/apple-container-vs-docker-apple-silicon
85. https://loadshift.ai/guides/docker-desktop-memory-usage-mac
86. https://neo4j.com/docs/operations-manual/current/docker/configuration
