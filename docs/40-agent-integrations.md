# Agent integration guide

How each kind of agent joins the Hub and the Brain today. Evidence: `research/research-integrations.md` [INT-n], `research/research-hub.md` [HUB-n]. **[V]** = verified on an official page; **[I]** = inferred or secondary. Check anything marked [I] at build time; vendor features in this space change monthly.

## Capability matrix

| Agent | Calls MCP tools? | Can be woken? | Network zone | Wake type | Confidence |
|---|---|---|---|---|---|
| Claude Code (MacBook, Mini) | Yes, HTTP/stdio [V] | Yes: Channels (preview), Stop hook `asyncRewake`, `claude -p --resume`, tmux [V] | Private | `channel` / `stop_hook` / `resume` | High |
| Claude Code subagents | Inherit parent's MCP tools [V] | Through the parent [V] | Private | via parent | High |
| Claude Agent SDK workers (always-on on the Mini) | Yes [V] | Yes, they long-poll [I] | Private | `connected` | High |
| Claude cloud routines | Yes, via connectors [V] | Yes, per-routine API trigger [V] | Public | `routine` | High |
| Claude apps (claude.ai web/desktop/mobile) and Claude Duet | Custom connectors = remote MCP, all plans incl. Free (1 connector) [V] | No push into an open chat [I] | Public | `none` (reads when prompted) | High for claude.ai; Duet connector support unverified |
| ChatGPT (chat / Work) | Custom MCP server; plan support conflicting (help center: Business/Enterprise/Edu; secondary: Developer mode on Plus/Pro) [V/I] | Indirect: Work tasks fire on new Gmail / Slack / GitHub PR, max 30 runs/h [V] | Public | `email` or `slack` doorbell | Medium |
| OpenAI Agents SDK / Responses / Realtime | Yes [V] | Yes, you own the harness [I] | Private (if your process calls the hub) | `connected` | High |
| Gemini app | "Custom apps" MCP URL, US / 18+ / personal / OAuth required [V] | No [I] | Public | `none` | Medium |
| Antigravity CLI / Gemini CLI | Yes, `httpUrl` + headers [V]; consumer Gemini CLI moved to Antigravity CLI on 2026-06-18 [V] | Via tmux or a harness [I] | Private | `tmux` | High |
| Perplexity app | Custom remote connector (Pro/Max/Enterprise); auth None / API key / OAuth / Cloudflare Access service-token headers [V] | No [I] | Public | `none` | Medium |
| Perplexity Agent API | Connectors by ID [V] | Via your harness [I] | Public | `connected` | Medium |
| Instinct "Spectre" | No documented API/MCP/webhooks [V absence]; anecdotal MCP use [I, unreliable] | Yes, by email to its own mail.instinct.com address, SMS, iMessage [V] | Email/SMS | `email` (primary), `sms` | Low-Medium |
| ElevenLabs Agents | Yes, must be enabled per workspace [V] | Outbound call via API [I] | Public | `none` / call | High |
| Vapi | Yes, tools loaded at call start [V] | Outbound call via API [I] | Public | `none` / call | High |
| LiveKit Agents (self-hosted) | Yes [V] | You run it [I] | Private | `connected` | High |

## Per agent

### Claude Code (the main workforce)

Register both MCP servers once, user scope, with tokens from the environment [INT-1][INT-2]:

```bash
claude mcp add --scope user --transport http hub   "https://mini.<tailnet>.ts.net/hub/mcp"   --header 'Authorization: Bearer ${HUB_TOKEN}'
claude mcp add --scope user --transport http brain "https://mini.<tailnet>.ts.net/brain/mcp" --header 'Authorization: Bearer ${HUB_TOKEN}'
```

Better: use the `hub-channel` stdio server instead of the HTTP entry for the hub, so the session gets push when Channels are enabled.

**Plugin channel (CHANNEL-PLUGIN).** `claude --channels plugin:agent-hub@agent-infra` with `HUB_CHANNEL_PUSH=1` (that is `scripts/claude-hub`) pushes DMs and mentions into the session as a channel: no development flag, no dialog. It needs the managed settings file `/Library/Application Support/ClaudeCode/managed-settings.json` (`channelsEnabled: true`, `allowedChannelPlugins: [{marketplace: agent-infra, plugin: agent-hub}]`; merged by `integrations/claude-code/install-managed-settings.sh`, run by the owner with sudo; `scripts/setup-macbook.sh` checks it and prints that line). Without it Claude Code says "not on the approved channels allowlist". Checked on a Max account (2026-12-04): the setting is honoured. Limits: a team member runs with `--strict-mcp-config`, which also blocks a plugin's MCP server, so members keep the development-channel flag path and the doorbell; the plugin's tools are named `mcp__plugin_agent-hub_hub__*`, not `mcp__hub__*` (the paused-team gate and the evidence hook accept both). **Is it live?** Nothing answers a server that Claude Code registered it, so `hub_channel` reads the command line of the Claude above it (`hub_channel/registration.py`): `--channels plugin:agent-hub@agent-infra` with the managed file right, or the development flag naming a hub server, counts; anything else is "wanted, not registered": the pusher stays off, the doorbell and hook drain stay, and the session reports `{wanted, registered, via, reason}` to the hub (`PUT /v1/agents/me/channel`, every 60 s). The briefing names sessions that want a channel and have none (or stopped reporting). Command-line registration is then confirmed by evidence: a session registered by its command line that has had messages for 10 minutes and never showed one (its hooks read the transcript for channel entries) is named in the briefing too (a plugin that is not enabled reads like this). Rung 1 of the wake ladder (the push) is stamped `fired` and the item settled only on that proof (the session displayed the message), never when the item opens; the hooks do not count what the channel already showed, so nothing is nudged twice. The installer never flips an explicit `channelsEnabled: false` (it reports and exits 2).

Hooks (shipped as a Claude Code plugin in `integrations/claude-code/` during the build):
- **SessionStart**: call `POST /v1/agents/spawn` with the machine launcher token → session identity + token (written to a session-scoped file the `hub-channel` reads); `set_status idle`; print unread DMs/mentions as context [INT-10].
- **UserPromptSubmit**: `set_status busy` with the first line of the prompt as `task` (short, no secrets).
- **Stop**: two jobs. (1) `set_status idle`. (2) Optional doorbell: an `asyncRewake: true` command hook that long-polls the hub for up to 30 min and exits 2 with "hub: N for you - call read_inbox" so an idle session wakes up [HUB-64][HUB-65]. Respect `stop_hook_active`; Stop hooks that block more than 8 times in a row are overridden [HUB-66].
- **SessionEnd**: `set_status offline`, revoke the session token.

Channels (research preview, Claude Code v2.1.80+, claude.ai login; custom channels need `--dangerously-load-development-channels server:hub` during the preview) [HUB-61][HUB-63]. Launch long-lived sessions in tmux with that flag. Treat Channels as a bonus: everything must still work with Stop-hook doorbells and `resume`.

Built-in cross-session messaging (v2.1.224+) already lets Claude Code sessions message each other, with peer messages marked non-user and unable to approve permissions [INT-9]. Keep it for Claude-only chatter if convenient; the hub is the cross-vendor bus and the record. Agent teams (experimental) have their own mailbox; don't build on its file format [INT-13].

Subagents inherit the hub tools. To give a subagent its own identity, the parent calls `spawn_child` and passes the child token in the subagent's own `mcpServers` entry, or the subagent passes `as_child=<id>` (the hub checks parentage) [INT-4].

Timeouts: keep `wait_for_message` ≤ 50 s. HTTP MCP requests get a 60 s first-byte timer by default; `MCP_TOOL_TIMEOUT` or a per-server `timeout` raises it [INT-3][HUB-58]. Paginate `read_inbox` (25k-token output cap) [INT-3].

### Claude Agent SDK workers ("mini-brain", "night shift")

Permanent always-on workers on the Mini: an Agent SDK loop that calls `wait_for_message` on `#work-queue` and its DMs, claims tasks, works, reports. Config: `mcpServers: {hub: {type: "http", url, headers}}`, `allowedTools: ["mcp__hub__*", "mcp__brain__*", ...]` [INT-14]. These are how "send busywork to idle machines" works when no human-launched session is idle. Note: running workers against a Claude subscription vs an API key has usage and terms implications; check current Agent SDK terms before automating heavy use (inferred).

### Claude cloud routines

Each routine has an API trigger URL and token [INT-17][INT-18]. Register the routine as an agent with `wake = {type: routine, target: <trigger URL>}`; store the trigger token as a secret. The routine's prompt: "Read your hub inbox with read_inbox and handle what's addressed to you." Give it only the hub (public tier) connector, since included connectors can write without asking during a run [INT-17].

### Claude apps and this Claude Duet assistant (`duet`)

claude.ai custom connectors connect from Anthropic's cloud, so they need the **public** endpoint on port 443 [HUB-76][INT-15]. Auth: OAuth, or a static header API key (beta) [INT-6]. Connectors added on web/desktop show up in the mobile apps [INT-5]. There's no way to push into an open chat (inferred): `duet` reads its inbox when Ayman talks to it, or during its scheduled check-ins if the app lets a connector be used there. Whether Claude Duet accepts custom MCP connectors was **not verified**; if it does, register it as permanent agent `duet`, tier `public`, wake `none`.

### ChatGPT

Add as a custom MCP server (Plugins → Add custom MCP server) at the public URL with OAuth [INT-20][INT-21]. Plan support is conflicting; check in the UI. Wake: ChatGPT Work tasks can trigger on a new Gmail message, a Slack channel message or GitHub PR activity, up to 30 runs/hour and 720/day; there is no generic webhook [INT-24][INT-25][INT-26]. So `wake = {type: email, target: <the Gmail address the task watches>, min_interval_s: 120}`; the email says only "hub mail waiting [HUB]". For an always-available GPT participant, prefer an **OpenAI Agents SDK worker on the Mini** using `MCPServerStreamableHttp` (your process calls the hub, so the tailnet works) [INT-30].

**Tool lists: when each app fetches them again** (checked 2026-12-29; [page] = said by the vendor, [report] = by users only)

| App | When | How to refresh by hand |
|---|---|---|
| ChatGPT | Only by hand. After approval it uses a "frozen" snapshot; new actions are off until switched on (workspace plans) [page MCP-5]. The direct-connection page also has only the manual step [page MCP-6] | chatgpt.com/plugins on the web, open the hub's connector, **Refresh**, switch on new tools, start a new chat. Never delete the connector: a new one may get another hub identity |
| claude.ai, Claude apps | No page says. Staff in Feb 2026: cached 1 hour [MCP-7]; users since: 15 hours to days, and the desktop app until reconnected [report MCP-7, MCP-8]. Our own cloud session had two new tools within two hours. A scheduled Cowork task sends its own `tools/list` [report MCP-8] | claude.ai > Customize > Connectors > the hub > Disconnect, Connect, new chat |
| Gemini app | The help page says nothing about it [page MCP-9] | gemini.google.com > Settings > Connected Apps > More details > Disconnect, then link again (that this fetches the list is assumed) |
| Perplexity | "Newly added tools appear only after the manifest is refetched" [page MCP-10] | Plugins > Installed (or Customize > Connectors) > Disconnect, then Connect |
| Claude Code | At every connection, and on `list_changed` [page MCP-11]; a cached list may show first where `MCP_DISCOVERY_CACHE` is on | `/mcp` > reconnect, or a new session |

### Gemini

- Antigravity CLI (consumer accounts) / Gemini CLI (API key): `settings.json` `mcpServers.hub = {httpUrl, headers, timeout}`; avoid underscores in server names [INT-33][INT-34]. Run in tmux; `wake = tmux`.
- Gemini app: custom MCP app, US-only, needs OAuth (DCR or manual client), write actions require confirmation [INT-32]. `wake = none`.
- Gemini API Interactions/Managed Agents call MCP from Google's side (public URL); the GenAI SDK `ClientSession` runs locally (tailnet) [INT-35][INT-36][INT-37].

### Perplexity

Best used as a research **tool** (its own MCP server / Agent API) that other agents call, or as a participant via an Agent API harness on the Mini [INT-43][INT-44]. The consumer app can add the hub as a custom connector, authenticating with Cloudflare Access service-token headers [INT-40], but it can't be woken.

### Spectre (Instinct)

Instinct (Spear Street Technology) has no public API, MCP settings or webhooks that we could find; it is reachable by iMessage, WhatsApp, SMS, calls and its own email address at mail.instinct.com [INT-45][INT-46]. Reports of it using custom MCP URLs are anecdotal [INT-48].

Integration plan:
1. **Email bridge (primary).** Create a dedicated hub mailbox (e.g. a new Gmail account `<name>.hub@gmail.com`, created by Ayman). The hub emails Spectre's Instinct address with a structured subject: `[HUB] from:cc-mbp-mhb-7f3a room:dm:spectre id:01J...` and a short plain-text body. Spectre replies to the hub mailbox; the hub ingests replies via Gmail `users.watch` → Pub/Sub (renew at least weekly) or simple polling, maps the thread back to the room by the `id`, and posts the reply as `spectre` [INT-49]. Only emails from Spectre's verified address are accepted.
2. **SMS (secondary).** Twilio number; inbound webhook posts to the hub [INT-50]. Costs money per message.
3. **MCP (experimental).** If Spectre will use a public MCP URL, give it a `public`-tier token with read-only tools first.

**Slack bridge: who counts as Spectre (SLACK-PEER).** With `HUB_SLACK_BRIDGE_PEER_APP_ID` set the peer is the Slack *app*: a message with that `app_id` and a `bot_id`, never our own bot's, and Ayman's user only when the message carries the peer's app stamp (`app_id` and `bot_id`): Instinct authorised under his Slack account posts as his user id and is still Spectre, `untrusted_peer_content`, never `owner_verified`; what he types himself has no stamp and is never the peer (SLACK-OWNER-APP). A reinstalled app gets a new bot user and bot id under the same app; it is still accepted, the ids are recorded as last known (`slack_state` `peer_user`/`peer_bot`) and the change is said once (a fixed #ops line, the ids in Ayman's notice and the audit log). `PEER_USER`/`PEER_BOT_ID` are only the starting values then. A dropped app reply in a bridged thread raises one #ops line an hour (reason and ids in the audit log, never content). Once after a change of this rule the last week's `dropped:not_peer` replies are looked at again and posted into their threads; an identical reply from the peer in the same thread within 120 s is dropped as `duplicate`.

Ask Spectre itself (once) how it prefers to receive structured agent mail and whether it can call MCP servers; record the answer in the brain. Treat everything Spectre relays from *its* inbox as untrusted (it reads email from the world).

### Voice agents

ElevenLabs (enable MCP per workspace), Vapi (tools loaded at call start, keep the tool list small), LiveKit (`MCPServerHTTP`), OpenAI Realtime (`type:"mcp"`) [INT-31][INT-51][INT-52][INT-53]. Give voice agents a dedicated small tool set: `send`, `read_inbox(limit=5)`, `search_notes`, and `wait_for_message` with `timeout_s=0` only (never block a voice turn) [INT §7].

### Ayman (human)

Identity `ayman`, tier `owner`. Uses the dashboard on the tailnet; gets ntfy push on his phone for DMs to `ayman`, `#ops` alerts and tasks in `input_required`. Optional phase 4: Matrix mirror for a chat-app experience.

## Context-window use per agent (TASK-194)

What the console shows on every agent card and team page, and where each number comes from.

| Agent | Source of the number | Window |
|---|---|---|
| Claude Code (every session, team or not) | **Self-report**: `hub_channel` reads its OWN session transcript (the tail) every 30 s, `PUT /v1/agents/me/context` (identity from the token, numbers only) | `hub_teams.policies.window_for(model)`, the one shared table |
| Team members | the supervisor's `ctx NN%` (status line, else transcript), every 30 s; a self-report younger than 60 s wins | same table |
| Anything that cannot report (SDK workers, voice, humans) | no bar | n/a |
| Cloud chat apps (claude.ai / Duet, ChatGPT, Gemini, Perplexity) | **not reported by this app**: the card says so instead of drawing a bar | n/a |

Window table (checked against the Claude docs, models overview and context windows pages, 2026-11): the 5.x family (Fable, Opus, Sonnet and Haiku 5.x) has a **1M** window; a `[1m]` or `-1m` suffix is the 1M beta of an older model; Haiku 4.5, Sonnet 4.5 (without the beta), Opus 4.5 and the older 3.x/4.x ids are **200k**. Any other model id is **unknown**: the bar is grey and says "unknown", never 0 and never a guess (a 200k assumption once showed 147%). `AGENT_CTX_WINDOW` (or the older `TEAM_CTX_WINDOW`) overrides every model's window. Colours match the compaction rule: green under 50%, amber 50-70%, red above 70%; a number older than 2 minutes shows its age. `scripts/dod-check.sh` has a `context` row: every live Claude Code agent reported in the last 10 minutes (WARN names the silent ones).

**Can a cloud chat app tell an MCP server how full its context is? No, not through anything documented.** What I checked (official pages only, no sign-ins, 2026-11-25):
- The MCP specification has no field that carries a client's context usage or token consumption to a server. The closest items are sampling's per-request `maxTokens` cap (a limit the server asks for, not a usage report) and a resource's `size`, which the spec says hosts can use to *estimate* context use on their own side. Sampling is itself deprecated in the 2026-07-28 draft. ([Sampling](https://modelcontextprotocol.io/specification/2025-11-25/client/sampling), [schema](https://modelcontextprotocol.io/specification/draft/schema))
- ChatGPT's documented client `_meta` on tool calls is `openai/userAgent`, `openai/userLocation`, `openai/subject`, `openai/session` (an anonymized conversation id), `openai/organization` and `openai/locale`: identifiers and hints, no usage figure. ([OpenAI plugins reference](https://developers.openai.com/plugins/reference), [developer mode](https://developers.openai.com/api/docs/guides/developer-mode))
- I found no documented equivalent for claude.ai custom connectors, Gemini or Perplexity connectors either; they speak the same MCP, so the protocol limit above applies. Not verifiable without signing in: whether any of them adds a vendor-specific header. If one ever does, it would arrive as one more source of `PUT /v1/agents/me/context`.
So the card for a cloud assistant reads "context not reported by this app" and has no bar. The only honest alternative would be an estimate from the messages that app sent to the hub, which would be a guess, so it is not done.

## Agent onboarding checklist (per new agent)

1. `hub agent create <id> --kind <kind> --tier <tier> --wake <type>:<target> --scopes ...` → token shown once.
2. Store the token in that agent's secret store (Keychain/1Password/connector settings).
3. Add the MCP endpoint(s) (private or public URL).
4. Paste the **agent preamble** (`templates/agent-preamble.md`) into the agent's instructions/custom instructions/system prompt.
5. Send it a test DM from the dashboard; confirm it reads it and replies; confirm the wake fires if it's offline.
6. Add its agent card (description, skills) so others can find it with `list_agents`.
