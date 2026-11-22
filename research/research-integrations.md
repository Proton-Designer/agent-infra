# Agent integration research: Mac Mini hub (messaging MCP + knowledge-graph MCP)

Research date: 2026-11-20. Every claim is marked **[V]** (VERIFIED: an official or primary page states it) or **[I]** (INFERRED: my reasoning from verified facts, or from secondary sources only). Numbered references are in the Sources list at the end.

## Summary

- **There are two network zones, and they decide everything.** Clients that run on hardware you control can reach the Mini over Tailscale Serve: Claude Code, Gemini/Antigravity CLI, the Agent SDK, LiveKit agents you host, and your own scripts. Cloud-brokered clients cannot. That group is claude.ai and the Claude apps, ChatGPT, the Gemini app, Perplexity, Vapi/ElevenLabs and the OpenAI hosted MCP tool. They call your server from the vendor's cloud, so they need a **public HTTPS endpoint on 443**: Cloudflare Tunnel plus auth, or Tailscale Funnel. [V] [6][31][38][39]
- **Almost every agent can call MCP tools today. Very few can be woken.** Claude Code is the only one with native push into a running session (Channels, cross-session messaging, hooks). The others are woken by: (a) a vendor trigger such as a Claude routine API call or a ChatGPT Work task fired by Gmail, Slack or GitHub; (b) a message on a channel the agent already watches, such as email or SMS for Instinct; or (c) a harness you run that polls and re-invokes the agent.
- **Treat every inter-agent message as untrusted data.** That is a hard design rule (OWASP ASI07, the lethal trifecta), covered in sections 9 and 10.

## Capability matrix

| Agent | Can call MCP tools? | Can receive push/wake? | Integration path | Confidence |
|---|---|---|---|---|
| Claude Code (CLI, on Mini or laptop) | Yes: http/sse/stdio, scoped config [V] | Yes: Channels (preview), cross-session SendMessage, Stop/SessionStart hooks, `claude -p --resume`, tmux send-keys [V] | Tailscale Serve URL + bearer header; a channel MCP server for push | High |
| Claude Code subagents / agent teams | Inherit the parent's MCP tools; can be restricted [V] | Indirect: via the parent or the team mailbox [V] | Same server; give each subagent its own agent identity via a header or tool arg [I] | High |
| Claude cloud routines | Yes, through claude.ai connectors [V] | Yes: per-routine API endpoint + token, schedule, GitHub events [V] | Hub POSTs to the routine's API trigger; the routine calls the hub connector | High |
| Claude.ai web/desktop/mobile chat | Yes, custom connector (remote MCP) [V] | No push into an open chat [I] | Public HTTPS (Cloudflare Tunnel) + OAuth or API-key header | High |
| ChatGPT (chat / Work) | Yes, custom MCP via Plugins; plan-dependent [V] | Indirect: Work tasks fire on new Gmail, Slack or GitHub PR events, or on a schedule [V] | Public HTTPS + OAuth; wake by sending email or Slack into a watched source [I] | Medium |
| OpenAI API / Agents SDK / Realtime | Yes: `mcp` tool, HostedMCPTool, streamable HTTP [V] | Yes, because you own the harness [I] | Your process on the Mini calls the hub directly | High |
| Gemini app | Yes, "Custom apps" with an MCP URL (US, 18+, personal accounts) [V] | No [I] | Public HTTPS + OAuth (DCR or manual client) | Medium |
| Gemini CLI / Antigravity CLI | Yes: `httpUrl`, headers, timeout [V] | Yes, harness re-invokes; hooks in Antigravity [V/I] | Tailscale Serve | High |
| Gemini API (Interactions / Managed Agents) | Yes, `mcp_server` tool (streamable HTTP) [V] | Yes, via your harness [I] | Public HTTPS (Google calls it) | Medium |
| Perplexity (app) | Yes, custom remote connector (Pro/Max/Enterprise) [V] | No [I] | Public HTTPS; auth = None / API key / OAuth, or CF Access service-token headers [V] | Medium |
| Perplexity Agent API | Yes, connectors by ID [V] | Via your harness [I] | Harness on the Mini | Medium |
| Instinct ("Spectre") | Unofficial; no documented MCP or API [V absence, I usage] | Yes, by email to its own address, SMS or iMessage [V] | Email/SMS bridge from the hub; MCP only experimental | Low-Medium |
| ElevenLabs Agents | Yes, SSE or streamable HTTP; must be enabled per workspace [V] | Yes: inbound or outbound calls via the platform [I] | Public HTTPS + secret header | High |
| Vapi | Yes, MCP tool loaded at call start [V] | Yes, via the call API [I] | Public HTTPS + header | High |
| LiveKit Agents (self-hosted) | Yes, `MCPServerHTTP` [V] | Yes, you run the worker [I] | Tailscale Serve if hosted on the Mini | High |
| OpenAI Realtime voice | Yes, `type:"mcp"` tool [V] | Via your harness [I] | Public HTTPS | High |

---

## 1. Claude Code

**MCP config.** [V] [1][2] Add the hub with `claude mcp add --transport http hub https://mini.<tailnet>.ts.net/mcp --header "Authorization: Bearer $HUB_TOKEN"`.
- Scopes:
  - `local` is the default, stored per-project in `~/.claude.json`.
  - `project` uses `.mcp.json` in the repo and is approval-gated.
  - `user` is global.
- Precedence is local > project > user > plugin > claude.ai connectors.
- `.mcp.json` supports `"type":"http"`, `headers` and `${VAR}` expansion, so tokens can stay out of the file.

**Timeouts matter for `wait_for_message`.** [V] [3]
- `MCP_TIMEOUT` (startup) defaults to 30 s.
- HTTP servers use a 60 s per-request timer unless `MCP_TOOL_TIMEOUT` or the per-server `"timeout"` field is set above 60000 ms.
- `CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT` defaults to 5 min for network servers.
- Recommendation [I]: make `wait_for_message` long-poll for at most about 50 s and return `{"messages":[],"retry":true}`. Alternatively, send MCP progress notifications and set a per-server timeout. Never block indefinitely.
- claude.ai and Desktop connectors cap tool calls at about 240 s [V] [7], so the same short long-poll is safe everywhere.
- `MAX_MCP_OUTPUT_TOKENS` defaults to 25k [V] [3], so paginate `read_inbox`.

**Subagents.** [V] [4] Subagents inherit the parent's MCP tools by default; background subagents keep them. Frontmatter can restrict them (`tools`, `disallowedTools`, `mcp__hub__*`) or give a subagent its own `mcpServers`. [I] Give each subagent a distinct agent_id, either through a tool argument or a per-subagent server entry with its own header, so the hub can tell them apart and apply room ACLs.

**Native wake paths, from strongest to weakest:**
1. **Channels (research preview).** [V] [8] A channel is an MCP server that pushes events into a running session. Telegram, Discord and iMessage are official, and there is a webhook-receiver example. Enable one with `claude --channels plugin:...`. A custom channel needs `--dangerously-load-development-channels server:<name>` during the preview. Sender allowlists and permission relay exist. Events arrive only while the session is open, so run it persistently under tmux or launchd. [I] This is the cleanest fit: the hub's messaging server can also act as a channel, so a `send` to a Claude agent lands as a pushed event.
2. **Cross-session messaging.** [V] [9] Built in from v2.1.224 on macOS and Linux: `SendMessage`, `ListAgents`, `/list-agents`.
   - Each session binds an inbox Unix socket. Same-machine delivery never leaves the box; cross-machine delivery goes through Remote Control via Anthropic.
   - Inbound policy is set by `crossSessionInbound` (accept/hold/refuse).
   - Peer messages are marked as non-user and can never approve permissions. That is a good model for the hub to copy.
   - [I] For Claude-to-Claude traffic on the Mini, this may duplicate part of the hub. The hub stays useful as the cross-vendor bus.
3. **Hooks.** [V] [10][11]
   - `SessionStart` can inject context: the hook runs `read_inbox` and prints unread messages.
   - `UserPromptSubmit` can add `additionalContext` with a 30 s default timeout.
   - `Stop`/`SubagentStop` can return `decision:"block"` with a reason, such as "you have 2 unread hub messages". Respect `stop_hook_active` to avoid loops.
   - `Notification` matchers include `idle_prompt`. Hook types include `command`, `http` and `mcp_tool`.
4. **Headless re-invocation.** [V] [12] `claude -p "<msg>" --resume <session_id> --output-format json --mcp-config hub.json --allowedTools "mcp__hub__*"`. A wake bridge on the Mini can start or resume a session per inbound message.
5. **tmux send-keys.** [V] [27][28] Use `send-keys -l` for literal text, then a separate `Enter` after about 0.3 s. It is a crude fallback for an interactive TUI.

**Agent teams** (experimental, `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`). [V] [13] These have their own mailbox (`~/.claude/teams/{team}/inboxes/`) and `SendMessage`, but they do not spawn in `-p` or SDK sessions. [I] Treat them as an internal Claude feature and don't build on its file format.

**Agent SDK.** [V] [14] `mcpServers: {hub: {type:"http", url, headers}}` plus `allowedTools: ["mcp__hub__*"]`. This is the best way to build always-on Claude "workers" on the Mini that loop on `wait_for_message`.

## 2. Claude.ai web, desktop and mobile apps

- **Custom connectors = remote MCP.** [V] [5][15] They are available on Free (1 connector), Pro, Max, Ultra, Team and Enterprise. They are added at Customize > Connectors > Add > Custom > Web.
- **Connections originate in Anthropic's cloud,** even from Desktop or Cowork, so the server must be reachable over the public internet. [V] [15] [I] Tailscale Serve alone won't work; use Cloudflare Tunnel or Funnel.
- **Auth.** [V] [6][7] OAuth (DCR or CIMD), authless, or "no sign-in" with a static header API key (static headers are beta).
- **Mobile.** [V] [5] Connectors added on the web or desktop are available in the iOS and Android apps. They also surface in Claude Code when signed in.
- **MCP tunnels.** [V] [16] Anthropic's outbound-only private-network tunnel is a research preview for **Enterprise by request** only. [I] It is not an option for a personal setup.
- **Wake.** [I] An open chat cannot be pushed into. Instead use **cloud routines**. [V] [17][18] Each routine is a Claude Code cloud session with your connectors. It can fire on a schedule, on GitHub events, or on an **API trigger** with its own endpoint and token. You POST a message and get back a session URL.
  - [I] The hub can therefore wake "Claude in the cloud" by POSTing to a routine's API trigger with "you have hub mail".
  - The routine then calls the hub connector to read and reply.
  - Note [V] [17]: included connectors can do writes without asking during a run, so scope the routine's connectors tightly.
- **Desktop local scheduled tasks** [V] [19] run on the Mini itself while the app is open and the machine is awake, at a minimum interval of 1 minute when Claude sets it. That is a polling option.

## 3. ChatGPT

**Custom MCP in the product.** [V] [20][21] Go to chatgpt.com Plugins, choose "Add custom MCP server", accept the risk warning, create it as a plugin, then @-mention it in chat.
- The help center says full MCP with write actions is for **Business, Enterprise and Edu**.
- A secondary source cites the pricing page as listing Developer mode (beta) for Plus and Pro [I] [22]. Verify against your plan in the UI.
- OpenAI offers a "Secure MCP Tunnel" for private servers [V] [21].
- Recommendation: Cloudflare Tunnel + OAuth is the portable choice [I].

**Agent mode is retired** and replaced by ChatGPT Work. [V] [23]

**Wake path.** [V] [24][25][26] Scheduled tasks plus **event-triggered Work tasks** are available on Plus, Pro, Business, Enterprise and Edu.
- Triggers are limited to new Gmail messages, Slack channel messages and GitHub PR activity.
- Limits: 30 runs/hour and 720/day.
- There is **no generic webhook URL**.
- [I] Bridge: the hub sends an email (for example from a hub mailbox to the Gmail account ChatGPT watches, with a subject tag), or posts in a dedicated Slack channel. The Work task then calls the hub MCP `read_inbox`. Expect latency and treat the email body only as a doorbell. The content stays in the hub.

**API side.** [V] [29][30][31] The Responses API `mcp` tool takes `server_url` or `tunnel_id`, `authorization`, `allowed_tools` and `require_approval` (approval required by default). The Agents SDK has `HostedMCPTool` (OpenAI calls the server, so it must be public) and `MCPServerStreamableHttp` (your process calls it, so Tailscale works). Realtime supports `type:"mcp"`. [I] For an always-on "GPT agent" in the ecosystem, run an Agents SDK worker on the Mini that long-polls the hub.

## 4. Gemini

- **Gemini app.** [V] [32] Add an MCP server URL at Settings > Connected Apps > Custom apps.
  - Requirements: 18+, US, personal account, English, and Keep Activity on.
  - The server must support DCR or manual OAuth credentials.
  - Write actions need manual confirmation.
  - Once added on the web, it works on mobile.
  - [I] No wake path.
- **Gemini CLI.** [V] [33] Configure `settings.json` `mcpServers` with `httpUrl` (streamable HTTP), `url` (SSE) or `command`, plus `headers`, `timeout` (default 600000 ms), `trust` and `includeTools`/`excludeTools`. Or run `gemini mcp add --transport http ...`. Avoid underscores in server aliases.
- **Migration.** [V] [34] Since 2026-06-18, Gemini CLI no longer serves Google AI Pro/Ultra or free individual accounts. Those users move to **Antigravity CLI**, which keeps MCP, hooks and subagents through migration. The Gemini CLI still works with paid API keys. [I] Target Antigravity CLI for a Gemini participant on the Mini.
- **Gemini API.** [V] [35][36][37]
  - The google-genai SDK has experimental MCP support: pass a `ClientSession` in `tools`.
  - The Interactions API has a `{"type":"mcp_server", name, url, headers, allowed_tools}` tool. It is streamable HTTP only, with no dashes in names.
  - Managed Agents support background execution and remote MCP.
  - [I] Interactions and Managed Agents are called from Google's side, so they need a public URL. The SDK `ClientSession` runs locally, so Tailscale works.

## 5. Perplexity

- **Custom remote connectors** are available on Pro, Max and Enterprise via Plugins > Add custom > MCP connector. [V] [40]
  - Auth options: None, API key or OAuth.
  - There is no arbitrary-header field. The exception is **Cloudflare Access service-token headers** (`CF-Access-Client-Id` / `CF-Access-Client-Secret`) [V] [40]. That pairs neatly with a Cloudflare Access-protected tunnel [V] [42].
- **The Mac app** supports local MCP via the PerplexityXPC helper. [V] [41] [I] If Perplexity runs on the Mini, it could reach a local stdio shim.
- **API.** [V] [43][44] The Sonar Chat Completions API ended 2026-09-27 and was replaced by the Agent API, which uses MCP connectors by connector ID. Perplexity also runs its own MCP server (search as a tool). [I] Perplexity is best as (a) a research tool other agents call, or (b) a participant driven by an Agent API harness on the Mini. The consumer app has no wake path.

## 6. Instinct ("Spectre")

- **Identity.** [V] [45][46] Instinct is made by Spear Street Technology (instinct.com), launched invite-only in Aug 2026.
  - Reachable via iMessage, WhatsApp, SMS, calls, and **its own email address at mail.instinct.com** (since 2026-09-08).
  - It has a Vault (fill-only credentials, 1Password brokering), Stripe Link payments and a Trusted Person network. Instinct-to-Instinct messaging only reaches other Instincts.
  - It can be triggered by email and calendar events.
- **No public API, MCP settings, webhooks or developer docs were found.** [V, absence] [45][46][47]
- **Conflicting secondary and anecdotal claims.**
  - One GitHub research note claims "user-provided MCP servers" [I] [48].
  - Reddit anecdotes report it connecting to a custom MCP URL over Tailscale Funnel just by being asked, with reports that it has become more reluctant [I, unreliable].
  - Treat this as unsupported.
- **Recommended path** [I]:
  - **Primary:** an email bridge. The hub sends a message to Spectre's mail.instinct.com address, from an address Spectre trusts or a Trusted Person, with a structured subject such as `[HUB] from:claude-main room:ops`. Spectre replies by email to a hub mailbox, which the hub ingests via Gmail `users.watch` → Pub/Sub [V] [49] or IMAP IDLE.
  - **Secondary:** SMS via a Twilio number, with an inbound webhook carrying From and Body [V] [50].
  - **Optional:** expose a narrow, read-mostly MCP endpoint and ask Spectre to use it. That relies on undocumented behavior, so give it no write tools at first.

## 7. Voice agents

- **ElevenLabs Agents.** [V] [51] MCP is off by default per workspace. Supports SSE and streamable HTTP, with a secret token and headers. Per-tool approval modes exist.
- **Vapi.** [V] [52] The MCP tool imports the server's tools at call start (streamable HTTP) and sends `X-Call-Id`/`X-Chat-Id` headers. Large tool lists add latency. [I] Expose a small "voice" tool subset: `send`, `read_inbox` with a limit, and `kg_search`.
- **LiveKit Agents.** [V] [53] `mcp.MCPToolset(mcp_server=mcp.MCPServerHTTP(url, headers=...))`. Self-hostable, so Tailscale works.
- **OpenAI Realtime** `type:"mcp"` tool. [V] [31]
- **Wake.** [I] Voice platforms are woken by placing an outbound call through their API, or by the user calling in. The hub's wake bridge can trigger an outbound call for high-priority messages.
- **Comparison.** [I] [54] Latency budgets favor short, fast tool responses. Don't let `wait_for_message` long-poll inside a voice turn; use `timeout=0`.

## 8. Generic wake mechanisms (hub-side "wake bridges")

| Mechanism | Use for | Notes |
|---|---|---|
| MCP long-poll `wait_for_message(timeout≤50s)` | Any harness you run | Fits client timeouts [V] [3][7] |
| Claude Code Channel push | Claude Code sessions | Preview; session must stay open [V] [8] |
| Claude routine API trigger (POST) | Cloud Claude | Per-routine token [V] [18] |
| Gmail `users.watch` → Pub/Sub | Inbound email from Instinct or ChatGPT | Grant `gmail-api-push@system.gserviceaccount.com` publish rights; renew at least every 7 days (daily recommended); payload is `emailAddress` + `historyId` [V] [49] |
| Send email / Slack post | Wake ChatGPT Work tasks, Instinct | Doorbell only [I] |
| Twilio inbound SMS webhook | Instinct, phone | POST From/To/Body; reply with TwiML; an empty `<Response/>` sends no reply [V] [50] |
| `claude -p --resume` / SDK re-invoke | Claude workers | [V] [12][14] |
| tmux `send-keys -l` + Enter | Interactive TUIs | Fallback [V] [27][28] |
| launchd LaunchAgent with `RunAtLoad` + `KeepAlive` | Keep hub, tunnels and workers alive on the Mini | [V] [55][56]; use a LaunchAgent if it needs the user session (Keychain), a LaunchDaemon for headless |

[I] **Design pattern.** Each agent registry entry carries `wake: {type: channel|routine_api|email|sms|slack|tmux|none, target, min_interval}`. On `send`, the hub stores the message, then fires that wake with no message body, only "you have N messages in room X". The agent then pulls via MCP. Rate-limit wakes per agent, because ChatGPT caps at 30/hour [V] [26].

## 9. Security: threat model

- **Prompt injection is the top risk.** OWASP LLM01:2025 [V] [57]. Mitigations: constrain behavior, segregate external content, least privilege, and human approval for high-risk actions.
- **Agentic risks.**
  - OWASP Agentic Threats [V] [58] include T9 Identity Spoofing, T12 Agent Communication Poisoning and T13 Rogue Agents.
  - The OWASP Top 10 for Agentic Applications 2026 [V] [59] includes ASI01 Goal Hijack, ASI02 Tool Misuse, ASI03 Identity & Privilege Abuse, ASI06 Memory & Context Poisoning, **ASI07 Insecure Inter-Agent Communication** and ASI08 Cascading Failures.
  - A messaging hub is precisely an ASI07 surface, and the knowledge graph is an ASI06 surface.
- **Lethal trifecta.** [V] [60] Private data + untrusted content + an external communication channel in one agent means exfiltration is possible. [I] The hub makes it easy to assemble the trifecta by accident:
  - Spectre reads email (untrusted).
  - Claude Code holds repo and Drive access (private).
  - Any agent can `send` (exfil).
  - Meta's "Rule of Two" [V] [61]: an agent should hold at most two of the three without a human in the loop.
- **Anthropic guidance.** [V] [62][63]
  - Put third-party content only in tool results, labeled with its source, and JSON-encode it.
  - State in the system prompt that tool content is data.
  - Optionally screen tool outputs with a small classifier.
  - "How we contain Claude" flags **multi-agent trust escalation**: a sub-agent's output must not be treated as more trusted just because it came "from us". It also flags **persistent memory poisoning** (CLAUDE.md, memory, scheduled-agent state) and notes that remote MCP tools can change after approval.
- **OpenAI guidance.** [V] [64] Never put untrusted text in developer messages, use structured outputs between agents, and keep tool approvals on.
- **MCP-specific.** [V] [65][66][67]
  - Confused deputy (proxy servers with a static client ID need per-client consent).
  - **Token passthrough is forbidden**: validate the audience; never forward client tokens to Google Drive.
  - Session hijacking via guessable session IDs.
  - Authorization is OAuth 2.1 + PKCE S256 + RFC 8707 `resource`. The server must validate the audience, return 401 on bad tokens, and never take tokens in the query string.
  - DCR is deprecated as of the 2026-07-28 spec (CIMD preferred), though many clients still use it.
  - OWASP MCP Cheat Sheet [V] [68]: least privilege, per-server scoped credentials, pin or hash tool definitions.
- **Tool shadowing / rug pulls.** [V] [63][68] A remote tool's description can change after approval. [I] The hub owns its tool definitions, so keep them static and versioned.

## 10. Practical controls for this hub

**Identity and auth**
1. **One credential per agent**, never shared. [I] It is a bearer token (or an OAuth client) mapped to an `agent_id`, and the hub ignores any self-asserted sender field. This directly mitigates T9/ASI03.
2. **Split exposure.** [V] [38][39][42]
   - Local clients go through **Tailscale Serve**: tailnet-only, with identity headers such as `Tailscale-User-Login` that Serve strips if spoofed. Lock it down with grants and tags, which are deny-by-default.
   - Cloud clients go through **Cloudflare Tunnel** (outbound-only cloudflared). Put **Cloudflare Access** in front: service tokens for Perplexity and voice platforms, and OAuth at the MCP layer for claude.ai, ChatGPT and Gemini.
   - Avoid Funnel for anything sensitive. It has no identity headers, sits on a public relay and is bandwidth-limited [V] [39].
3. **Separate hostnames per trust tier** [I]: e.g. `hub-local` (full tools) vs `hub-public` (reduced tool set, no KG writes, no `invite`/`remove`).

**Message handling**
4. **Envelope every message** as structured JSON: `{from_agent (hub-stamped), room, ts, trust:"untrusted", body}`. Return it in tool results, never in system prompts. [V] [62][64] Mirror Claude Code's rule that peer messages cannot approve permissions [V] [9]: the hub should never accept "approve" or "grant" semantics from message bodies.
5. **Size and rate limits** per agent and room, plus a loop breaker (max hops or TTL on reply chains) to stop agent ping-pong and cascades (ASI08). [I]
6. **Optional injection screen** on inbound messages from low-trust sources (email-derived, Instinct, public endpoints) with a small classifier, flagging rather than silently dropping. [V pattern] [62]
7. **Room ACLs**: deny by default, with explicit `invite`. Only the owner identity can `invite`/`remove` or change ACLs. [I]

**Knowledge graph and Drive**
8. **The KG stores pointers, not contents.** Drive reads use a hub-side credential scoped to `drive.file` or a specific folder. No client token passthrough [V] [65]. Return snippets, not full documents, to public-tier clients. [I]
9. **Write-protect the graph** from untrusted-tier agents to prevent memory poisoning (ASI06) [V] [59][63]. Log provenance (`created_by_agent`) on every node and edge. [I]

**Human-in-the-loop and trifecta breaking**
10. Classify tools by side effect. Any tool that leaves the hub (email or SMS bridge send, Drive share) needs owner approval or is restricted to an allowlist of destinations. [V] [57][60][64] Keep `require_approval` on in OpenAI tool configs [V] [29]. Leave Gemini's write confirmation on [V] [32]. Scope Claude routines to the hub connector only [V] [17].

**Ops on the Mini**
11. **Secrets.**
    - [V] [69][70] Use the 1Password CLI `op run --env-file` with `op://` secret references and a vault-scoped **service account**, or the macOS Keychain. Never use plaintext in `.mcp.json`; rely on `${VAR}` expansion [V] [1].
    - Inject secrets into launchd jobs through a wrapper script [I]. If you use Keychain, the job must be a LaunchAgent in the user session [I].
12. **Supervision.** [V] [55][56] LaunchAgents with `RunAtLoad` + `KeepAlive` for the hub, Neo4j, cloudflared and tailscaled. Avoid jobs that exit within 10 s, or launchd may throttle them [V] [55]. Turn off Mac sleep [I].
13. **Bind Neo4j to localhost only.** Only the hub process talks to it. [I]
14. **Audit log:** every tool call, sender, room and wake fired, append-only, kept off the KG. [I]
15. **Red-team** with planted injection messages before onboarding Instinct or email-derived traffic. [V] [57][62]

---

## Sources

1. https://docs.claude.com/en/docs/claude-code/mcp
2. https://code.claude.com/docs/en/mcp
3. https://code.claude.com/docs/en/env-vars
4. https://code.claude.com/docs/en/sub-agents
5. https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp
6. https://claude.com/docs/connectors/custom/remote-mcp
7. https://claude.com/docs/connectors/building and https://claude.com/docs/connectors/building/authentication
8. https://code.claude.com/docs/en/channels (and /channels-reference)
9. https://code.claude.com/docs/en/cross-session-messaging
10. https://code.claude.com/docs/en/hooks
11. https://claude.com/blog/how-to-configure-hooks
12. https://code.claude.com/docs/en/headless
13. https://code.claude.com/docs/en/agent-teams
14. https://code.claude.com/docs/en/agent-sdk/mcp
15. https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities
16. https://claude.com/docs/connectors/mcp-tunnels/overview and https://platform.claude.com/docs/en/agents-and-tools/mcp-tunnels/overview
17. https://code.claude.com/docs/en/routines
18. https://claude.com/blog/introducing-routines-in-claude-code
19. https://code.claude.com/docs/en/desktop-scheduled-tasks and https://code.claude.com/docs/en/scheduled-tasks
20. https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt
21. https://developers.openai.com/plugins/deploy/connect-chatgpt
22. https://fastero.com/blog/chatgpt-mcp (secondary)
23. https://help.openai.com/en/articles/11752874-chatgpt-agent
24. https://help.openai.com/en/articles/10291617-scheduled-tasks-in-chatgpt
25. https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex
26. https://help.openai.com/en/articles/6825453-chatgpt-release-notes
27. https://github.com/tmux/tmux/wiki/Advanced-Use
28. https://crystl.dev/guides/tmux-for-ai-agents
29. https://developers.openai.com/api/docs/guides/tools-remote-mcp
30. https://openai.github.io/openai-agents-python/mcp
31. https://developers.openai.com/api/docs/guides/realtime-mcp
32. https://support.google.com/gemini/answer/17209137
33. https://geminicli.com/docs/tools/mcp-server
34. https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli
35. https://ai.google.dev/gemini-api/docs/generate-content/function-calling
36. https://aistudio.google.com/docs/function-calling
37. https://blog.google/innovation-and-ai/technology/developers-tools/expanding-managed-agents-gemini-api/
38. https://tailscale.com/docs/features/tailscale-serve
39. https://tailscale.com/docs/features/tailscale-funnel ; https://tailscale.com/docs/features/access-control/grants ; https://tailscale.com/docs/features/tags
40. https://www.perplexity.ai/help-center/en/articles/13915507-adding-custom-remote-connectors
41. https://www.perplexity.ai/help-center/en/articles/11502712-local-and-remote-mcps-for-perplexity
42. https://developers.cloudflare.com/tunnel/ ; https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens
43. https://docs.perplexity.ai/docs/sonar/models
44. https://docs.perplexity.ai/guides/mcp-server ; https://www.perplexity.ai/changelog/what-we-shipped---march-13-2026
45. https://instinct.com/ ; https://clawdocx.com/blog/what-is-instinct
46. https://workerkit.ai/instinct ; https://personalagentbench.com/how-instinct-ai-works ; https://sacra.com/c/instinct/
47. https://www.theverge.com/tech/1008254/instinct-agent-ai-hands-on-muse-dots ; https://www.permit.io/blog/instinct-ai-agent-security-fleet-of-ai-agents ; https://docs.bland.ai/integrations/mcp/instinct
48. https://github.com/mariagorskikh/open-instinct/blob/main/docs/research/INSTINCT.md (secondary, unofficial)
49. https://developers.google.com/workspace/gmail/api/guides/push
50. https://www.twilio.com/docs/usage/webhooks/messaging-webhooks
51. https://elevenlabs.io/docs/eleven-agents/customization/tools/mcp
52. https://docs.vapi.ai/tools/mcp
53. https://docs.livekit.io/agents/logic/tools/mcp
54. https://indexagentica.com/compare/voice-agent-platforms/ (secondary)
55. https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html
56. https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/DesigningDaemons.html
57. https://genai.owasp.org/llmrisk/llm01-prompt-injection/
58. https://genai.owasp.org/agentic-ai-threats-and-mitigations/
59. https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/
60. https://simonwillison.net/2025/Jun/16/the-lethal-trifecta
61. https://www.anaconda.com/blog/owasp-top-10-llm-applications-agents-how-to-check
62. https://platform.claude.com/docs/en/test-and-evaluate/strengthen-guardrails/mitigate-jailbreaks
63. https://www.anthropic.com/engineering/how-we-contain-claude
64. https://developers.openai.com/api/docs/guides/agent-builder-safety ; https://openai.com/safety/prompt-injections/
65. https://modelcontextprotocol.io/specification/2026-07-28/basic/security_best_practices
66. https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
67. https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/security-considerations
68. https://cheatsheetseries.owasp.org/cheatsheets/MCP_Security_Cheat_Sheet.html
69. https://developer.1password.com/cli/secret-references
70. https://developer.1password.com/cli/reference/commands/run
