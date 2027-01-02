# 80 — Agent Teams, Directives and the Team Pipeline

Ayman, 2026-11-24 (unattended build). Inspiration: his MyHomeBase intern admin console (Members, Directives, team control panel,
New Directive drawer, Vision Board). We build the agent version inside the hub console, in the hub's own visual identity.

**Goal:** an operator (Ayman, or an admin agent) creates an agent team in a few clicks: name, type, host, directory and a
**hierarchy** of roles with models. The hub then **really creates it**: identities, folders, instructions that survive
compaction, tmux sessions, a team room, a supervisor that enforces the team's compaction and usage policies. Work flows in as
**directives** (objectives with a definition of done and a deadline) and is broken down by the team into a **pipeline**
(Backlog → In progress → Blocked → Review → Complete). Blocked items notify whoever they are blocked on.

Stack stays ADR 0007: FastAPI + Jinja + HTMX + SSE, SQLite migrations, no SPA build. Small vanilla JS where needed (hierarchy
map, drag in the pipeline).

---

## 1. Concepts

| concept | what it is | stored |
|---|---|---|
| **Team** | a named group of agents with a purpose, a color, a lead, a host, a home directory, policies | `teams` |
| **Member** | an agent in a team, with a role title, model, effort, and a parent (the hierarchy) | `team_members` |
| **Charter** | the standard instruction set every member gets (identical structure across teams) | files in the team home, generated |
| **Directive** | an objective: title, definition of done, deadline, details, files, assigned to a team or to agents | extends `goals` |
| **Pipeline task** | a unit of work inside a team, on the hub's existing task model, with stages and blockers | extends `tasks` |
| **Blocker** | "this task is blocked on X": X is an agent, a team, or Ayman; X is notified | `task_blockers` |

Directives are created by Ayman or by agents holding the `hub:directives` scope (admin agents, e.g. a chief of staff).
Pipeline tasks are created by any team member (scope `hub:tasks`) and by the operator.

## 2. Data model (migrations 017+, eng2)

```sql
teams(id TEXT PK /*slug*/, name, color /*one of 8 tokens*/, purpose TEXT, focus TEXT /*this week*/,
      kind TEXT /*claude_code (v1) | claude_cloud (later) | external*/, host TEXT /*node id: mini | macbook | cloud*/,
      home_dir TEXT, room_id TEXT REFERENCES rooms(id), lead_agent_id TEXT REFERENCES agents(id),
      policies TEXT /*JSON §5*/, status TEXT /*provisioning|running|paused|stopped|archived|failed*/,
      created_by TEXT REFERENCES agents(id), created_at, updated_at)
team_members(team_id, agent_id, role_title, role_key /*lead|manager|engineer|reviewer|researcher|custom*/,
      parent_agent_id NULL /*hierarchy*/, model /*opus|sonnet|haiku|explicit id*/, effort, position INT,
      tmux_target TEXT, session_id TEXT, added_at, removed_at NULL, PK(team_id, agent_id))
goals  + team_id, definition_of_done, details, rank INT, created_by, archived_at, due_at (rename of target_date kept as view)
goal_assignees(goal_id, agent_id NULL, team_id NULL)          -- People or Team directive
tasks  + team_id, stage /*backlog|in_progress|blocked|review|complete*/ (derived from state + review flag), priority,
         title cache, due_at
task_blockers(task_id, on_kind /*agent|team|owner*/, on_id, reason, created_at, resolved_at, notified_at,
              until_kind /*card|ask|date*/, until_id)   -- what ends the wait by itself; a parked card is a backlog card with such a row
team_files(id, team_id, name, size, sha256, path /*under the team's files dir*/, uploaded_by, created_at)
team_links(id, team_id, url, label, added_by, created_at)
provision_runs(id, team_id, step, state, detail, at)          -- live progress of create/start/stop
```
Task states gain **`review`** (`working → review → completed | working`) and **blocked** = `input_required` or `review` + an open
`task_blockers` row. **Parked** = `submitted` + an open row: not now, until a date (80-agent-teams-api.md §4). Existing hub tasks keep working (team_id NULL = Unfiled).

## 3. API and MCP (eng2)

**Exact shapes: `docs/80-agent-teams-api.md` (the contract; wins over the sketch below).**

REST (owner session or scoped token): `/v1/teams` CRUD, `/v1/teams/{id}/members` (add/remove/move in hierarchy),
`/v1/teams/{id}/start|stop|pause|resume`, `/v1/teams/{id}/provision-runs` (SSE progress), `/v1/directives` CRUD +
`/assign`, `/v1/tasks` gain team/stage/blocker fields, `/v1/tasks/{id}/block {on_kind,on_id,reason}` and `/unblock`,
`/v1/teams/{id}/files` (upload ≤10 MB each, 50 MB per team, typed allowlist), `/links`.

MCP tools (snake_case, typed, capped): `list_teams`, `team_info(team)` (members, hierarchy, my role, open directives),
`my_role()` (role, reports_to, direct reports, team, policies: what a freshly compacted agent calls first),
`list_directives(team?, status?)`, `create_directive` (scope hub:directives), `update_directive`,
`add_pipeline_task(team, title, details, assignee?)`, `move_task(stage)`, `block_task(on, reason)`, `unblock_task`,
`team_post(team, text)` (team room). Room notification policy (Ayman, 2026-11-24): every team member is in its team room with notify `all` (any message there reaches and wakes them); the shared channels (#general, #ops, #work-queue, #brain-updates, #announcements) are `mentions` only, so tag who you need; DMs always notify. Jarvis's orchestrator uses `list_teams` + `team_post` for "open the X team and pass on…".

**Blocked notifications:** `block_task` notifies the blocker: agent → DM + wake (existing doorbell); team → the team lead
(DM + wake) and the team room; owner (`ayman`) → the console "Needs you" list + an `#ops` line + (if Jarvis is up and not quiet
hours) one spoken line via `jarvis-mini`. Unblock notifies the blocked task's assignee. Each notification once, de-duplicated.

## 4. Provisioning: creating a team for real (eng3)

Create = a **provision run** with visible steps; each step idempotent and retryable, failure stops and says which step.

1. **Validate**: slug free, host online (hub-node presence), directory allowed (under `~/dev`, `~/Jarvis` or a configured
   root; create if new), models valid, hierarchy is a tree with exactly one root (the lead).
2. **Identities**: one hub agent per member (`<team>-<role>-<n>`, kind `claude_code`, tier local), scopes from role
   (lead/managers: `hub:directives`, `hub:tasks`, `hub:rooms`; engineers: `hub:tasks`), token into the host's Keychain
   (item `agent-hub-team`, account = agent id). Team room created, members joined, lead = room owner.
3. **Charter files** in `<home_dir>/.agent-team/` (generated from templates; same structure for every team):
   - `TEAM.md`: purpose, focus, hierarchy (tree with names, roles, models), who reports to whom, communication rules
     (up: report via hub DM to your parent; down: tasks in the pipeline; sideways: team room; blocked: `block_task`),
     review-by-risk, commit rules (author = Ayman's git identity, no AI trailers), the team's policies in plain words.
   - `ROLE-<agent>.md`: this member's role, responsibilities, reports_to, direct_reports, lane, model, what to do after a
     compaction (re-read TEAM.md, ROLE, RESUME_PLAN, call `my_role()` and `list_directives`).
   - `RESUME_PLAN-<agent>.md`, `LANE-<agent>.md` (kept current by the agent at every task boundary: overnight-session rule).
   - `<home_dir>/CLAUDE.md` gets (or creates) a short managed block: `@.agent-team/TEAM.md` and the role import line.
4. **Grounding that survives compaction** (deterministic, not "the model remembers"):
   - CLAUDE.md imports (reloaded by Claude Code after compaction);
   - a **SessionStart hook** (startup | clear | compact) that injects: who you are (agent id, role, reports_to, direct
     reports), TEAM.md summary, your RESUME_PLAN, open pipeline tasks assigned to you, active directives;
   - a **helper (subagent) of a member gets none of that**. Its compaction fires the same hooks, with the session's id, folder
     and environment; only `agent_id` in the hook's input tells them apart (recorded on Claude Code 2.1.358, in
     `tests/claude_code/recorded/`). There the hooks say one line, "You are a helper of <agent>; go on with the order your
     starter gave you.", and register nothing;
   - `my_role()` MCP tool as the live source of truth (hierarchy can change after creation).
5. **Launch** on the host: tmux session `team-<slug>`, one window per member (named by role), each
   `claude --model <m> --session-id <fixed uuid> --name <agent>` with the hub plugin (token env), permission mode per policy,
   forbidden-ops gate hook always on, desktop-control tools denied unless the policy allows them. Mac mini: local. MacBook:
   the hub asks that machine's **hub-node** to run the same launcher (new hub-node action `team_launch`, payload = run id; the
   node pulls the spec from the hub: wakes carry no content, ADR 0008). Cloud: shown, disabled ("coming later"), documented.
   First-run dialogs (trust, bypass, MCP, channels) answered by the launcher (same approach as Jarvis l6 supervisor).
6. **Kickoff**: the lead gets a first message: its charter, the team's directives, "build the pipeline". Members idle until
   tasked.
7. **Supervisor**: one `team-supervisor` per host (launchd), watching every running team on that host: restart crashed
   members (backoff), enforce the compaction policy, enforce the usage policy, report member state (idle/busy/compacting,
   ctx %) to the hub every 30 s (feeds the console). Stop/pause/resume go through it.

Edits after creation (add/remove member, change parent/model/policy) regenerate the charter files, notify affected members,
and (model change) restart that member at a task boundary.

## 5. Policies (per team, with per-role overrides) — from the overnight-session skill

| policy | options | default |
|---|---|---|
| Compaction: lead | off · at N% of context (40–80) · at task boundary only | 55% |
| Compaction: members | off · at N% · lead decides | 55% |
| Compaction mode | `/compact` with checkpoint (RESUME_PLAN first) · rotate (checkpoint → /clear → SessionStart reload) | checkpoint+compact |
| Usage monitor | off · on: at N% of the 5-hour window (90–99) save work, pause, resume after the reset | on at 95% |
| Weekly usage guard | off · stop new work at N% of the weekly limit | off |
| Permission mode | default (asks) · accept edits · bypass + forbidden-ops gate | bypass + gate |
| Desktop control (cua-driver) | denied · allowed for named roles | denied |
| Max concurrent busy members | 1–8 | all |
| Reports | lead reports to: Ayman (console + Jarvis) · a parent team · none | Ayman |
| Quiet hours for spoken notices | range | 23:00–07:00 |
| Hard stop | none · time | none |

**Compaction is enforced on adopted teams too** (2026-11-28). The hub's state-report answer carries each member's `compact_at_pct` (the rules resolver); the supervisor runs the managed team's compaction state machine at that percentage: idle only, one member at a time, 10-minute cooldown, checkpoint to `RESUME_PLAN-<agent>.md` then `/compact` (never `/clear`), then "Resume" (kept until the pane is free). A lead on the `task_boundary` policy compacts at 40%, as in managed teams. Hosted members under a usage pause are left alone. It types only into a pane that is waiting with nothing typed and no dialog (the lead's pane is Ayman's chat). Opt out: the team's compaction policy `off`. An unknown context is never compacted. Every adopted launch script also exports `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` = the rule + 5 (max 90) as the net under it, from the member's next start. The console labels every rule by how it is held: *Enforced by hub*, *Safety net*, *Reminder only*.

Usage monitor mechanics reuse `pause-gate.sh` + `capture-usage-statusline.sh`: the supervisor reads the account's figures, dated by
Claude's last answer and never by a status line's redraw (`policies.read_usage`);
at the threshold it sends each busy member "checkpoint: save work, update RESUME_PLAN, stop at the next boundary", writes
`PAUSE`, and at the reset time removes it and sends "resume from RESUME_PLAN". Visible on the team page.

## 6. Console UX (eng1)

Visual: the hub's own identity, inspired by MyHomeBase: light surface `#f5f8ff`-like background, white cards 12px radius,
1px border, 1px soft shadow; Inter; 24px bold page titles with a small uppercase eyebrow ("TEAM", "WORK"); primary buttons
8px radius; each team has a color (top accent bar on its card); dark mode kept. Motion tokens like theirs: 120/180/240 ms,
`cubic-bezier(.2,0,0,1)`; press feedback; drawers slide in from the right; **skeleton loaders** on every HTMX region;
optimistic updates with rollback; SSE live updates (no polling); no layout shift; phone width with 16px gutters.

### 6.1 Agents tab (≈ Members)
- Header: eyebrow TEAM, title **Agents**, subtitle; buttons **+ New team**, **Register agent**.
- **Teams grid**: cards (color bar, name, focus, status pill: Running / Paused / Provisioning / Failed, avatar stack of members
  with live status dots, busy count, ctx warning) + dashed **+ New team** card.
- Click a team → **team overview** (`/dashboard/agents/teams/<id>`): the **hierarchy map** (org chart: nodes = role title,
  agent id, model chip, live status dot, ctx %, "working on"; click a node → the existing agent drawer), team controls
  (Start/Pause/Stop, Edit team, Open pipeline), policies summary.
- Below the teams: **Everyone** — every agent (today's Agents page content) with search, filters (team, kind, host, status),
  Cards / Table toggle.
- **New team** = right drawer wizard, 5 steps with a progress rail, everything selectable (typing only for names/purpose):
  1. Basics: name, purpose (required, at least three words), an optional first job with "done when". This page alone is enough:
     it says in one line what the other pages hold, and **Create team** is on it. The first job is written together with the team
     as its first directive, so it is in the lead's kickoff.
  2. Type & place: color, focus, type (Claude Code in terminal; Cloud disabled), host (Mac mini / MacBook with online state), directory
     (picker of existing folders + "new folder").
  3. **Hierarchy builder**: start from a template (Lead + 2 engineers · Chief of staff → 2 managers → 2 engineers each ·
     Solo agent · Custom) then edit: add child, rename role, pick model (Opus/Sonnet/Haiku chips) and effort, drag to
     re-parent, remove. Live mini org chart preview.
  4. Policies (§5) with sensible defaults and one-line explanations.
  5. Review: exactly what will be created (agents, folders, sessions, room) → **Create team** → live provisioning progress
     (step list with spinners/checks, failure shows the step and a Retry).

### 6.2 Work tab (≈ Directives)
- Header: eyebrow WORK, title **Directives**, **+ New Directive**.
- Team cards with health: "On track" / "N late", on-time ratio, finished in 4 weeks, capacity; "Open team →".
- Filters: Active / Completed / Archived / All segmented control, agent, team, status; count on the right.
- Directive rows: title, team/workstream, assignee chips, rank badge, due pill (red when overdue: "7 days overdue"),
  "0 of 1 done". Click → directive drawer (details, definition of done, files, linked pipeline tasks, history).
- **New Directive** drawer: People | Team toggle, title, definition of done, deadline, details, files (drop zone), assign to
  (agents with "N in queue" or teams), footer shows what is still needed before Create is enabled.
- **Team page** (`/dashboard/work/teams/<id>`), the control panel:
  header (name, status pill, focus, lead, avatars, Edit team, + New team Directive); 4 stat cards (On time N of M ·
  Finished 4 weeks with an 8-week sparkline · Avg time to finish · Capacity); Directives list; **Team pipeline**: columns
  Backlog · In progress · **Blocked** · Review · Complete (Complete collapsed to "N finished · Show"), filters Everyone /
  per agent / Open, + Add task, Expand (full-width board); cards show title, assignee, age, blocker chip ("blocked on
  eng2" / "on Ayman"); drag between columns (keyboard too) = the same transitions as the API. Right column:
  **Discussion** (the team room, live) and **Files** (upload, quota) and **Links**. Bottom: **Agents** grid (status, role,
  model, working on, ctx %, last active).
- "Needs you" (overview) lists blockers on Ayman with one-click jump.

## 7. Jarvis
The orchestrator gets `list_teams`, `team_info`, `team_post`, `create_directive` (owner-delegated): "open the Knowledge Graph
2.0 team and pass on …" → `team_post` to that team's room addressed to the lead (verbatim), spoken confirmation. Directive
creation by voice: "give the KG team a directive: …, done when …, by Friday".

## 8. Build split and order
| task | owner | depends |
|---|---|---|
| TASK-150 data model, migrations 017+, REST, MCP tools, permissions/scopes, review state, blockers + notifications, provision-run model, stats queries; API contract doc first (§3 shapes) | eng2 | — |
| TASK-151 provisioning engine: charter templates, SessionStart hook, CLAUDE.md block, identities + Keychain, tmux launcher with dialog handling, hub-node `team_launch`, team-supervisor (restart, compaction policy, usage gate, state reports), start/stop/pause, edits regenerate charter | eng3 | 150 contract |
| TASK-152 console: design refresh (tokens, motion, skeletons, drawers), Agents tab (teams grid, hierarchy map, Everyone), New team wizard + provisioning progress, Work tab (directives list, New Directive drawer, team page with stats, pipeline incl. Blocked + drag, discussion/files/links) | eng1 | 150 contract (fixtures first) |
| integration: end-to-end create a real 3-agent team on the mini from the console, give it a directive, watch it flow through the pipeline, block on Ayman, unblock; Jarvis team_post | lead | all |

Review: 150 and 151 are high risk (migrations, permissions, process launching) → code review + verification by another
engineer + the lead reads the diff. 152 is a combined review/verify by another engineer + lead visual check (screenshots at
desktop and 390 px, light and dark).

## The wake contract of a provisioned member (TEAM-WAKE-FROM-START)

A member loads no user settings, so no user plugin: everything that wakes it comes from the team's own files.

1. **At every SessionStart** (startup, resume, clear, compact) its settings run `hub_hook.py member-wake`: it writes the node's
   session record (session id, pane) and registers a `tmux` wake for its own pane. `HUB_OWN_WAKE=0` opts out.
2. **Healing:** the state report answers `no_wake` for members without one; the supervisor runs the same command for each running
   member (nothing typed, nothing restarted). The System panel's "Agents that can be woken" names who is still missing.
3. **What already waited** rings when the wake registers (the host's doorbell plus the agent's own wake).
4. **Kickoff:** the provision run types the doorbell line into the new lead's empty input box.
5. **One guard for every typed line** (`hub_teams/screen.py`), used by the supervisor, the kickoff and hub-node: no typing while
   compacting, busy, at a dialog, at a login or other-account screen, or over typed text. Only the input box is compared.
6. **A ring is proven by a read.** Unread after a typed ring: rung again after 5 minutes, at most 3 times, then `undeliverable
   (no_read)` on Home and System. A member at a login-expired screen is relaunched with the same session; any blocking screen
   left for 2 minutes is sent to its lead (Ayman for the lead) as "Needs you" with the line on screen.

Live proof: `uv run python scripts/team_wake_e2e.py` (also weekly, in `weekly-drills.sh`); two real sessions, about two minutes.
