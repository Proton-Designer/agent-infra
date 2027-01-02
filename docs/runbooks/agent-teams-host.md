# Agent teams: the host side (TASK-151, docs/80-agent-teams.md §4, §5)

The hub stores teams; a **host** (the Mac mini, or the MacBook) turns a spec into running tmux sessions. Package `hub_teams/`; the API it
talks to is `docs/80-agent-teams-api.md` (§7 runs, §11 agents and room). Nothing here runs inside the hub process.

## Pieces
| piece | what it does |
|---|---|
| `hub_teams.provision` | the provision run: `validate identities charter grounding launch kickoff supervisor` (each idempotent, each reported to `provision_runs`) |
| `hub_teams.charter` | `<home>/.agent-team/`: `TEAM.md`, `ROLE-<agent>.md`, `RESUME_PLAN-<agent>.md`, `LANE-<agent>.md`, `hierarchy.json`, `directives.json`; a managed block in `<home>/CLAUDE.md` that imports `TEAM.md` |
| `hub_teams/hooks/session_start.py` | SessionStart (startup, clear, compact): identity, role, hierarchy, `RESUME_PLAN`, open tasks, active directives. Copied into `.agent-team/bin/` |
| `hub_teams.launcher` | tmux `team-<slug>`, a window per member; per member `settings.json` (hooks, permission mode, desktop deny), `mcp.json`, `launch.sh` |
| `hub_teams.supervisor` | `python -m hub_teams supervise` (launchd): runs from the hub, restarts with backoff, compaction, usage pause, state reports every 30 s |
| `hub_node` action `team_launch` | MacBook path: the hub's wake names a **run id only**; the node runs `uv run python -m hub_teams run <run id>` and the host pulls the spec |

## Install on a host
1. `scripts/prod.sh hub agent create team-provisioner --kind claude_code --tier local --machine <host> --scopes hub:read,hub:send,hub:teams,hub:directives,hub:provision`
   (no `admin`; needs TASK-150 on the hub for `hub:teams`/`hub:provision`: the hub lets it create only claude_code/local identities with member scopes, prefixed by an existing team slug, and rotate/revoke only agents it created); store the token once in Keychain item `agent-hub-team`, account `team-provisioner`
   (hidden prompt, printed by the installer). This identity is never given to a team member.
2. `integrations/launchd/install-team-supervisor.sh <host>`: renders and loads `com.agent-infra.team-supervisor`. Without the token it renders but does not load.
3. MacBook: install hub-node as usual (`install-hub-node.sh`); it already allows `team_launch`. The hub asks it with `{"action":"team_launch","target":{"run_id":"<ULID>"}}`.

### A Linux host (no Keychain)
Tokens are files, one per agent, in `~/.local/state/agent-teams/tokens/` (`TEAMS_STATE_DIR/tokens`): the folder 0700, each file
0600, both the supervisor's user. A file or folder that is not private is not read, and the reason is said without the token.
Store the provisioner's token as the file `team-provisioner` there (write it with `umask 077`; never pass it as an argument).
Managed settings are `/etc/claude-code/managed-settings.json`. A Mac keeps using the Keychain and never reads these files.
Setting one up from nothing, its systemd services and WSL2: [linux-host.md](linux-host.md).

## What a member is
* Identity `<team>-<role>-<n>`, kind `claude_code`, tier local; scopes: lead/manager `hub:read hub:send hub:rooms hub:tasks hub:directives`, others `hub:read hub:send hub:tasks`.
  `hub:directives` without `hub:teams` = directives for the holder's OWN team only; members never get `hub:teams` (cross-team powers: owner, admin, `team-provisioner`, `jarvis-orch`, an explicit chief of staff). Jarvis (TASK-153): the `jarvis-orch` identity needs `hub:teams` + `hub:directives` added once by the lead/owner before `team_post` to any team / `create_directive` work.
  Token in Keychain item `agent-hub-team` (account = agent id); `launch.sh` reads it into the claude process env only. It is in no file and on no command line.
* `claude --model <m> [--effort <e>] (--session-id|--resume) <fixed uuid> --permission-mode <policy> --setting-sources project,local --settings <member>/settings.json --strict-mcp-config --mcp-config <member>/mcp.json` (plus `--dangerously-load-development-channels server:hub` only when the hub has `HUB_TEAM_DEV_CHANNEL=1`, see below).
  `--setting-sources project,local` leaves out the machine's user settings: their agent-hub plugin would give every session a different identity. Session ids are derived from team+agent, so a restart uses `--resume` and the transcript is findable (ctx %).
* **No channel by default.** With the development-channel flag Claude Code shows a full-screen security confirmation on every launch and relaunch; no agent may approve it, so members stall. So the flag is off and `mcp.json` has `HUB_CHANNEL_PUSH=0` (the member keeps the hub MCP server and its tools). Without the channel nothing is pushed into a running session: messages wait in the inbox, the wake ladder (`HUB_WAKE_LADDER=1`) can ring an idle non-lead member's tmux window, and the peek hook says how many wait. The peek is on when the hub has `HUB_PEEK_HOOK=1`: adopted members get it from the agent-hub plugin's hooks, managed members (the lead too) from their own `settings.json` (`hub_hook.py member-prompt` at each prompt, `member-stop` before a turn ends; counts only, nothing while the member is quiet). An idle managed member, the lead included, is woken by the doorbell its Stop leaves running (`member-doorbell`, asyncRewake, the plugin's rules: counts only, held while quiet except for Ayman's own, at most 8 rewakes until a new prompt, ends after 30 minutes with nothing); after that, only the wake ladder, which never types into a lead's window. With the channel on, a member rendered at that setting gets no `member-stop` and no doorbell (messages are pushed to it); the peek at each prompt stays. To turn the channel on: have a machine administrator allow it with managed `allowedChannelPlugins` (admin password; this is what removes the prompt), then set `HUB_TEAM_DEV_CHANNEL=1` on the hub and restart it. Hosts learn it with their next report and apply it at the next launch of a member.
* **An adopted member's start text.** Its launch script adds `--settings members/<id>/settings-adopted.json`: one SessionStart hook
  (`session_start.py --adopted`: plan, owner's orders, directives, log, role, TEAM.md; open tasks and the Brain index are left to the
  plugin in its profile, which also registers its wake and rings it). Claude Code adds these hooks to the member's own; nothing in its
  profile changes. A member already running gets it at its next restart.
* **Forbidden-ops gate always on** (vendored from the overnight-session skill) plus the **pause gate** (denies real-work tools while `.agent-team/PAUSE` exists). Desktop control (`mcp__cua-driver__*`, `macctl`, `cua-driver`) denied unless the policy names the member or its role.
* First-run dialogs (folder trust, bypass mode, MCP checklist, development channels) are answered by the launcher (`hub_teams/dialogs.py`; the cursor starts on "No, exit", and Enter on the MCP checklist toggles a row, so it walks to "Enable selected").

## Who hears what (room policy, Ayman 2026-11-24, TASK-172)

- **Team rooms: every member hears every message** (`members.notify = 'all'`), plain, with no sender filtering: the owner's "everyone,
  react to this" needs no @mention. The hub sets it when it syncs the room (`POST /v1/teams/{id}/room/sync`, run by provisioning);
  migration `019_team_room_notify.sql` repaired rooms that existed before. A member who deliberately chose `none` keeps it.
- **Shared channels** (#general, #ops, #work-queue, #brain-updates, #announcements) stay on `mentions`: only @mentions and DMs push.
- **DMs always** reach their recipient.
- What `notify='all'` does: the wake rings for any message in the room, and hub_channel's push (`mentions_only`) now also
  passes every message of a room where the member is on `all`; the full `read_inbox` always showed everything. The nudges that say
  "N for you" (hooks and the idle doorbell, plugin 0.2.19) count only what is for the member and Ayman's own posts: a member with no
  channel that is idle at its doorbell reads the rest of the room at its next look.
- Prod fix for a room created before this: `sqlite3 <hub.db> ".backup <copy>"`, then restart the hub (migration 019 applies on start)
  or run the one-liner `UPDATE members SET notify='all' WHERE room_id=<team room> AND notify='mentions' AND role!='owner'`.

## Supervisor behaviour (docs/80 §5)
* **Crash restart**: a missing window, or a window whose foreground process is a shell, is restarted: 0 s the first time, then 5 s, 10 s, 20 s ... up to 5 min (per member, 10-minute window).
* **Compaction**: lead and members have their own rule (off / at N% of context / task boundary / lead decides). At the threshold, at an idle moment, one member at a time (stagger), 10-minute cooldown:
  checkpoint message, wait for a fresh `RESUME_PLAN-<agent>.md` and an idle pane, then `/compact keep: ...` (mode `compact`) or `/clear` (mode `rotate`; SessionStart reloads the charter). It never types mid-step. If the checkpoint never finishes: retry in 10 minutes, except at >=70% where it goes ahead.
* **Usage**: reads `usage-state.json` in the folder of the team's Claude account (`~/.claude` for the first one). It is written by
  the status line script of that account; each member gets the account's `statusLine` in its own settings at its next start (a
  member loads no user settings). `scripts/setup-account.sh` gives a second account that script. Beside that file, `statusline-sessions/` holds each session's line: where it is there, the session
  Claude answered last speaks, dated by that answer (its transcript), because a redraw re-stamps old figures. A reading older than
  15 min is ignored. At N% of the 5-hour window it tells busy members to checkpoint, writes `PAUSE`, and at `resets_at + 60 s` removes it and tells everyone to resume from `RESUME_PLAN`. Weekly guard: same, until the weekly reset. A manual pause never auto-resumes.
* **One window alone**: Claude may send only the weekly figure, or only the 5-hour one. The missing one is "not reported", never 0:
  the plan says "No 5-hour figure" and the 95 % pause cannot happen. What stops a team then is Claude's own limit answer: a member
  whose last reply is that error is told to its lead (to Ayman for the lead) after 2 minutes, and nothing is typed. Not yet seen on
  a real limit: the host reads the transcript's `error: "rate_limit"`.
* **Restart of one member** (new launch settings, hooks, status line reach it only at a start): its lead or Ayman calls
  `POST /v1/teams/{id}/members/{agent}/restart`. It is queued and done when nothing would be lost (see the API doc); the host logs
  `member_restart_queued`, then `asked_restart`. One that dies meanwhile is brought back by the crash restart, with new settings too.
* **Reports**: `PUT /v1/teams/{id}/member-state` every 30 s: `idle | busy | compacting | paused | down` + ctx %.
* **Edits** (a run with action `edit`): charter regenerated, identities created for new members, affected members notified by DM, removed members' windows closed, a model change restarts that member at its next idle moment.
* `max_busy` is advisory in v1 (written into TEAM.md); the supervisor does not suspend members.

## Operating
* State: `~/.local/state/agent-teams/{teams,supervisor}/<slug>.json` (registry + per-team memory) and `supervisor.log` (at 10 MB it becomes `supervisor.log.1`); logs `~/Library/Logs/agent-infra/team-supervisor*.log`.
* `python -m hub_teams status` lists teams. `tmux attach -t team-<slug>` to watch (do not type into a member's window while it works).
* Live smoke (creates and revokes 3 hub agents and removes ~/dev/scratch-team): `uv run python scripts/teams-live-smoke.py --yes`.
* Cloud teams (`claude_cloud`): not built; the spec parser refuses any kind but `claude_code` on a host.

## A tmux server of its own for each new team (off)
`touch ~/.local/state/agent-teams/own-tmux.on` (or `HUB_TEAM_OWN_TMUX=on` in the supervisor's launchd environment): a team
CREATED after that runs in the server `team-<slug>`, so one server that ends takes one team with it. Teams that are there
already stay on the default server. Which team is where is `~/.local/state/agent-teams/servers.json`.
* Attach: `tmux -L team-<slug> attach -t team-<slug>` (plain `tmux attach` will not find it).
* `send-to-agent.sh` and other scripts run from outside such a team find nothing by its session name; inside a pane they work.
* Before switching on: the hub node and the supervisor run this release (a ring into such a team needs the server's socket in
  the member's record, which only the current hook writes).
* **Before rolling back to a release from before this**, stop every team that has its own server (`servers.json` names them):
  the older supervisor looks for their members on the default server, finds none and starts each one a second time.
* Not tried on the real Mac: such a server is started by the supervisor, so macOS may ask again for file or privacy access
  for its members. Create one test team first and watch it through a piece of real work.

## Two repairs that ship in practice
* **A lost tmux socket** (the server runs, its socket file is gone, for example after `/private/tmp` was cleaned). The supervisor takes up
  no run and starts nobody while it lasts, and sends each team lead here one message with the command: `kill -USR1 <server pid>`.
  To let the supervisor do that itself: `touch ~/.local/state/agent-teams/tmux-repair.on` (remove the file to switch it off; no
  restart). `HUB_TMUX_REPAIR=on` does the same, but only from the supervisor's own launchd environment: the hub's `.env` is not
  read by this process. Before switching on, read `~/Library/Logs/agent-infra/team-supervisor.log` for `tmux_socket_gone`: every
  time should be one where `kill -USR1` was the right thing. A lead idle so long that its own doorbell
  has ended (30 minutes) cannot be rung while the socket is gone (the hub node types through tmux): the message waits until then.
* **A ring whose session is gone** (the hub's switch, `HUB_WAKE_REPAIR=on` in the hub's `.env`, then restart the hub). Two rings
  in a row answered `unknown_session` mean the registered target is dead: it is taken away and the host registers the member's
  present session (once in 10 minutes per member at most). In practice mode the hub only writes `wake.target_would_drop` to the
  audit log: before switching on, check that each of those members' sessions really was gone.

## Teardown: archive and delete (`hub_teams/teardown.py`)
* **archive** (hub run `action: "archive"`, or `uv run python -m hub_teams teardown <slug>` on the host): stop the team (busy members checkpoint first), revoke every member agent on the hub (`DELETE /v1/agents/{id}`, `hub:provision`: only agents the provisioner created; 404 = already gone), delete their Keychain items, move `<home>/.agent-team/` to `<home>/.agent-team.archived-<date>/` (charter, RESUME_PLANs and LANE files survive), take the managed block out of `<home>/CLAUDE.md`, drop the team from the supervisor registry, and finish the run with `team_status: archived`. Steps reported to provision_runs: `stop revoke keychain charter [delete] supervisor`.
* **delete** (run `action: "delete"` with `run.options.confirm_delete: true`, or `teardown <slug> --delete --confirm`): archive, then remove the home directory ONLY if the explicit confirm flag is set, provisioning created the directory (marker `created-by-provisioning` in the charter), it is strictly inside an allowed root (not a symlink, not the root itself) and no git repo in it has uncommitted changes. Otherwise the `delete` step reports `skipped: <why>` and the archive stands.
* Idempotent and kill-safe: the registry entry (which names the members) is dropped last, so a run killed anywhere is run again and converges (tests kill mid-teardown and retry). A failed step stops the run; the team stays out of the supervisor's way (registry status `archived`) until a retry finishes.
* The kickoff DM carries a kickoff id (`data.kickoff_id`, also in the text); the marker `kickoff.json` is written `pending` BEFORE the DM and `sent` after, a retry resends with the same id and the lead ignores an id it already acted on.

## Security notes (from the TASK-151 review)
* Members run as the same macOS user in `bypassPermissions`; the PreToolUse gate is the guard, and **a hook is not a sandbox**. The gate now denies Bash that reads or writes the Keychain (`security find|dump|delete|add|...`, anything naming `agent-hub-team`), Bash/Write/Edit/NotebookEdit that touch `<home>/.agent-team/{bin,members}/` or `PAUSE` (a member cannot edit its own gate or lift a pause). Residual risk: a `python -c` subprocess can still call the Keychain API. Mitigation to build later: a separate keychain for the provisioner token. Decision pending with the lead whether v1 accepts that.
* `home_dir` is normalised and any `..` is refused before the allowed-root test (the hub rejects it too; the host never relies on that).
* Keychain writes use `security -i` stdin (the token is never in argv). `delete` moves the home directory to the Trash (`TEAMS_TRASH_DIR` in tests) and refuses when any git repo holds uncommitted/untracked work, stashes, or commits not on an upstream.
* The supervisor's member-state heartbeat runs on its own thread (every 30 s), so a long restart or stop no longer makes the hub show the team `down`. A member removed by an edit is revoked on the hub and its Keychain item deleted.

## Failure map
| symptom | cause / fix |
|---|---|
| provision run fails at `identities` with `hub 403` | the provisioner token lacks `hub:provision` (or the prefix is not an existing team slug); recreate it with the scopes above |
| a member window shows "no token in Keychain item agent-hub-team" | the identities step did not store its token (or the Keychain is locked): rerun the run (idempotent; a missing token on an existing agent is rotated) |
| supervisor logs `settle_timeout` | a dialog it does not know (Claude Code changed its wording): attach, answer it, update `hub_teams/dialogs.py` |
| team stays `provisioning` | the run never finished: the hub marks a run silent for 30 min as failed; check `supervisor.log` and rerun |

## Verified live (2026-11-24, Mac mini, `scripts/teams-live-smoke.py`)
A real 2-member team (lead sonnet + engineer haiku) in `~/dev/scratch-team`, real hub identities and Keychain items, torn down afterwards: 13/13 checks.
* Provision run: 7 steps ok in 15 s (identities created through the admin CLI, charter, hooks, two claude sessions up with all dialogs answered).
* Both sessions loaded their grounding through the SessionStart hook (found in their transcripts by the fixed session id).
* The kickoff DM reached the lead over the hub (Channels push); the lead built a scaffold, tasked the engineer, the engineer answered by DM.
* Supervisor tick reported real ctx % and idle/busy per member; killing the engineer's window was repaired (`--resume` of the same session).
* The forbidden-ops gate denied a force push; teardown revoked the agents, deleted the Keychain items, killed the session, removed the directory.
Not exercised live (covered by tests on a fake claude): compaction at a threshold, usage pause/resume, hub-issued stop/pause/resume/edit runs, and `team_launch` through a real hub-node (needs TASK-150 on the hub).

## Which Claude account a team runs on (TEAM-ACCOUNT)
New team asks for it when `HUB_PLAN_ACCOUNTS` names more than one (`main=@a,claude-b=@b`). The team's policy `claude_account` holds the label; the host turns it into its own folder (`main` = `~/.claude` with `CLAUDE_CONFIG_DIR` unset, `claude-b` = `~/.claude-b`) and refuses a start when nobody is signed in there. Usage pauses follow that account. A stopped team can be switched on its page: its next start continues from the RESUME_PLANs. Conversations stay in the account they were held in: the first start there begins new ones, and switching back reopens the old ones.
On creation and on Start the host opens one window attached to the team's tmux session: Ghostty for `main`, Terminal for any other. Closing it stops nothing; none opens when the session is already on screen.

## agent-job: a job that holds a slot and does nothing (practice)

A test or build job whose processes used under 2% of a core for 5 minutes while another waits gets one line in `door.jsonl`
(`"would": "ask its owner"`, with who, card, seconds idle and how many waited), and `agent-job status` says so while it lasts.
Nothing is stopped and nobody is messaged. Only the job's own processes are seen: a job whose work runs in Docker or another
program it does not start can look idle when it is not.

## agent-job: the order of the line by card (practice)

The old order still decides every start (`--urgent` counts as before). Beside it, each start writes to
`~/.local/state/agent-jobs/door.jsonl` the job's card and rank, how many waited, and under `would` who the new order would
have picked when that is another (test and build only; deploys keep their own slot and order): urgent card (Ayman's mark first, then the longest wait), waited over 1 h, release (the job
runs on the commit somebody holds the turn to ship for, or it was started with `--card` of the card marked below), card whose review verdict is still missing or that another card waits on, the rest (short before long); equal ones
take turns by team.

- The folder the job works in is the one `uv run --directory`, `make -C` or the first `cd` of a `sh -c` script names, else
  its own.
- The card is `--card <id>`; else the card the hub has for that folder's branch; else the one named by `(card: <id>)` in the
  branch's newest own commit that is not on main, if still open; else the card the member moved into progress last (24 h).
- Long is a `make check`, or work that took 10 minutes or more last time: the same command, or for a script the same make
  targets and pytest files in the same repository. Work never run before counts as short.
- The supervisor writes `line.json` beside the queue every minute from `GET /v1/job-line`. Missing or older than 15 minutes:
  every job is "the rest", and the line says so (`line_file`). The log says `job_line_failed` once per kind of failure.
- Urgent counts when Ayman or the card's lead marked it: the last change of its priority, else the card as it was posted.
  The lead changes it on their own team's open cards, Ayman on any open card: on the card in the console, with
  `update_task(message_id, priority=...)` or `PUT /v1/tasks/{id}/priority`. Each change is an audit row `task.priority`.
- While a job queued by an older copy of `agent-job` waits, the old order holds for all (`old_copy`).
- A team that does not ship with the turn: its lead runs `agent-job release --card ID` (`--off` takes it back), and the jobs
  of the release check are started with that `--card`. One card per team; the mark ends after 6 h or when the card is done.

## agent-job: Docker is given out to one big user at a time

Docker's machine is small (2 GB, no swap): what runs out of memory there is killed, and the Mini still says "normal".

- A test, build or drill job that needs a large part of it says `agent-job test --docker -- ...`. A `make check` counts as one
  without the word, also inside `bash -c`. Small test containers in ordinary tests need nothing.
- One such job runs at a time. The others wait in a line of their own, before they join the test queue, so nothing else stands
  behind them: urgent first, then the release, then by arrival. One that has the turn and still waits for a test slot gives it
  back to an urgent or release job.
- One whose own lane has no free slot (a drill behind a long drill) stands behind one that could start now, and gives the turn
  back for it; a later job of its own lane that needs no Docker may then take the slot before it. The release's check keeps
  the turn while it waits.
- Before its turn starts the free memory in Docker's machine is read (`colima ssh -- free`). Under 700 MB it waits and names the
  two largest containers; after 10 minutes it starts anyway and says so. No answer from colima holds nobody. Nothing in Docker
  is stopped or removed.
- `agent-job status` says who has Docker and who waits for it.
- `AGENT_JOBS_DOCKER_NEED_MB` and `AGENT_JOBS_DOCKER_WAIT_S` change the two numbers for one job.
- Measured on 1 Jan 2027, one full check: its Neo4j held 540 MiB at most and Docker's free memory fell from 1455 to 977 MB. The
  graph tests can start one Neo4j per test worker, so two at once would take about twice that.

## The resources program (`hub_teams/resources/`)

A small program of its own: it reads memory, disk, CPU, programs and the plan, ties each process to an owner, and writes
`resources.json` (every 10 s) and one line a minute to `health.jsonl`, both in `~/.local/state/agent-teams`. It stops, deletes and
restarts nothing ("practice": leftovers only say what a later step would do). It needs no hub and no token.

- Look once, writing nothing: `uv run --frozen python -m hub_teams.resources --once`
- Install on a host: `integrations/launchd/install-resources.sh --load` (`--uninstall` removes it). Log: `~/Library/Logs/agent-infra/resources.log`.
- While it writes, the supervisor takes no memory sample of its own; it still warns, and sends the file with its health report.
  If the program stops for 3 minutes the supervisor samples again.
- A figure that could not be read says "not known" and never lets the level fall.
- Docker memory (`docker.py`): the Docker machine (Colima) has a fixed 2 GB and no swap, and macOS cannot see inside it. Once a
  minute, only while it runs and never starting it, `colima ssh -- free -b`; the row `docker` in `resources.json` holds what a new
  container can still get (`free`, bytes). Under 500 MB it says it "would be tight", under 200 MB "would be danger" (also kept per
  minute in `health.jsonl` as `docker_free` and `docker_would`); the level does not count it yet. First values, from one full check.
- Refresh, in practice (`refresh.py`): once a minute it asks which grown sessions and services could be restarted now, and restarts
  nothing. Each verdict with its reasons is in `refresh.jsonl`; what the panel shows goes to `did.jsonl` once a day for each.
  `HUB_REFRESH=off` stops it looking (and with it the "who may sleep" lines below). The growth lines (450 MB a session, 600 MB a service) are first values from one evening.
- Who may sleep, in practice (RM-6 step 1): **nothing is put to sleep yet.** Each agent and team is "always on" or "sleeps when idle"
  (the default), set on its page ("When idle"); an agent's own setting wins over its team's. First values: Jarvis, the Brain librarian
  and team `agent-hub` are always on. The program sends what this machine holds against each member (turn, command, job, timer,
  typed words, question, a conversation that moved within an hour); the hub adds what only it knows (the setting, an unread message,
  an open question, a directive not yet answered, a card waiting for its verdict, a card worked on in the last 3 h) and keeps a line in `sleep_practice` on each
  change and every 10 minutes (7 days). The resource panel says who would sleep. With the hub out of reach no line is written.
- Asleep and awake (RM-6 steps 2, 3a): the supervisor closes one member to sleep only on command (off until
  `HUB_SLEEP_COMMAND_TEAMS` names the team; `curl -X POST -H "Authorization: Bearer $HUB_TOKEN"
  "$HUB_URL/v1/teams/<team>/members/<agent>/sleep"` by that team's lead, then `GET /v1/provision-runs/<id>` for the answer) and
  opens it again by itself. While a member sleeps no crash check restarts it and no ring reaches it. It is opened, two at a
  time, when a message or card gives a reason (docs/20-messaging-hub.md, "Asleep, and what wakes") or somebody presses Wake on
  the team page: the same conversation (`--resume`), Remote Control as it was, then the ring. Two failed starts are told to
  its lead and to Ayman, and it tries again after 5 minutes. Stop, Resume and a team Start or Stop end the sleep. Pausing the
  manager stops only putting to sleep. With the hub out of reach sleepers stay asleep: nothing can reach them anyway.

### The clean pass (`python -m scripts.resources_clean`)

Every 30 minutes, installed with the program above. **In practice it deletes nothing**: it writes what it would do to `did.jsonl`
(the panel's "What it did today") and why everything else stays to `clean-report.json`.

- Docker images no container was made from are **listed only**, in the report on every pass (a panel line only under 25 GB
  free), by tag, and which of them could go comes from a keep list their owner writes, named at install time
  (`RESOURCES_CLEAN_KEEP_IMAGES_FILE`, and the image names in `RESOURCES_CLEAN_IMAGE_NAMES`; tag = commit): lines
  `live <commit>`, `before <commit>`, `next <commit>`. With no file, a line that does not fit, no `live` or no `before`, or tags
  that do not match the list, none is removable; nor is an image newer than the file or younger than 24 hours. Volumes and build
  cache: Docker's totals are listed. Nothing of Docker is removed or pruned.
- rebuildable caches (`.venv` with `uv.lock`, `node_modules` with `package-lock.json`) of folders untouched for 24 h: only under
  25 GB free, the longest idle first. A member's own base folder is never touched.

Finished work folders and the trim of Docker's disk belong to the disk sweep alone (`scripts/disk_sweep.py`): merged, clean,
unused folders at 04:15, the trim then and hourly under 25 GB free. The console's Pause does not reach the sweep.

Every "freed" figure is what only that folder holds: APFS copies (uv's virtualenvs) share their blocks, so `du` says far more.
A cache that would free less than 200 MB is left. `--biggest` lists the ten biggest real holders and does nothing else.

**Switch one action on**, after its practice log was checked: BOTH Agent Hub leads run, from the deployed checkout,
`uv run --frozen python -m hub_teams.resources.control on caches` (`off caches` takes it back, either lead).
It holds only for the code that is running: each kind has a fingerprint of the files it uses (`control.FILES`), and after an
update that changed one, that kind is in practice again until both have switched it on anew. Who and when: `switches.json` and
`switches.jsonl` in the supervisor's folder. `RESOURCES_CLEAN_CACHES` at install time can only hold it
back (`off` skips it, `practice` keeps it in practice). A job installed before this may hold it in practice: run
`integrations/launchd/install-resources.sh --load` once from the deployed checkout (`status` and `switch` say when one is held).

**Refresh** (`on refresh`, both Agent Hub leads) starts a member again in its own conversation when its session has grown past
450 MB. It acts for a team only when that team's own lead ran `python -m hub_teams.resources.control join refresh` (`leave
refresh` ends it; an Agent Hub lead may end it too). Rules: `hub_teams/resources/renew.py`. Never a lead, Jarvis or the librarian.

**Pause** stops every action of the manager at once; the watching goes on. The button on the console's resource panel, or on the
host `uv run --frozen python -m hub_teams.resources.control pause` (`resume`, `status`). It is a local file (`pause.json`): it
survives a restart and works with the hub down; each action reads it right before it acts. A file that cannot be read means
paused. The console's button reaches the host within a few seconds (the supervisor fetches the order); the later of button
and command wins. A pause Ayman made (the button, or the command in a terminal that is no agent's) is lifted by Ayman only, the
same two ways; an agent may always pause, and may lift an agent's pause. Run one pass by hand, changing nothing: `uv run --frozen python -m scripts.resources_clean --practice`.
Not built yet: closing left-behind programs, and the shorter "an hour after shipping" rule (the program cannot see the cards).
