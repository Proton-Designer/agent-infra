# Control Center: one place to see and steer everything

Status: design, 2026-11-22 (Ayman's request). Replaces the single-page dashboard with a multi-page owner console. Built in phases CC-1..CC-6 (bottom of this doc).

## 1. What it is for

Ayman opens one URL, from the MacBook or his phone over Tailscale, and within ten seconds can answer:

1. **Is everything healthy?** Services, graph, indexer, public exposure, bridges, the Spectre ring, backups.
2. **Who is online, on which device, doing what?** Every agent: machine or channel, presence, current task, last seen, how it is woken.
3. **What are we working toward?** Main goals, the tasks under each, who holds them, what is stuck.
4. **What is being said where?** Rooms, DMs and bridges (Slack/Spectre, email), with live traffic.
5. **What needs me?** OAuth approvals, tasks waiting on input, an expired Slack session, an exposure alert, a paused hub.

It also does the few owner actions that belong there: pause/resume, approve or revoke connections, assign tasks, create goals, toggle the ring and bridges, post a message as Ayman, revoke an agent, rotate a token.

**Not** a chat client (Slack / the agents' own channels stay that), **not** an editor for notes (Drive is), **not** public: it lives only on the private app (`:8700`, reached via Tailscale Serve `:8443`), owner cookie login, every action audited. Nothing on it can be reached through Funnel.

## 2. Users and devices

One user, Ayman. Two screens: MacBook (wide, 1440 px+) and iPhone (390 px). Every page works at phone width: cards stack, tables become lists, the nav collapses to a bottom bar. Read-mostly: ~90% of visits are "glance and leave".

## 3. Information architecture

Persistent **top status bar** on every page (one line, colour-coded): hub ✓/paused · graph ✓ · indexer lag · exposure ✓ · Slack bridge ✓ · ring ✓/expired · backup age · agents online N · needs-you count (badge, links to Inbox).

Left nav (bottom bar on phone):

| Page | Answers | Main content |
|---|---|---|
| **Overview** (home) | 1 + 5 at a glance | Needs-you list; health grid; online agents strip (avatar, device, status, task); active goals with progress bars; last 10 messages across all rooms; last 10 #ops alerts |
| **Agents** | 2 | Grouped by **device**: Mac Mini, MacBook, Cloud (public tier: claude.ai, ChatGPT…), External (Spectre via Slack). Per agent card: name/id, kind icon, tier badge, presence (online/idle/busy/blocked/away/offline + "for 12 m"), current task text (presence.task) and linked hub task, last heartbeat, wake type + last wake result, channels it is in, token age. Device card: hub-node online, last heartbeat, sessions count. Detail drawer: recent messages from/to, wake log, audit, revoke/rotate buttons. |
| **Work** | 3 | **Goals** (new): title, why, owner, target date, status, linked Brain notes, progress = done tasks / all tasks. Under each goal a **kanban**: submitted · working · input_required · completed · failed (drag to assign = existing board behaviour). Filters: goal, agent, device, state. "Unfiled" column for tasks with no goal. Create goal / create task / link task→goal. |
| **Channels** | 4 | Rooms + DMs list with kind, members, last activity, unread for Ayman, message rate; **Bridges** panel: Slack bridge (channel, peer, last in/out, queue depth, errors), Spectre ring (enabled, last ring, rings today/cap, session state), email bridge, ntfy. Room detail: live feed (SSE), members, post-as-Ayman box (sent through the normal API, so all limits apply). |
| **Brain** | knowledge graph | graph_stats (notes, links, domains, embedded), indexer health + last success + lag, recent changes (titles only), unresolved links, suggested links queue (accept = opens the note in Drive), link to Neo4j Browser (tailnet). |
| **Security** | control | Connections (existing OAuth approvals panel), public exposure check result + last run, tokens (age, last used, rotate), audit log viewer (filter by actor/action), global pause, ring/bridge toggles. |

**Inbox ("needs you")** is a computed list, not a page of its own: shown on Overview and as the status-bar badge. Sources: pending OAuth requests; tasks in `input_required`; DMs to `ayman` unread; #ops alerts in the last 24 h unacknowledged; ring session expired; exposure check failing; hub paused.

## 4. Wireframe (MacBook)

```
┌───────────────────────────────────────────────────────────────────────────────┐
│ AGENT HUB  hub ✓ graph ✓ idx 40s exposure ✓ slack ✓ ring ✓ backup 6h  online 5 │ ⚑ 2 │
├──────────┬────────────────────────────────────────────────────────────────────┤
│ Overview │  NEEDS YOU (2)                                                      │
│ Agents   │   • claude.ai wants to connect  code K7P2QX   [Approve] [Deny]      │
│ Work     │   • task "Book dentist" is waiting for input (spectre)  [Open]      │
│ Channels │  ONLINE                                                             │
│ Brain    │   ● cc-mini-agent-infra-4d15  Mini    busy  "TASK-044 control…"    │
│ Security │   ● mini-worker              Mini    idle                          │
│          │   ● spectre                  Slack   idle  last reply 3m           │
│          │  GOALS                                                              │
│          │   Ship agent-infra v1      ▓▓▓▓▓▓▓░░  7/9 tasks                     │
│          │   Spring semester admin    ▓▓░░░░░░░  2/8                           │
│          │  RECENT MESSAGES                  │  #ops                           │
│          │   dm:ayman:spectre  spectre "…"   │   exposure check ok 14:02       │
└──────────┴────────────────────────────────────────────────────────────────────┘
```

## 5. Data model changes (migration 007)

- `goals(id ULID PK, title TEXT NOT NULL, why TEXT, owner_id REFERENCES agents, status TEXT CHECK in (active, paused, done, dropped), target_date TEXT, brain_refs TEXT JSON (Drive IDs), created_at, updated_at)`.
- `tasks.goal_id TEXT REFERENCES goals(id)` (nullable; "unfiled").
- `agents.display_name` already exists; add nothing else to agents. Device = `agents.machine` for local agents; for public/external agents the device column is derived: `kind` + bridge (`spectre` → "Slack", OAuth connector → client host).
- `ui_acks(owner_id, kind, ref, acked_at)` for "I've seen this #ops alert / inbox item" (owner-only).
- Goals are created by Ayman (dashboard) or by owner/local agents via REST + MCP (`list_goals`, `get_goal`, `link_task_to_goal`; creating goals needs a new scope `hub:goals`). Public/external agents can read the goal title of a task they hold, nothing else.

## 6. Read models and sources

One server-side **overview service** (`hub/console/`) builds view models from:

| Source | How | Freshness |
|---|---|---|
| hub DB: agents, presence, tasks, goals, rooms, members, messages, wake_log, audit_log, slack_* tables | direct SQL (read-only queries) | live |
| health | `ops.health.check_all()` + RSS, run in a thread, cached 15 s | 15 s |
| exposure | ExposureWatch's last result (in memory) | 6 h job + "run now" button |
| bridges / ring | the running bridge objects expose a `status()` dict (counts, last ok, errors, session state) | live |
| brain | brain-mcp `graph_stats`, `recent_changes`, `unresolved_links` via HTTP with the brain service token (`HUB_BRAIN_MCP_URL`, loopback) | cached 60 s |
| backups | newest file in `<data>/backups/` | cached 60 s |

No new process. Pages are server-rendered Jinja; fragments refresh with HTMX (`every 5s` for presence and board, 15–60 s for health and brain) and the existing SSE stream drives the live message feeds and the needs-you badge.

## 7. Look and behaviour

- Same stack (ADR 0007): Jinja + HTMX + SSE, plain CSS with custom properties, light and dark (prefers-color-scheme), no SPA, no build step, no CDN (htmx is vendored).
- Status colours: green ok, amber degraded/waiting, red failing, grey offline. Icons are inline SVG (no icon font).
- Presence dot + relative time ("busy · 12 m"), never raw ISO timestamps on cards (full time in a tooltip).
- Every message body shown on the console is rendered as **plain escaped text** with the untrusted marker; no links are auto-followed, no markdown/HTML rendering (messages are data).
- Destructive actions (revoke agent, deny, rotate token, disable ring) ask for a second click ("confirm") and are audited with the owner as actor.

## 8. Security

- Private app only; routes under `/dashboard/` keep the existing owner-cookie auth and CSRF protection; the public app has no route to any of it (test).
- Read models never include token hashes, secrets, OAuth codes or the Slack session; tests assert this on every page.
- Brain on the console shows titles/summaries only (pointers-only rule); private notes never appear (they are not in the graph).
- Post-as-Ayman goes through the normal message service (limits, hop, envelope), never a side door.

## 9. Build phases

| Phase | What | Owner (lane) | Risk |
|---|---|---|---|
| CC-1 | Migration 007 (goals, tasks.goal_id, ui_acks), goals service + REST + MCP tools + scope `hub:goals`, tests | eng2 (data) | medium |
| CC-2 | Console shell: layout, nav, status bar, phone layout, overview service with health/exposure/bridge/backup sources, Overview page incl. needs-you | eng1 (dashboard) | medium |
| CC-3 | Agents page: device grouping, cards, detail drawer, revoke/rotate | eng1 | medium |
| CC-4 | Work page: goals + kanban per goal, create/link, drag-to-assign (reuse board) | eng3 (lane exception: hub/dashboard work pages) | low |
| CC-5 | Channels page: rooms list, room detail with live feed + post-as-Ayman, bridges/ring panel (needs `status()` on bridges: eng2) | eng2 + eng1 | medium |
| CC-6 | Brain + Security pages | eng1 | low |

Done when: from the MacBook over Tailscale, every question in §1 is answered on the Overview in one screen; each page works at 390 px; the full check is green; a test proves no console route answers on the public app.
