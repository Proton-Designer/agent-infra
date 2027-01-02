# 80 — Agent Teams: API contract (TASK-150)

Companion to `docs/80-agent-teams.md` §2–§3. **This file is the contract eng1 (console, TASK-152) and eng3 (provisioning,
TASK-151) build against.** If the code and this file differ, fix whichever is wrong in the same commit and tell the others.
Names in docs/80 are used as-is; deviations are listed in §11.

Conventions: JSON, UTC ISO-8601 timestamps (`2026-11-24T05:00:00.000Z`), ULID ids, errors
`{"detail": {"code": "...", "message": "..."}}` (HTTPException) with 401/403/404/409/413/422/429. Everything here is on the
**private app only** (127.0.0.1:8700 and Tailscale Serve); nothing is on the public endpoint, no MCP tool here is `public`.

## 0. Python service modules (for the console, in-process)

The console never talks REST to itself; it calls these. Every function takes `(db, ctx, ...)` where `ctx` is the
`AuthContext` of the signed-in owner session, and enforces the permission matrix itself (same code as REST/MCP).

| module | functions (all `async`) |
|---|---|
| `hub/teams/service.py` | `list_teams(db, ctx, *, host=None, status=None) -> list[Team]` · `get_team(db, ctx, team_id) -> Team` (with `members`, `hierarchy`) · `create_team(db, ctx, spec, *, dry_run=False) -> {team, run}` · `update_team(db, ctx, team_id, **fields)` · `delete_team(db, ctx, team_id)` (= archive) · `add_member / update_member / remove_member(db, ctx, team_id, agent_id, ...)` · `set_status(db, ctx, team_id, action)` (start/stop/pause/resume → run) · `team_spec(db, ctx, run_id)` · `report_member_state(db, ctx, team_id, members, host)` · `list_links / add_link / delete_link` · `list_files / save_file / open_file / delete_file` · `team_post(db, state, ctx, team_id, text, mention=None)` |
| `hub/teams/directives.py` | `list_directives(db, ctx, *, team=None, status=None, assignee=None, limit=100) -> list[Directive]` · `get_directive(db, ctx, id)` · `create_directive(db, ctx, **f)` · `update_directive(db, ctx, id, **f)` · `assign_directive(db, ctx, id, assignees)` · `archive_directive(db, ctx, id)` |
| `hub/teams/pipeline.py` | `list_pipeline(db, ctx, team_id, *, assignee=None, stages=None) -> {stage: [PipelineTask]}` · `add_task(db, state, ctx, team_id, title, details, assignee=None, directive_id=None, priority=None, due_at=None) -> PipelineTask` · `move_task(db, state, ctx, task_id, stage, note=None)` · `block_task(db, state, ctx, task_id, on_kind, on_id, reason)` · `unblock_task(db, state, ctx, task_id, note=None)` · `needs_you(db, ctx) -> list[Blocker]` (open blockers on `ayman`) · `stage_of(task_state, has_open_blocker)` |
| `hub/teams/stats.py` | `team_stats(db, ctx, team_id, *, now=None) -> TeamStats` · `all_team_cards(db, ctx) -> list[{team, stats}]` |
| `hub/teams/provision.py` | `list_runs(db, ctx, team_id)` · `get_run(db, ctx, run_id)` · `claim_run(db, ctx, run_id)` · `step(db, ctx, run_id, step, state, detail=None)` · `finish_run(db, ctx, run_id, state, team_status=None, detail=None)` · `subscribe(team_id=None) -> async iterator of events` |

`state` is the FastAPI `app.state` (needed so notifications can reach the notifier / wake dispatcher).

## 1. Scopes and permissions

Two new scopes, both tier-max `owner` and `local` only (never public/external, never in `SESSION_DEFAULT_SCOPES`, never delegated
to spawned sessions):

- **`hub:teams`** = cross-team powers: see, edit, start/stop/pause/resume ANY team, create teams, create/edit directives for any
  team, post to any team room, host/engine calls. Held only by the owner, admins, the Jarvis orchestrator, the
  `team-provisioner` identity and an explicitly created chief-of-staff agent. **Leads never get it.**
- **`hub:directives`** WITHOUT `hub:teams` = create/update/assign/archive directives for the holder's OWN team(s) only (a team it
  leads). Leads and managers get this.

- **`hub:provision`** = the team provisioner's identity power (tier local, **no `admin`**): `POST /v1/agents` ONLY for `kind
  claude_code`, `tier local`, `scopes` a subset of `{hub:read, hub:send, hub:rooms, hub:tasks, hub:directives}` (never
  admin / hub:teams / hub:provision / anything else), no `wake`/`agent_card`/`contact_policy`, and an `id` that is a **reserved active member** of an existing, unarchived team (a `team_members` row, hence also starts with `<slug>-`); `POST /v1/agents/{id}/token/rotate` and `DELETE /v1/agents/{id}` only for agents it
  created (`agents.created_by`); an agent that does not exist is **404** (teardown treats it as already gone), one it did not create is 403. Every refusal is a 403 and is audited (`auth.deny`, reason `provision:…`). Never delegated to
  spawned sessions (`NEVER_DELEGATED`, like `hub:teams`). The provisioner identity holds `hub:read, hub:send, hub:teams,
  hub:directives, hub:provision`. An identity that also holds `admin` is simply an admin.

**sees_all = owner | admin | `hub:teams`.** (`admin` can only be held by the owner tier, so an admin identity is also an
owner-tier identity.)

Roles: **owner** = `ctx.tier == "owner"` (console session / Ayman's token). **member** = active (`removed_at IS NULL`) row in
`team_members`. **lead** = member whose agent is `teams.lead_agent_id`. **teams-holder** = owner, admin or `hub:teams`.

| action | teams-holder | lead of the team (hub:directives) | member | non-member / no scope |
|---|---|---|---|---|
| list/get teams | all | own team | own team | `list` returns only own teams (empty), `get` 404 |
| create team | yes | no (403) | no (403) | 403 |
| edit team, members, files-delete, links-delete | yes | own team | no (files/links: add allowed) | 404 (unseen) / 403 (seen) |
| start/stop/pause/resume | yes | own team | no (403) | 404 / 403 |
| list/get directives | all | own team's, ones it created, ones assigned to it | assigned to me or my team | 404 |
| create/update/assign/archive directive | any team (owner/admin/`hub:teams`) | only for a team it leads, and agents on such teams (else 404) | no (403) | 403 |
| add pipeline task | yes (auto-joined to the room) | own team | yes (needs `hub:tasks`) | 404 |
| move task | any | any task of own team | the assignee, or any unassigned task | 404 / 403 |
| block / unblock | any | own team | assignee (or whoever it is blocked on, to unblock) | 404 / 403 |
| team_post | yes (auto-joined to the room) | own team | own team | **404** (an unseen team is indistinguishable from a missing one) |
| provision runs: list, claim, step, finish, spec, member-state, room sync | yes (host/supervisor/provisioner identities) | no (403) | no (403) | 403 |
| agent create / token rotate / revoke | `admin`: any; `hub:provision`: only as described above | no | no | 403 |

"Needs `hub:tasks`" means the token must carry that scope as everywhere else. **Probing rule:** a team (or directive) the caller
may not see answers 404, exactly as a missing one does; a visible-but-forbidden action answers 403. Every mutation is audited
(`team.*`, `directive.*`, `task.stage`, `task.block`, `task.unblock`, `provision.*`).

## 2. Team

`color` is one of `blue green amber red violet teal pink slate`. `kind`: `claude_code` (v1) · `claude_cloud` · `external`.
`status`: `provisioning running paused stopped archived failed`. `id` is a slug `^[a-z][a-z0-9-]{1,39}$`. `host` is a node id
`^[a-z][a-z0-9-]{0,39}$` (`mini`, `macbook`, `cloud`).

```jsonc
Team = {
  "id": "kg2", "name": "Knowledge Graph 2.0", "color": "violet", "purpose": "…", "focus": "this week …",
  "kind": "claude_code", "host": "mini", "home_dir": "/Users/aymanmohammed/dev/kg2",
  "room_id": "01J…",                       // the team room (null until provisioned)
  "lead_agent_id": "kg2-lead-1",
  "policies": { … §2.1 },
  "status": "running",
  "created_by": "ayman", "created_at": "…", "updated_at": "…",
  "member_count": 3,
  // get_team only:
  "members": [Member],
  "hierarchy": { "agent_id": "kg2-lead-1", "children": [ { "agent_id": "kg2-eng-1", "children": [] } ] }
}
Member = {
  "team_id": "kg2", "agent_id": "kg2-eng-1", "role_title": "Backend engineer",
  "role_key": "lead|manager|engineer|reviewer|researcher|custom",
  "parent_agent_id": "kg2-lead-1",         // null only for the lead (exactly one root)
  "model": "opus|sonnet|haiku|<explicit id>", "effort": "low|medium|high|xhigh|max|null",
  "position": 0, "tmux_target": "team-kg2:eng-1", "session_id": "<uuid>|null",
  "added_at": "…", "removed_at": null,
  "agent_ready": true,                      // an agents row exists (false while provisioning)
  // live state, from the last member-state report (null before the first one):
  "status": "idle|busy|compacting|paused|down|null", "ctx_pct": 41, "working_on": "task title|null",
  "last_active": "…|null", "reported_at": "…|null"
}
```
`team_members.agent_id` has **no FK** to `agents`: the hub reserves the id at create time, the provisioning run creates the
identity (step 2). `agent_ready` tells the console which are real yet.

### 2.1 Policies (JSON, §5 of docs/80). Unknown keys → 422; every key optional (defaults applied on write and returned in full)
```jsonc
{ "compaction_lead":   {"mode":"percent|task_boundary|off", "percent":55},          // percent 40–80
  "compaction_members":{"mode":"percent|lead|off", "percent":55},
  "compaction_mode":   "checkpoint_compact|rotate",
  "usage_monitor":     {"enabled":true, "percent":95},                              // 90–99
  "weekly_guard":      {"enabled":false, "percent":90},
  "permission_mode":   "auto|default|accept_edits|bypass_gate",   // auto = claude --permission-mode auto; the forbidden-ops gate is on in every mode
  "desktop_control":   {"allowed_roles":[]},                                         // role_keys; [] = denied
  "max_busy":          null,                                                        // 1–8 or null = all
  "reports_to":        {"kind":"owner|team|none", "team_id":null},
  "quiet_hours":       {"start":"23:00","end":"07:00"},
  "hard_stop":         null }                                                        // ISO time or null
```

### 2.1b Adopted teams (TASK-173, migration 020)
A team that ALREADY runs (its tmux windows exist, some members already have hub identities) is registered with `mode: "adopted"`: `POST /v1/teams`
takes the extra fields `mode: "managed"|"adopted"` (default managed), `tmux_session` (required when adopted: the existing session) and, per member,
`agent_id` (an existing hub agent, or an id to create: it must start with the team slug + `-` to be created by the provisioner) and `window` (the existing
tmux window). Team JSON gains `mode` and `tmux_session`; members' `tmux_target` = `<session>:<window>`. A member id may not belong to another live team.
Guards: `start|stop` answer **409** (the hub does not drive an adopted team's lifecycle; `pause|resume` set its status + note, TASK-196); `DELETE` archives at once (204, no host run: nothing is stopped,
revoked or wiped). Provisioning on the host (`create` run): identities only for members without one (the existing lead keeps its token and scopes, never
rotated), charter files in `<home>/.agent-team/` (no managed block in the repo's CLAUDE.md, plus `ADOPTED.md` with the restart how-to), per-member
`launch.sh` + `mcp.json` prepared for a later hub_channel restart (resumes the same session with `TEAM_SESSION_ID`), the `launch` step only verifies the windows
exist, `kickoff` is skipped. The supervisor reports member state and ctx % every 30 s and, since TASK-204, RESTORES: a member whose window or process
is gone, or that runs without its hub identity, is relaunched as the SAME session (`--resume <recorded id>`) with its own launch profile (its user-level
settings, skills, hooks and MCP servers kept) plus its member `mcp.json` and the hub dev channel, the lead included. It never touches a busy member or a
window with typed text, never resumes a session live elsewhere, waits 60 s idle (5 min for a bare shell), relaunches at most twice an hour, and alerts the
lead (Ayman for the lead) when a member is lost > 15 min or sits at an unknown prompt > 2 min. No permission, trust or MCP prompt is ever answered from
screen text: folder trust and bypass acceptance are pre-set in config (safe `~/.claude.json` write: Claude Code's own lock + a shared lock, temp + recheck +
atomic rename, 5 backups); only the resume dialogs and the team's own hub dev-channel warning are answered, matched on the dialog itself.
`touch <home>/.agent-team/NO_RESTORE` holds all of it (take a team down on purpose, or move it to another account). The supervisor does no compaction, usage pause or typing for the team's own (adopted) members. Members the host added from the console are the
exception for the usage pause: the same threshold, `PAUSE` file, pause gate and resume as a managed team, and only their windows are told.

### 2.2 REST
| method path | body → result |
|---|---|
| `GET /v1/teams?host=&status=a,b&mine=1` | `{teams:[Team]}` (no members) |
| `POST /v1/teams` | `{id?, name, color?, purpose?, focus?, kind?, host, home_dir, policies?, members:[{key, role_title, role_key, parent_key, model, effort?}]}` → **201** `{team: Team, run: Run}`. `id` defaults to a slug of `name`. A taken id or an existing team name is **409** `conflict` (also for `?dry_run=true`); every other validation problem is 422 with `errors[]`. `members[].key` is a local handle; `parent_key` references another `key` (null for the single lead). The hub validates: exactly one root (→ `lead_agent_id`), no cycles, ≥1 member ≤ 40, role_key valid, model non-empty. It assigns `agent_id = <team>-<role_key>-<n>` (n counts per role from 1) and returns them in `team.members`. Status `provisioning`; a `Run` with `action:"create"`, `state:"requested"` is created. `?dry_run=true` validates only and returns `{ok:true, planned:{id, members:[{key,agent_id,…}]}}` (422 lists every problem as `errors:[{field,message}]`). |
| `GET /v1/teams/{id}` | `Team` with members + hierarchy |
| `PATCH /v1/teams/{id}` | any of `name color purpose focus policies home_dir host lead_agent_id status` (`home_dir`: absolute, no `..`, no NUL, ≤ 400 chars, on create and on edit; the host re-validates against its allowed roots); `kind`/`id` immutable. Changing `policies/home_dir/host` creates a Run `action:"edit"`. |
| `DELETE /v1/teams/{id}[?delete_files=1&confirm=1]` | archives. A team the host never provisioned is archived at once (**204**). A provisioned team answers **202** `{team, run}`: run `action:"archive"` (or `"delete"` with `options.confirm_delete:true`, which also removes the home directory the host created; `delete_files` without `confirm` is 422). The team and its members stay as they are until the host calls `finish(succeeded)`, which sets `archived`, soft-removes the members and archives the room; a failed run leaves the team `failed` and retryable. 409 if already archived or a run is already waiting. |
| `POST /v1/teams/{id}/members` | `{agent_id?, role_title, role_key, parent_agent_id, model, effort?, position?}` → Member. `agent_id` omitted = reserved like at create; if given it must start with `<team>-` (the provisioner can only create such ids). Parent must be an active member. Creates Run `action:"edit"` |
| `PATCH /v1/teams/{id}/members/{agent_id}` | any of `role_title role_key parent_agent_id model effort position tmux_target session_id`. Re-parenting is cycle-checked; the lead cannot be re-parented or removed (409; change `lead_agent_id` first). `tmux_target`/`session_id` may be written by a director/host identity. |
| `DELETE /v1/teams/{id}/members/{agent_id}` | soft remove (`removed_at`); direct reports are re-parented to the removed member's parent. 204 |
| `POST /v1/teams/{id}/start` `/stop` `/pause` `/resume` | 202 `{team, run}`. Legal: start from `stopped|failed|provisioning`, stop from `running|paused|failed`, pause from `running`, resume from `paused`; otherwise 409. Creates Run `action:<verb>`, `state:"requested"`. **The hub does not flip `status` itself**: the engine calls `finish_run(... team_status=…)` (§7). Exception: `stop` of a team that never provisioned → `stopped` immediately. |
| `PUT /v1/teams/{id}/member-state` | host/supervisor reports every 30 s: `{host, members:[{agent_id, state:"idle|busy|compacting|paused|down", ctx_pct?:0-100, working_on?:str≤200, at}]}` → `{ok:true, accepted:n}`. Unknown agent ids are ignored (counted in `ignored`). Stored in `team_member_state`; a report older than 90 s shows as `status:"down"` in reads. |
| `GET/POST /v1/teams/{id}/links`, `DELETE …/links/{link_id}` | `{url (http/https only), label≤80}` → Link `{id,team_id,url,label,added_by,created_at}`; ≤ 50 links |
| `POST /v1/teams/{id}/post` | `{text≤4000, mention?:agent_id}` → `{id, seq}` (the MCP `team_post`) |

## 3. Directive (rows of `goals`)
```jsonc
Directive = {
  "id": "01J…", "title": "…", "definition_of_done": "…", "details": "…", "due_at": "2026-11-28T17:00:00.000Z|null",
  "status": "active|paused|done|dropped", "archived": false, "archived_at": null, "rank": 1,
  "team_id": "kg2|null",                         // set for a Team directive
  "assignees": [ {"kind":"agent","agent_id":"kg2-lead-1"} | {"kind":"team","team_id":"kg2"} ],
  "created_by": "ayman", "created_at": "…", "updated_at": "…",
  "overdue_days": 0,                             // >0 when due_at passed and status not done/dropped
  "progress": {"done":0,"total":1},              // tasks linked via goal_id, canceled excluded
  // get only:
  "tasks": [PipelineTask-lite {id,title,stage,assignee_id}], "history": [{at, actor, action, detail}]
}
```
Existing `/v1/goals` (hub:goals) keeps working unchanged on the same rows; `due_at` and `target_date` stay in sync (target_date =
the day of due_at where Ayman is). A `due_at` that is only a date (`2027-01-15`) means the end of that day where Ayman is, on a
directive and on a task alike; a time keeps its zone (one without a zone is UTC). It is stored and given back in UTC. `status` filter for lists: `active` (active+paused, not archived) · `completed` (done) · `archived`
(archived_at set or dropped) · `all`.

| method path | body → result |
|---|---|
| `GET /v1/directives?team=&status=active|completed|archived|all&assignee=&limit=` | `{directives:[Directive], counts:{active,completed,archived,all}}` |
| `POST /v1/directives` | `{title(1–200), definition_of_done(≤2000), due_at?, details?(≤8000), rank?, assign:{team_id}|{agent_ids:[…]}}` → **201** Directive. `assign` must name an existing team / existing agents (404). Scope `hub:teams` (any team) or `hub:directives` (a team the caller leads); owner/admin any. Rank defaults to max+1 within the team. |
| `GET /v1/directives/{id}` | Directive (full) |
| `PATCH /v1/directives/{id}` | `title definition_of_done details due_at status rank` → Directive |
| `PUT /v1/directives/{id}/assign` | `{team_id}` or `{agent_ids:[…]}` (replaces) → Directive |
| `DELETE /v1/directives/{id}` | archives (`archived_at`), 204 |

## 4. Pipeline task
Tasks stay **messages of kind `task`** in the team room plus a `tasks` row; the task id is the message id (ULID), as today.

```jsonc
PipelineTask = {
  "id": "01J…", "team_id": "kg2", "title": "…", "details": "…", "stage": "backlog|in_progress|blocked|review|complete",
  "state": "submitted|working|input_required|review|completed|failed|canceled",   // the underlying hub state
  "outcome": "completed|failed|canceled|null",    // set when stage = complete
  "assignee_id": "kg2-eng-1|null", "priority": "low|normal|high|urgent", "due_at": null,
  "directive_id": "01J…|null", "created_by": "…", "created_at": "…", "updated_at": "…", "age_s": 5400,
  "blocker": {"on_kind":"agent|team|owner","on_id":"eng2","reason":"…","since":"…","until":"card:<id>|ask:<id>|date:<iso>|null"} | null,
  "parked": {"until":"<iso>","reason":"…","since":"…"}      // only on a parked card (stage backlog)
}
```
**State → stage:** `submitted`→`backlog` · `working`→`in_progress` · `input_required` + open blocker→`blocked` ·
`input_required` without a blocker→`in_progress` · `review`→`review`, with an open blocker→`blocked` · `completed|failed|canceled`→`complete` (with `outcome`).

**New task state `review`.** `TRANSITIONS` in `hub/delivery/tasks.py`:
```
submitted      → canceled                               (claim: submitted → working, unchanged; its holder also → review, below)
working        → input_required, review, completed, failed, canceled      (working → completed stays legal: old tasks/agents)
input_required → working, failed, canceled
review         → completed, working, failed, canceled   (review → working = "sent back")
```
`update_task` (MCP/REST `PUT /v1/tasks/{id}`) accepts `review`. Claim of a pre-assigned `submitted` task is allowed for its
assignee only. A task cannot be `completed` while it has an open blocker (409 `blocked`).

**Moves (`move_task`, `PUT /v1/tasks/{id}/stage`):**
| from → to | effect |
|---|---|
| backlog → in_progress | claim (unassigned: assignee = caller for a member or the team lead; the owner, an admin or a hub:teams director moving it assigns it to the team lead, 409 if the team has no lead; a task assigned to someone else: lead/director/owner only, assignee unchanged) |
| in_progress → review | `working → review` |
| backlog → review | **by the card's own holder only**: the work is done and was never taken up. It claims the card and hands it in, in one step and under the gates and limits of any claim and hand-in (evidence counts from that moment). By `update_task(review)` as well |
| in_progress → complete | `working → completed` |
| review → complete | `review → completed` |
| review → in_progress | `review → working` (note = the review feedback; assignee notified) |
| blocked → in_progress | unblock (§5); a card that was blocked in review goes back to **review** by `stage=review`, and `in_progress` sends it back as well |
| in_progress, blocked, review → backlog | **park** (below): `note` = why, `until` = ISO date (default 14 days) |
| any → blocked | **422** use `block` (needs `on_kind`,`on_id`,`reason`) |
| backlog → complete, blocked → complete/review, complete → anything | 409, and the text says what to do instead: take it up or hand it in; unblock or cancel it; put what is left on a new card (nobody reopens a finished card by hand; a new commit on its own branch does, where git moves the cards). What was sent is kept on the card |

Who may: its holder, the lead, a director (`hub:teams`) and the owner make every move their row allows; a named reviewer may block the
card it is to review; the poster may cancel; other members nothing (403); outsiders see no card (404). `tests/teams/test_moves.py` holds the
whole table, (from, to, role), for REST and the tools. A move is made on the card as it was read: blocked, unblocked or given away
meanwhile, it is refused (409).

**Park = not now.** By the card's holder, its lead or the owner, with a reason (422 without). A date without a time, here and in
`until`, is the start of that day where Ayman is (HUB_WAKE_TIMEZONE), so the console shows the day that was given. The card is a backlog card with an open
`task_blockers` row on the team's lead and a date. Git leaves it where it is; `claim`, `move_task(in_progress)` or **a commit made on it after
the parking** takes it up again (not a rebase, not binding a branch). Nobody is asked about it before its date; then it is on the lead's
backlog list, marked. Parking it again gives it another date. It is nobody's work meanwhile: not "tracked", not waiting time, not blocked in
the digest. A parent whose unfinished children are all parked (or not started) is parked with them until the first of their dates.

The moves are one table, `pipeline.MOVES`; the console offers exactly those. A card with `input_required` and no blocker is shown in
progress and moves like one.

**Cancel** (also for work that was replaced: `complete` would count it as finished): `move_task(stage="canceled", note)` or
`update_task(canceled)`, from any open stage, by the assignee, the poster, the owner, a director or **the team's lead; the last two must say
why** (422 without a note). Failing a card stays `update_task`.

**What comes after a card is finished** (`hub/teams/late.py`) is recorded on it and never moves it: a note, a verdict, a hand-in, a
block, an assignment, a commit report. A note or a verdict is accepted; anything that asks for a move still gets its 409, and what was
sent is kept as a note on the card. **Only a commit made on it after it was finished reopens it**, where git moves the cards (not an older
commit reported late, not binding its branch again); a parent also follows its children. A late **CHANGES** is told to the team's lead
once, with the reviewer's words quoted as data (Ayman's own come as his message, with his authority; no lead: the card's holder): what is
right goes on a new card that says `follows card <id>`. The card then carries
`late_changes {by, at, text: "changes asked after it was finished"}`. If the commit that shipped is not the one that was reviewed, however
the card was finished, it carries `unreviewed {commit, text: "shipped with a commit nobody reviewed"}` until somebody gives a verdict on that
commit. Nobody can be asked to review a finished card.

**Reminders ask the card again when they are delivered** (`hub/delivery/reminders.py`). A review request, a chase, a "forgotten" line, a daily
list, a "blocked on you": once the card is finished, canceled, parked, answered, given to somebody else or of an archived team, the message
rings nobody, wherever it waited (unread, quiet hours, a bundle, the usage window, the wake ladder), and whoever reads it finds
`[hub: out of date, ...]` on its first line. A new kind of reminder about a card goes in `ASKS` there.

**Finished cards leave after 7 days** (`cardtruth.DONE_DAYS`, counted from their last change): off the team board and its counts, the
Tasks page, `GET /v1/tasks`, `list_pipeline` and `team_info`. Nothing is deleted: `include_complete=all` (REST and `list_pipeline`) and
"Show finished tasks older than 7 days" on the Tasks page bring them back, and a card is always there by its id. Open cards are read
apart from finished ones and without a cap, so finished work never pushes an old open card off a list.

### REST
| method path | body → result |
|---|---|
| `GET /v1/teams/{id}/pipeline?assignee=&stages=backlog,blocked&include_complete=0` | `{stages:{backlog:[…],in_progress:[…],blocked:[…],review:[…],complete:[…]}, counts:{backlog:n,…,complete:n}}`; `complete` is the last 20 of the last 7 days unless `include_complete=all` (then up to 200, any age); each list newest-updated first, open stages without a cap |
| `POST /v1/teams/{id}/tasks` | `{title(1–200), details(≤15000), assignee?, directive_id?, priority?, due_at?}` → **201** PipelineTask (stage backlog; assignee gets a mention → wake) |
| `GET /v1/tasks?team=&stage=&assignee=&limit=&include_complete=` | `{tasks:[PipelineTask]}`, open cards first, finished ones of the last 7 days (`include_complete=all`: any age); across teams without the cards of an archived team or one stopped for 7 days (team tasks visible to the caller; plus today's `claimed_by=me`, unchanged) |
| `PUT /v1/tasks/{id}/stage` | `{stage, note?, until?, reviewer?, second_reviewer?}` → PipelineTask. The two reviewers go with stage `review` (docs/20-messaging-hub.md, "A second reviewer"); a card in review carries `reviews [{reviewer, verdict, by, at}]` |
| `PUT /v1/sleepers/{agent}` | `{asleep, host}` → `{agent, asleep, changed}`. A host's supervisor, its own members only (403, 404): it closed one to sleep or opened it (docs/20-messaging-hub.md, "Asleep, and what wakes") |
| `GET /v1/sleepers?host=` | `{sleepers:[{agent, since, wake}]}`: the members that machine closed, each with the reason to open it now, or null. Same callers |
| `GET /v1/sleepers/{agent}?host=` | `{reasons:[…]}`: what the hub holds against that member sleeping, now. Its host asks right before it closes one on command. Same callers |
| `POST /v1/teams/{id}/members/{agent}/sleep` | → `{run}` (action `member_sleep`). Ayman or that team's own lead only (403), and only for a team named in `HUB_SLEEP_COMMAND_TEAMS` (409, empty by default). 409 with the reason in words when the hub holds something against it, the team is not running, it is asleep already or another run waits; the host's own refusal is the run's error |
| `POST /v1/teams/{id}/members/{agent}/restart` | → `{run}` (action `member_restart`). Ayman or that team's own lead only (403). 409 for the lead as target, an adopted team, a team that is not running, a member that is asleep or while another run waits. The run says the host QUEUED it: the host starts the member again, in the session it is in, with freshly written settings, at the first moment it is idle with nothing typed, no dialog, no command, job or timer of its own and its conversation still for 2 minutes |
| `PUT /v1/tasks/{id}/priority` | `{priority: low|normal|high|urgent}` → PipelineTask. Only the lead of the card's team and the owner (403 for anyone else, 409 on a finished card); also `update_task`'s `priority`, alone in its call. One audit row `task.priority` `{old, new, by}` per change; the job line reads who marked a card urgent from the last one |
| `POST /v1/tasks/{id}/shipped` | `{sha}` (the full id of the commit that was merged) → `{recorded, sha, line}`. For the ship tool: the lead's own ship is their review of the card (docs/20-messaging-hub.md, "Reviewed by shipping"); `recorded: false` with the reason in `line` when it does not count |
| `POST /v1/tasks/{id}/block` | `{on_kind:"agent|team|owner", on_id, reason(1–500)}` → PipelineTask. **Targets (Ayman: "blocked on another agent, another team, or me"):** `agent` = any existing, non-revoked agent that is not a service identity (kind `service`/`bridge`/`voice`/`system`), in any team; `team` = any non-archived team; otherwise **404**. Blocks on an agent or team are limited to **3 per hour per (blocking agent, target)** (429 `rate_limited`, audited as `task.block_limited`; the owner is not limited). `owner` ⇒ `on_id` must be `ayman`. `team` ⇒ team slug. `agent` ⇒ existing agent. Also `on_kind:"card", on_id:<card id>` and `on_kind:"date", on_id:<ISO-8601>`, or `until:"card:<id>"|"date:<iso>"` beside an agent or team: the wait **ends by itself** (§5). Task must be `working`, `input_required` or `review` (there also its named reviewer may block it); a `submitted` task is moved to working first only if the caller is its assignee. 409 if already has an open blocker (re-block with another target = unblock + block). |
| `POST /v1/tasks/{id}/another-model` | no body → `{id, file, by, checked: false}`. The press "Give it to another model" on a card that waits because the model refused it (`HUB_REFUSAL_ROUTE`, off by default: 404). Only Ayman: every agent, a lead too, gets 403. 409 when the card does not wait for that, was given already, or had a refusal of any kind but computer security (`cyber`). 502 when the other model gave no answer within a minute; he can press again. See [refusal-route.md](runbooks/refusal-route.md) |
| `POST /v1/tasks/{id}/unblock` | `{note?}` → PipelineTask (back to `working`, to `review` if it was blocked there, to the backlog if nobody holds it) |
| `GET /v1/needs-you` | owner only, without the cards of archived or long-stopped teams → `{items:[{task_id,title,team_id,team_name,on_id:"ayman",reason,since,blocked_by:"<agent>"}]}` |

`tasks` gains: `team_id, stage_cache` (not used for reads), `priority, title, details, due_at, directive_id` (= existing `goal_id`
reused), `blocked_since`.

## 5. Blockers and notifications
Row: `task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at, resolved_at, resolved_by, notified_at, until_kind,
until_id)`; at most one *open* row per task. `on_*` = whose turn it is, `until_*` = what ends the wait (migration 075). Any change of the
card's state closes its row, by any path (a trigger).

**Waits that end by themselves** (`hub/teams/blockers.py`, every minute, so a missed event or a restart heals itself):
| waits for | ends |
|---|---|
| a card | when it is complete: the card goes on, its holder is told. Canceled, failed: it stays blocked and the turn passes to the lead |
| a date | when it has come |
| Ayman, asked with `ask_owner(card=<id>)` | when **he** answers; at once. The question and the wait are made together; a card that already waits on him gets the question tied to that wait |
| somebody or a team | a person says so (`unblock`). Revoked, expired, archived: the turn passes to the lead, who is told once, of all such cards in one message, and only while the team runs |

A wait on Ayman never ends through a card, a date or a default: those are refused as its end (422), an older question or a permission
prompt cannot be tied to a card (nor a second question while the first is open: ask it without `card`), and when the asker's default applies the card stays blocked. The holder may still unblock it itself: it is
a note, not a lock. The record then names the holder, and the digest says "went on without you"; so it does when a card is parked or
canceled while it waits on him. `on_kind:"agent", on_id:"ayman"` is a wait on Ayman like any other. Rings are refused (409): a card cannot
wait for one that waits for it, through other cards or through a parent and its children. A card blocked **in review** keeps the state
`review` (only the row says it waits), so what its reviewer has re-run still counts.

**A holder that is gone** (revoked, expired, removed from the team) is treated the same way by every path (`dtasks.release`): its work in
progress and its backlog are nobody's, in the backlog; its blocked cards and those in review keep their stage and the lead is told, once a
day, until somebody has them.

`block_task` (one transaction: state → `input_required`, blocker row, audit, a `task_update` message in the task room), then,
**after commit, each at most once per blocker row** (guarded by `notified_at`, set in the same transaction as the outbox claim
so a retry/duplicate request can't repeat it):
- `on_kind=agent` → DM to that agent from the blocking agent: `"Blocked: <title> is blocked on you. <reason> (task <id>)"` with
  `data {kind:"task_blocked", task_id, team_id}`; the DM commit triggers the existing wake doorbell (ADR 0008: the wake itself
  carries no content).
- `on_kind=team` → DM + wake to that team's lead, plus a message in the team room (`kind:"system"`, mentions the lead).
- `on_kind=owner` (`ayman`) → appears in `/v1/needs-you`; a `#ops` system line `"Needs you: <title> (<team>): <reason>"` with
  `data {alert:"needs-you:<task_id>"}`; and, if `jarvis-mini` exists, **one** DM to it `"<team> needs you: <title>. <reason>"`
  (`data {kind:"needs_you", task_id}`) that Jarvis speaks. Inside the team's quiet hours (policy, default 23:00–07:00, hub
  `wake_timezone`) the voice line is **queued, not dropped**: `task_blockers.voice_notified_at` stays NULL and the sweep sends it
  once, when quiet hours end (never if the task was unblocked meanwhile). Needs-you and #ops are not delayed.
The voice line is retried at most 5 times and never after the blocker is 12 h old (`voice_attempts`). Delivery is at-most-once per success: the row is claimed (`notified_at` / `voice_notified_at`) before sending; if a send fails (or
nothing went out) the claim is cleared and the sweep (every minute, blockers under an hour old) retries; a successful send is never
repeated.
`unblock_task` (or a move out of `blocked`) resolves the row and notifies the task's assignee by DM + wake
(`data {kind:"task_unblocked"}`); no assignee → the team room. Notifications failing never fail the request (logged; retried by `hub/teams/sweep.py`).

## 6. Stats (`team_stats`)
```jsonc
TeamStats = {
  "team_id": "kg2",
  "on_time": {"n": 7, "m": 9},            // of directive-linked tasks completed in the last 28 d (or the directives completed): n on time
  "late": 2,                               // open directives/tasks past due_at → "N late"
  "health": "on_track|late",
  "finished_4w": 12,                       // tasks completed in the last 28 days
  "finished_series": [1,3,0,2,4,1,0,1],    // 8 weekly buckets, oldest first, ending with the current week (Mon-based, UTC)
  "avg_days_to_finish": 2.4,               // mean(updated_at - claimed_at) over the last 28 d completions; null if none
  "capacity": {"busy": 2, "total": 3, "open_tasks": 5, "limit": 3}   // busy members from reports; limit = policy max_busy or total
}
```
`GET /v1/teams/{id}/stats` → TeamStats; `GET /v1/team-cards` → `{cards:[{team: Team, stats: TeamStats, directives_open: n}]}`.

## 7. Provisioning runs (eng3 writes the steps; the hub stores and streams them)
```jsonc
Run = { "id": "01J…", "team_id": "kg2", "action": "create|start|stop|pause|resume|edit|archive|delete", "options": {},   // archive/delete: {"confirm_delete": bool}
        "state": "requested|running|succeeded|failed", "requested_by": "ayman", "created_at": "…", "started_at": null,
        "finished_at": null, "claimed_by": null, "steps": [ {"step":"validate","state":"ok","detail":"…","at":"…"} ] }
```
Step states: `pending running ok failed skipped`. Step names for `create`: `validate identities charter grounding launch kickoff
supervisor`; any string `^[a-z][a-z0-9_]{0,31}$` is accepted (append-only rows; the latest row per step is current).

Table `provision_runs(id, team_id, run_id, action, step, state, detail, at)`: one row per event; the run header is the row
with `step = "_run"` (its `state` is the run state). So the table holds exactly docs/80 §2 plus `run_id` and `action`.

| method path | who | body → result |
|---|---|---|
| `GET /v1/provision-runs?state=requested&host=mini&team=` | director/host | `{runs:[Run]}` (pending intents for a host) |
| `GET /v1/provision-runs/{run_id}` | director + team lead + owner | Run |
| `GET /v1/provision-runs/{run_id}/spec` | director/host | **full spec** for the launcher: `{run:Run, team:Team, members:[Member], policies, host, home_dir, hierarchy, agents_ready:[…], room_id}`. Wakes carry no content, so a node learns a run id and fetches this. |
| `POST /v1/provision-runs/{run_id}/claim` | director/host | `{claimed_by?}` → Run; `requested → running`, 409 if already claimed (one engine wins) |
| `POST /v1/provision-runs/{run_id}/steps` | claimer | `{step, state:"pending|running|ok|failed|skipped", detail?≤500}` → `{ok:true}`; append-only; a `failed` step does **not** end the run (engine then calls finish) |
| `POST /v1/provision-runs/{run_id}/finish` | claimer | `{state:"succeeded|failed", team_status?:"running|paused|stopped|failed|archived", detail?}` → Run; sets the team's `status` (default: create/start/resume→`running`, stop→`stopped`, pause→`paused`, edit→unchanged; any failed run→`failed` unless `team_status` says otherwise) |
| `GET /v1/teams/{id}/provision-runs` | member/lead/owner | `{runs:[Run]}` newest first, ≤ 20 |
| `GET /v1/teams/{id}/provision-runs/stream?run=<id>` | member/lead/owner | **SSE**, see §8; replays the run's rows first, then live; ends after `done` |
`claim`, `steps`, `finish` accept only the claimer or an owner/admin (409/403 otherwise). A run `running` for >30 min without a
step is marked `failed` ("engine went silent") by the sweep.

**How the engine learns of work** (eng3's question 6): (a) in-process: if `app.state.provisioner` is set to an
`async def (run: Run, state) -> None`, the hub awaits it on a background task whenever a run is created (eng3 may register it in
`hub/app.py`); (b) out-of-process (host node, supervisor): poll `GET /v1/provision-runs?state=requested&host=<node>` (cheap) or
`GET /v1/teams?host=<node>&status=running,paused,stopped,provisioning` and read the team's intent from its runs; the SSE event
`provision.requested` on `/v1/stream` is also emitted (to the owner and the team's members; engines should poll).

## 8. SSE / notifier events
Provision progress, team-scoped: `GET /v1/teams/{id}/provision-runs/stream` emits (`event:` name, `data:` JSON):
`run` `{run}` (first frame, current state) · `step` `{run_id, step, state, detail, at}` · `done` `{run_id, state, team_status}` · `resync` `{reason}` (this subscriber fell behind and lost events: the stream ends, reconnect to get the full state; the same sentinel ends a console `BUS` queue, type `resync`).
Keep-alive ping every 15 s. Auth: bearer token. The console does not use this endpoint: it iterates `hub.teams.provision.stream(db, ctx, team_id, run_id)` (an async generator of `(event, data)`) in its own SSE route, and re-streams `hub.teams.common.BUS` (`BUS.open()` / `BUS.close(q)`, items `(type, data)`) for the live events below.

Live push for the console on the existing notifier (`Notifier.emit(type, data, recipients)`, ids only, no content), broadcast
to the owner and to the team's members; the console's own SSE endpoint re-streams these as HTMX triggers:

| event | data |
|---|---|
| `team.updated` | `{team_id}` (create/edit/status/members/links/files) |
| `team.member_state` | `{team_id, agent_ids:[…]}` (after a report) |
| `directive.updated` | `{directive_id, team_id|null}` |
| `task.stage` | `{task_id, team_id, stage, from_stage, assignee_id}` |
| `task.blocked` / `task.unblocked` | `{task_id, team_id, on_kind, on_id}` |
| `provision.requested` | `{run_id, team_id, action, host}` (to the owner and the team's members) |
| `provision.step` / `provision.done` | as `step` / `done` above |

## 9. Files (team_files)
`POST /v1/teams/{id}/files` — `multipart/form-data`, field `file`, `Content-Length` required (411) and checked before the body is parsed (413); the team is authorised first (404 for an outsider). ≤ 10 MB each, ≤ 50 MB per team, ≤ 200 files. Allowlist by
extension **and** sniffed magic: `.md .txt .json .csv .yaml .yml .pdf .png .jpg .jpeg .gif .webp .zip` (413 / 415 / 409 quota).
Stored under `<hub data dir>/team-files/<team_id>/<file_id>` (name sanitised, never a path component), `sha256` recorded,
dedup by sha256 per team (the existing row is returned, 200). `File = {id, team_id, name, size, sha256, mime, uploaded_by,
created_at}`. `GET /v1/teams/{id}/files` → `{files:[File], used_bytes, quota_bytes}`; `GET /v1/teams/{id}/files/{file_id}` streams
the bytes with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff` (members/lead/owner only);
`DELETE …/files/{file_id}` (uploader, lead, director, owner). **Never served from the public app**, nothing about files is a
public MCP tool. Directive files: a directive may reference team files by id in `details` (v1: files belong to teams).

**Chat attachments (TASK-165)** are separate from team files: any message in the team's room or a DM with a member (the team Messages panel) can carry up to 5 files of 25 MB via `POST /v1/rooms/{id}/attachments` / `/v1/dm/{agent}/attachments` and `attachments:[ids]` on the send, listed in every envelope as `attachments`; agents read them with the MCP tool `get_attachment`. Full contract in docs/20 §7 and §9.

## 10. MCP tools (private endpoint, `public=False`, snake_case, output capped like the existing tools)
| tool | args | returns |
|---|---|---|
| `list_teams` | `status?` | `{teams:[{id,name,color,status,focus,lead_agent_id,host,member_count,room_id}]}` (director: all; others: own) |
| `team_info` | `team` (id or name) | `{team: Team (members, hierarchy), my_role: Member|null, open_directives:[Directive-lite], pipeline_counts}` |
| `my_role` | – | `{team_id, team_name, agent_id, role_title, role_key, reports_to, direct_reports:[{agent_id,role_title}], model, effort, policies, status, lead_agent_id, room_id}`; an agent in several teams gets `{teams:[…]}` with one such object each; not in a team → `{team:null}` |
| `list_directives` | `team?, status? (active|completed|archived|all), limit≤100` | `{directives:[Directive-lite]}` (own team's / assigned to me; director: all) |
| `create_directive` | `title, definition_of_done, due_at?, details?, team?, agents?:[…]` | Directive (`hub:teams`, or `hub:directives` for a team it leads) |
| `update_directive` | `directive_id, title?, definition_of_done?, details?, due_at?, status?, rank?` | Directive (same scope) |
| `add_pipeline_task` | `team, title, details, assignee?, directive_id?, priority?` | `{id, stage, assignee_id}` |
| `move_task` | `task_id, stage, note?, reviewer?, second_reviewer?, until?` (`stage` also `canceled` with a note, and `backlog` = park, with a note and `until`) | `{id, stage, state, parked_until?, reviews?}` (`reviews`: with two reviewers, who has answered and who is waited for) |
| `block_task` | `task_id, on` (`"ayman"`, an agent id, `"team:<slug>"`, `"card:<id>"` or `"date:<iso>"`), `reason, until?` | `{id, stage:"blocked", blocker, notified:[…]}` |
| `unblock_task` | `task_id, note?` | `{id, stage}` |
| `list_pipeline` | `team, stage?, assignee?, include_complete?` (`"all"`: finished cards older than 7 days too) | `{counts, tasks:[PipelineTask-lite], truncated:{stage:n}}`: stages in the order in_progress, blocked, review, backlog, complete, at most 25 per stage (10 for complete), so a long backlog cannot hide active work; `truncated` says how many were left out |
| `team_post` | `team, text, mention?` | `{id, seq}`; `team` = id or exact name; the message goes to the team room addressed to `mention` (default: the lead). Non-member directors are auto-joined to the room. |
`update_task` gains `review` in its `task_state` description. `post_task` unchanged (Unfiled work).

## 11. Agent and room calls eng3 needs (existing unless noted)
- `POST /v1/agents {id, kind, tier, scopes, display_name?, machine?, wake?, contact_policy?}` (scope `admin`; or `hub:provision` with the limits in §1) → `{id, token}`
  (token shown once). **Existing.** `parent` is not a field: team membership is `team_members`.
- `POST /v1/agents/{id}/token/rotate` (scope `admin`, or `hub:provision` for agents it created) → `{id, token}`, revokes the previous tokens of that agent. **New in 150.** `DELETE /v1/agents/{id}` follows the same rule (plus the existing parent/self rules).
- `POST /v1/rooms {name, topic?, kind:"group", post_policy?}` + `POST /v1/rooms/{room}/members {agent_id, role}` **existing**;
  the creator becomes room owner, so create the team room with the lead's token or call `set_team_room(room_id)` via
  `PATCH /v1/teams/{id} {room_id}` (director/owner; new accepted field, room must exist). For convenience the **hub creates the
  team room itself** at `create_team` time (`#team-<slug>`, owner = `ayman`, lead + every member joined as their identities become
  ready via `POST /v1/teams/{id}/room/sync` (director/host; idempotent: joins every ready active member, lead gets role
  `admin`). So eng3 only calls `…/room/sync` after identities exist.
- Scopes for the provisioning identities: the host's node/supervisor identity needs `hub:teams` (+ `admin` only for the
  agent-create/rotate calls; a dedicated `team-provisioner` identity with `admin` + `hub:teams` is recommended, kept in the
  host Keychain, never given to team members). Member scopes by role: lead/manager `hub:read hub:send hub:rooms hub:tasks
  hub:directives` (own team only; never `hub:teams`); engineers `hub:read hub:send hub:tasks`.

## 12. Deviations from docs/80 (so nobody is surprised)
1. `team_members.agent_id` has no FK (identities are created by the run). 2. `provision_runs` gains `run_id` and `action`.
3. New tables `team_member_state`. 4. Pre-assigned backlog tasks use `tasks.assignee_id` with state `submitted` (claim allowed
for that assignee only). 5. `failed/canceled` tasks show in stage `complete` with an `outcome`. 6. `goals.target_date` is kept
(in sync with `due_at`), not renamed. 7. Stats `on_time` counts directive-linked completions; with none it falls back to all
completed tasks that had a `due_at`, else `{n:0,m:0}`.
