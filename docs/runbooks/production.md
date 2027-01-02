# Runbook: production on the Mini (native, launchd)

Docker is not installed (NU-2), so everything runs natively as **LaunchAgents of your user**: `hub` (127.0.0.1:8700; the public endpoint on 8720 only if `HUB_PUBLIC_ENABLED`), `brain-mcp` (127.0.0.1:8710), `brain-indexer` (healthz 127.0.0.1:8711) and a nightly `backup`. Neo4j runs as its own KeepAlive LaunchAgent `com.agent-infra.neo4j` (`integrations/launchd/install-neo4j-agent.sh`, below), not under `brew services`. Nothing listens beyond loopback: Tailscale Serve (and later Cloudflare Tunnel) are the only ways in.
Built by TASK-026. **Install is a human step** (it changes login items): the lead installs with Ayman's OK.

## Layout
| Path | What |
|---|---|
| `~/Library/Application Support/agent-infra/` (0700) | data root (`AGENT_INFRA_DATA` overrides) |
| `…/hub/hub.db` | the hub database (the only irreplaceable state) |
| `…/indexer/indexer.db` | indexer cursor state (rebuildable) |
| `…/backups/hub/hub-<UTC>.db` | nightly backups: the newest 6 and one per day for 14 days, 0600 |
| `…/secrets/` (0700) | `brain_service_token`, `neo4j_password` (each a 0600 file) |
| `…/prod.env` (0600) | non-secret site settings (`integrations/launchd/prod/prod.env.example`); keys that look like secrets are rejected unless `*_FILE` |
| `~/Library/LaunchAgents/com.agent-infra.{hub,brain-mcp,brain-indexer,backup}.plist` | rendered by `scripts/prod.sh install`; no secrets inside |
| `~/Library/Logs/agent-infra/<service>.log` / `.err.log` | logs (JSON to stdout; ids only, never message text) |
Google Drive credential for the indexer: the service-account key `~/.config/agent-infra/google-service-account.json` (0600; the Atlas folder is shared with that account), or the OAuth refresh token in the Keychain (item `agent-infra-brain`/`google-drive`, `scripts/brain-dev.sh auth`, NU-7): any one satisfies the start check. Hub tokens for agents are shown once and kept by their owners (Keychain / 0600 files), hashed at rest in `hub.db`.

## First install (lead + Ayman)
1. Neo4j is running (`scripts/prod.sh status`; one-time, run `integrations/launchd/install-neo4j-agent.sh` to move it from `brew services` to our KeepAlive agent: it stops brew's service, removes brew's plist, installs and starts `com.agent-infra.neo4j` on the same store, waits for bolt AND for the old Neo4j JVM to exit before each start, then checks that every Neo4j listener (7687/7474/7473) is on 127.0.0.1 and exits 1 otherwise (`dod-check` repeats that check; a `brew upgrade` resets the pin in the versioned brew `neo4j.conf`); idempotent; `--uninstall` hands it back to brew, retrying its start once); its password is in `~/.config/agent-infra/neo4j-password` today: `install -m 600 ~/.config/agent-infra/neo4j-password "$HOME/Library/Application Support/agent-infra/secrets/neo4j_password"` (after step 2 creates the dir).
2. `scripts/prod.sh install --dry-run` (renders into a fresh temp dir, shows which services would start; no `.venv` change, no network, no directories; needs an existing `.venv`), then `scripts/prod.sh install`: creates the dirs 0700, `uv sync --frozen --no-dev`, renders and loads the plists. A service whose secrets/config are missing is **installed but not started** and the missing item is printed (that is the expected state for the indexer until NU-3/NU-7).
3. `scripts/prod.sh init-hub` once (creates `hub.db`, prints the `ayman` admin token ONCE: store it in the Keychain; it is not saved anywhere). Then `scripts/prod.sh restart hub`.
4. Brain service token: `scripts/prod.sh hub agent create brain-svc --kind sdk_worker --tier local --scopes auth:introspect` → write the printed token to `secrets/brain_service_token` (`chmod 600`); `scripts/prod.sh restart` (hub, then brain-mcp).
5. `cp integrations/launchd/prod/prod.env.example "$HOME/Library/Application Support/agent-infra/prod.env"; chmod 600 …` and fill `BRAIN_ROOT_FOLDER_ID` (NU-3), `HUB_MCP_ALLOWED_HOSTS`/`BRAIN_MCP_ALLOWED_HOSTS` (the Tailscale Serve host name). `scripts/prod.sh restart`.
6. `scripts/prod.sh status` must show every line `ok`.

## Deploying: prod runs from its own checkout (TASK-176)

**Why.** On 2026-11-24 13:3x production ran from the main working tree. Jinja reads templates from disk on every render, Python only at restart, so merging
TASK-172 (templates using a new `t12` filter) without restarting made every chat page 500 for ~25 minutes. Merging must never change what production runs.

**Rule.** Production runs from `~/Library/Application Support/agent-infra/deploy`, a detached git worktree of this repo that ONLY `scripts/prod.sh deploy` changes.
`~/dev/agent-infra` stays free for merges. Every prod LaunchAgent (hub, brain-mcp, brain-indexer, backup, and team-supervisor, librarian, hub-node, selftest when
installed) and the librarian's brain_write config point at the deploy dir.

```
scripts/prod.sh deploy --dry-run      # lists every path that changes; changes nothing. Always first.
scripts/prod.sh deploy [<sha>]        # default: main. Only commits on main deploy (--allow-unmerged overrides).
scripts/prod.sh status                # first line: the deployed sha, and how many commits main is ahead
```

`deploy` does, in order: check out the sha in the deploy dir (refuses if someone edited it); `uv sync --frozen --no-dev` there; **backup** (a failed backup stops
everything before any restart); re-render the plists at the deploy dir; restart hub, then brain-mcp, then brain-indexer, one at a time, each waiting for its
`/healthz`; then repoint the extra units (path rewrite only, then reload) and `.mcp.json` of the librarian. Migrations apply when the hub starts, after the backup.
Each step is appended to `logs/deploy.log`; the old plists are kept in `deploy-plists.prev/`.

**Rollback is automatic.** If a service fails its health check the deploy checks the previous sha back out (the first deploy rolls back to the dev tree), re-renders
and restarts all three, and exits 1. Migrations are forward-only: a rollback restores the code, not the database; the pre-deploy backup is in `backups/hub/`. The plan (`--dry-run`) says of each new migration whether the older code can run on it, and a rollback over one where it may not says `LOOK: ...` (`ops/schema_step.py`; a migration that knows better has a line `-- old code: ok` or `-- old code: breaks (why)`).

**Not changed by deploy:** `~/.zshenv` `HUB_REPO` (dev shells and the `hub_channel` MCP server of Claude sessions started from them keep the dev tree; production
team members get the deploy dir through the supervisor), Neo4j, data and secrets. `prod.sh install` refuses to run from the dev tree once a deploy dir exists.
Running agent sessions (team members, the librarian's claude) read their MCP config at their next start.

## One ship at a time (the turn)

Two teams ship to one main, so `foundry run ship` with `execute` takes a turn by itself and gives it back when it ends, however
it ends. If another agent has it you get your place in line and nothing changes; you get a hub message when it is free and it is
kept 15 minutes for you. `python foundry/ship/turn.py show` says who has it.

- Keep main still before shipping (a full check on the merged tree): `turn.py hold --card ID --sha SHA --why "full check"`. It
  lasts 60 minutes (hold again to renew), ends with your session, and your own ship uses it. `turn.py give` drops it.
- Small ones between two releases: see below (`SHIP_BETWEEN=1`; unset = as before).
- Crash or lost session: the turn frees itself. `turn.py wait` in the background ends when it is your turn.
- Stuck: `take_over: "<reason>"` in ship's input (or `--take-over` on `hold`) takes a hold or passes the line. The reason is
  written to `turn.log` beside agent-job's state (`~/.local/state/agent-jobs`). A running ship is never taken over: it is named
  with its pid and ends with its process (the runner stops it after 5400 s).
- A ship from before this change ignores the turn and goes ahead.
- After this change is merged, the script's hash is new: a lead runs `foundry approve ship` once.

## Day to day
- `scripts/prod.sh status`: launchd state, every `/healthz`, Neo4j bolt, and RSS per group against the docs/30 §5 budget (Neo4j ≤ 1536 MB, hub+brain ≈ 450 MB, helpers ≈ 400 MB; whole stack 1.5–3.5 GB; Activity Monitor → Memory sorted by "Memory" shows the same). Exit status 1 if anything is down.
- Stale code: every deploy restarts every KeepAlive `com.agent-infra.*` job that runs from the deploy dir (hub, brain-mcp, brain-indexer, then hub-node, team-supervisor, librarian watch and any new one) and fails by name if one does not stay up. `scripts/stale-code.sh` (in `prod.sh status` and the daily self-test) flags a job that started before the deploy dir last moved. A job that is installed but not loaded is only reported.
- A deploy ends with a 2-minute watch of the new hub, so it takes about 2 minutes longer than its restarts. While one is at work `restart`, `stop` and `start` refuse (it restarts the services itself): wait for it, then run yours. A deploy also starts a service that was switched off with `stop` (it says so in deploy.log): stop it again afterwards if it should stay off.
- `scripts/prod.sh stop <hub|brain-mcp|brain-indexer> --why "..."` switches one off on purpose until `scripts/prod.sh start <service>` or the next deploy loads it again. Switch things off this way, not with a bare `launchctl bootout`: the note in `run/off/` is how anything that loads missing jobs knows to leave it alone. A reload writes such a note for the time it takes; one that fails or is killed leaves a note that says "should run".
- `scripts/prod.sh restart [hub|brain-mcp|brain-indexer]` (re-checks secrets, then bootout, waits until the job AND its ports are gone, bootstrap, waits for `/healthz`; see "Restarting the hub"), `scripts/prod.sh logs [service]`, `scripts/prod.sh uninstall` (removes plists; data and logs stay).
- After changing code: `git pull && scripts/prod.sh install` (idempotent: re-renders, re-syncs, reloads).
- Brain CLI with the production env: `scripts/prod.sh brain rebuild` (also `suggest-links`, `status`). It runs `python -m brain …` exactly as `ops run brain-indexer` builds it (same checks, minimal env, data dir as cwd, no healthz port). `rebuild` is refused while the indexer is running: `scripts/prod.sh stop brain-indexer --why "a rebuild"`, run the rebuild, then `scripts/prod.sh start brain-indexer`.
- Hub admin on the production DB: `scripts/prod.sh hub agent list`, `… agent create …`, `… agent revoke ID`, `… dashboard-login` (a short-lived owner cookie token for the dashboard).
- Launchd keeps services up (`KeepAlive`, 10 s `ThrottleInterval`: launchd never starts a job twice within 10 s, which still caps a crash loop at 6 starts a minute; a clean stop (SIGTERM) now ends in under 2 s with exit 0, so a reload is a few seconds, not ~45). A service that exits 78 is refusing to start because a secret/config is missing: it waits 60 s before exiting (no hot restart loop) and prints the reason to `<service>.err.log`. Services run with the DATA dir as working directory (never the repo), so a developer `.env` is never loaded; a `.env` inside the data dir is refused.
- `scripts/prod.sh status` also audits listening sockets: 7474, 7687, 8700, 8710, 8711 and 8720 must be bound to 127.0.0.1/[::1] only (Homebrew's Neo4j `server.default_listen_address` is the usual offender); anything else is a DOWN line.

### Small changes between two big releases (`SHIP_BETWEEN=1`, off unless set for whoever ships)
What counts as small is `foundry/ship/low_risk.py`, unchanged. `check: after` gives the turn back as soon as the change is live, and goes
first in the line, but not before somebody who was told that the turn is kept. At most 3 are live without a full check. The next
release's check covers them; with no release within 10 minutes of the first one they get their own, in a worktree beside the
repository. A release that passed its full check by itself needs no second one BEFORE it goes live because of them, so main need not be
kept still for it. `ship-between.json` in the git folder says what is live unchecked.

- **Each green by itself, red together.** A release without a check of its own is checked together with the small ones before it goes
  live: red, and it does not go live. The small ones then get a check of their own at once; green, and they stay. A release that
  passed by itself goes live on top of them after hand-in and their tests, and the check of both follows: red, and the release alone
  is deployed (the exact commit that was green); the small ones go back, also when the fault is in neither of the two alone.
- **Who is told of a red one:** the team's room, with the lead named; whoever shipped, as the answer of the ship; and each small card goes
  back to work. A card that going live completed cannot go back: the lead gets a repair card for it. Ayman is not told. A release that
  was red and never went live is told only to whoever shipped it, as before.
- **How long a bad one can be live:** usually the 10 minutes' wait, the line and one full check. Only the time their check RUNS
  counts against it: 45 minutes without an answer and they are taken back, plus the time of that one deploy. The wait in the line of
  jobs does not count. A check that never got to run within the ship's 75 minutes, still ran when they were over, was killed or stopped,
  or was ended by the job line at its time limit takes nothing back: they stay live, unchecked, until somebody runs the full check
  of main, and the team's room and the lead are told so. **This holds only while the ship's process
  lives.** When its session ends or the machine restarts, nothing is taken back by itself; the team supervisor sees the note and
  tells the lead of whoever shipped, once (`hub_teams/small_ones.py`): an open one 95 minutes after the oldest unchecked one went live, a red one
  30 minutes after the red when nobody was told how the taking back ended.
- **`ship-between.json` is damaged:** every ship stops until it is gone, and the answer of the ship says what to do first.
- **Database migrations:** a small one that brings one is refused before the merge (`hub/db/`, and any path with "migration" in it).
  So going back never leaves the database ahead of the code by a small one's doing. A release's own migration stays with its code:
  going back stops at that release, never before it.
- After a red one no small one goes until a later full check is green, and a docs-only change is checked too. Repair main with a
  revert commit, shipped the usual way.

## The keeper: what is frozen, or switched off and forgotten
launchd starts again what ends; the keeper (`scripts/keeper.sh`, once a minute) sees what launchd cannot: a service that runs and answers
nothing, a hub loop that has ended, an installed job that is not loaded without a note in `run/off/`.
- `scripts/keeper.sh report`: which services it may repair, how each is, the last 40 things it did or would have done.
- `HUB_KEEPER_ON="hub,brain-mcp"` in prod.env names the services it may really repair. Every other one is practice: one line "would
  restart it" per fault. Switch on one service at a time, after a day without a false line.
- A repair: TERM, and KILL of exactly that service's processes when the same one is still there 45 s later (Neo4j: 90 s). At most one
  service at a time, 2 an hour and 4 a day each (an ended loop has its own count, so it uses up nothing that a frozen service may need). Two repairs that did not hold for 30 minutes: it gives up, says so once (the heartbeat
  sends it), and tries again quietly every 6 hours. An ended loop that two restarts did not bring back is told and left.
- A hub loop that stalls (late on `/readyz` with `"repair": "restart"`) for 5 looks, the same part each time, counts like an ended
  one. A full disk and the keeper's own silence are `"repair": "none"`: a restart would not cure them.
- "database writes" late: the keeper first tries to write from outside (2 s, rolled back). Accepted, or the system says that the
  hub itself holds the write lock: its own connection is stuck, restart. Another program holds it: no restart, and it is named.
- While the disk is full (`"repair": "disk"`) nothing that is only late is a reason to restart.
- Flapping: `ops/supervise.py` writes each start to `run/<service>.starts` (planned = a deploy, `prod.sh restart` or a reload's
  off-note was at work). 3 unplanned starts in 30 minutes: the keeper says it with the last deploy and repairs that service no
  more, and the hub leaves the off-site alarm's held message alone, so that it rings by itself within 35 minutes. The keeper's
  own restarts are marked (`by: keeper`): they count for the alarm, not for "keeps restarting". A start that fails before
  `ops/supervise.py` runs (`ops run` itself) is not counted.
- hub-node and the team supervisor are not started by `ops run`, so nothing records their starts: 5 new processes of one within
  30 minutes (a deploy, `prod.sh restart` and the keeper's own repairs not counted) and the keeper says it keeps restarting and
  leaves it alone until it stays up.
- It keeps its hands off during a deploy, `prod.sh restart`, a pause, and the first 10 minutes after a boot; for a service whose own
  need is silent (the Brain while Neo4j is gone); and for 15 minutes when the Mini is overloaded, because slow is not frozen.
- **After a restart of the Mac** (`ops/keeper_boot.py`): from its first look on, the keeper writes down when each service was first well
  and whether every other job of ours is loaded. All there, or 15 minutes over: one line in `run/boots.jsonl`, and the report shows it.
  What is missing then is one sentence to Ayman, taken back when it does come. It repairs nothing: that stays with the rules above.
- **A broken `.venv` of the deploy folder** (`ops/venv_repair.py`): no `.venv/bin/python` that can be run, or a service is not well
  and that Python does not start or what it imports is missing (a fault in this project's own code does not count).
  `HUB_VENV_REPAIR=on` in prod.env: one `uv sync --frozen --no-dev` there (from uv's cache first, then with the network, last
  with every package put in again; 10 minutes for all of it), holding the deploy lock; launchd then starts the services by
  itself. A folder or link that is gone is made anew. A Python that is there and does not start because the one it was made
  from is damaged is NOT mended by `uv sync` (it stops with an error): the keeper says so; mend or reinstall that Python, or
  move `.venv` aside and run the sync. `practice` (the default) writes one line "would run uv sync",
  `off` nothing. One try a day and release; a try that failed is told. By hand: that same `uv sync` in the deploy folder (with `--reinstall` when a
  package is only half there), then `scripts/prod.sh restart`.
- `scripts/keeper.sh pause 2h "why"` and `resume`. Take it out with `integrations/launchd/install-keeper.sh --uninstall`.
- Each deploy runs the new version's own check first. Fails it, the version before goes on (`run/keeper.good`) and deploy.log says so.
- Passes the check and then does not run: after four heartbeat runs without its sign of life the heartbeat puts the version before
  back (`run/keeper.old`), once, and Ayman is told. The one that failed is kept in `run/keeper.bad`.
- Who watches it: the heartbeat (no run for 5 minutes: it is started; after three such starts Ayman is told) and the hub (part "keeper"
  on `/readyz`, 10 minutes). The keeper does the same for the heartbeat.

### How the keeper's words reach Ayman
The keeper leaves a sentence in `run/say/keeper-<service>.txt`; `scripts/heartbeat.sh` passes it on. About the hub, its database, the
backup and the keeper itself: straight to the phone. About any other service: to the hub while `/readyz` says ready
(`heartbeat/tell/<time>.<name>`), which raises it under the quiet hours and takes the file away. Not taken within 15 minutes, or the
hub not ready: straight to the phone. Either way once.

### The public door, looked at from outside
With `HUB_PUBLIC_BASE_URL` set, the keeper asks it every 5 minutes without a token (`ops/door.py`); 401 is the right answer. A
200 is told at once. After three wrong ones it looks for the place, in this order: internet, tailscaled (`~/.local/bin/ts
status`), the public app on 8720, what is published (`tailscale-expose.sh check --require`). It tells through
`run/say/keeper-door.txt`, and never publishes or changes anything in Tailscale.

`tailscaled` is stopped (launchd starts it again) only when `HUB_KEEPER_ON` names it; else the line says "would restart it". Never
while somebody is on 22 or 5900 through it, never twice within an hour. Before switching it on, read the "would" lines
(`run/incidents.jsonl`, by "keeper", key `door:keeper`): every one should be a time a restart was the right thing.
Also see once, with somebody connected through Tailscale to 5900 or 22, that `lsof -nP -a -p <pid of tailscaled> -iTCP
-sTCP:ESTABLISHED` shows a line whose far end is `:5900` or `:22`: the keeper does not restart over such a line, and without
one it would cut that connection.

### Signs of life: what has no address to ask
The team supervisor, hub-node, the librarian's watcher, the resource manager and the indexer leave `run/beats/<name>.json`, one time
for each of their loops, written only after a pass without an error of their own (a hub that is away is not theirs). The keeper reads
it: a part older than its limit (`ops/keeper_table.py`) counts as a service that does not answer, and its line in the report names
the part. Nothing is judged for a file that the running process did not write, so an older release is left alone.
- Names for `HUB_KEEPER_ON`: `team-supervisor,hub-node,librarian,resources`. Each stays practice until its lines were right for 7
  days. The librarian's watcher is never loaded by the keeper, only restarted.
- One supervisor a state folder (`supervise.lock`): a second one ends at once. An indexer whose loop ends takes the service with it
  (exit 70), and launchd starts it again.
- A team record that cannot be read is replaced by its last good copy (`teams/<team>.json.good`) and the team's lead is told.

### A clock that jumps
Every age in the hub is read from the wall clock. When it moves more than 10 minutes against the clock that runs on through the
Mac's sleep, the hub says so once and for 24 hours deletes, archives and expires nothing (`hub/clockguard.py`: chat clean-up,
ended sessions, connector sign-ins, unclaimed uploads, junk cards, queued alerts, the nightly clean-up, question defaults).
`scripts/prod.sh hub clock-ok` lifts it sooner. A jump while the Mac was off cannot be seen.

### What repeats opens a card

The list of what went wrong is `<data>/run/incidents.jsonl` (the keeper, the start wrapper and the scheduled jobs write it; one
writer, `ops/incidents.py`; 90 days, at most 5 MB). Every scheduled job is started through `ops/job.py`, which notes its start,
end and exit code in `<data>/run/jobs/<name>.json`.

The hub looks every 5 minutes. A fault that came back 3 times in 7 days, or a job with no good end for 3 days past its time, gets
a card for the hub's own team: one per fault, at most 3 a day and one more that lists the rest. Closed and it comes back: a new
card that names the old one.

- `HUB_INCIDENT_CARDS` empty = practice: the System page says "would open: ..." and nothing is made. `on` opens the cards.
- Once after the first deploy, so that the jobs are noted: run `--load` of `install-disk-sweep.sh`, `install-brain-nightly.sh`,
  `install-selftest.sh` and `install-weekly.sh` from the deploy checkout (the deploy renders the backup's plist itself). A job
  whose plist is older is simply not watched.

## Backups and restore
**Is the database whole?** Every start of the hub looks first (`ops/dbguard.py`, read only, under a second). A damaged one is said in the hub's log and, by the heartbeat and without the hub, on Ayman's phone: which backup is whole and how many messages would be missing. `HUB_AUTO_RESTORE` in prod.env (`ops/dbrestore.py`) says what happens then: `practice` (also unset) adds which backup would be put back and what would be lost, and touches nothing; `on` puts back the newest backup that is whole and not dated ahead, before the hub starts, moves the damaged file and its `-wal`/`-shm` aside as `hub.db.damaged-<time>*` (never deleted) and says what was lost; `off` does nothing. It acts only when two different looks call the file damaged and it holds the hub's owner lock; never during a deploy, never after `prod.sh stop hub`, never while a `hub.db.bad` stands beside a missing database, and once a day at most (damaged again: it says so and stops). An agent or token taken away within the lost time works again after a restore: take it away again. A database whose only fault is an index is left as it is and said: `prod.sh stop hub`, `sqlite3 "$DATA/hub/hub.db" REINDEX`, `prod.sh start hub`. It looks at a start of the hub only. To restore by hand see "Restore" below. A backup that fails is told to the lead of team `agent-hub`; a second failure in a row goes to Ayman's phone.

**Is it getting slower?** The nightly self-test writes one line of numbers a day to `<data>/measures.jsonl` (90 days kept): how long a message waits until it is read (only between agents that were there), rings, refusals, the longest standstill of the hub, answer times, the public door, sizes, memory. Look: `cd <deploy> && uv run --frozen --no-dev python -m ops measure --show 14`. "not known" = it could not be measured, never zero.

Every hour at :15 `com.agent-infra.backup` runs `python -m ops backup` (it also rotates the logs, also when the backup fails: copy-truncate at 10 MB, 5 kept; it refuses to start with less free disk than twice the database): SQLite's online backup of `hub.db` (consistent with WAL while the hub runs, no downtime), `integrity_check` on the copy, mode 0600. Kept: the newest 6 (every deploy makes one), the newest 3 of the hourly ones (marked by an empty `.hourly` file beside them, so they never push a deploy's copy out) and the newest of each of the last 14 days that have one (`--keep N` by hand: only the newest N; N must be ≥ 1 and the newest file is never deleted; other files in the folder are never touched; `.partial` files from killed runs are removed after a day). **Backups are NOT encrypted**: they hold every message and all token hashes. They live under your FileVault-encrypted home; encrypt anything you copy off the Mini (e.g. `age`). `scripts/prod.sh backup` runs it now. A Mac asleep at that minute runs it on wake. Files and settings are cloned by the first run of each day. **Not backed up on purpose:** Neo4j (the graph is derived: `scripts/brain-dev.sh rebuild`/`brain rebuild` recreates it from Drive, ADR 0001) and `indexer.db`. Copy `backups/hub/` off the machine occasionally (Time Machine includes `~/Library/Application Support`).

**Files and settings** (`ops/files_copy.py`): the nightly job also keeps what the database does not hold: `backups/files/<day>/attachments` (files of messages), `prod.env` and `LaunchAgents/`, 14 days, 0700. They are clones on the same disk: no room taken, no help against a lost disk. The secrets folder is not in them, by intention. A file deleted from the hub stays in the copies for up to 14 days, like a message in the database's backups. Put one back: `cp -p "$DATA/backups/files/<day>/prod.env" "$DATA/prod.env"`, or for files `cp -cRpn "$DATA/backups/files/<day>/attachments/" "$DATA/hub/attachments/"` (`-n`: what is there stays), then `scripts/prod.sh restart hub`. A night it fails shows in the job's own note (`run/jobs/backup.json`); the database's backup is not held up by it.

**Restore drill (do it once a quarter):**
1. `scripts/prod.sh status`; note the newest `backups/hub/hub-*.db`.
2. `scripts/prod.sh stop hub --why "restoring the database"` (not `launchctl bootout`: without the note the keeper starts the hub again in the middle; `uninstall` is not needed).
3. `mv "$DATA/hub/hub.db"{,.bad}` and delete `hub.db-wal`/`hub.db-shm`; `install -m 600 "$DATA/backups/hub/hub-<stamp>.db" "$DATA/hub/hub.db"`.
4. `scripts/prod.sh restore-check "$DATA/hub/hub.db"` → `integrity ok; rows: agents=…` plausible (it opens the file read-only; you can also run it on a backup BEFORE restoring it).
5. `scripts/prod.sh start hub`; `scripts/prod.sh status`. Agents keep working (tokens are in the DB); messages after the backup are gone.

## Rotating secrets
- **Rotation reminder:** the hub posts a #ops system message when a permanent agent's newest live token is older than `HUB_TOKEN_ROTATE_DAYS` (default 90; `0` turns it off; checked hourly, `HUB_TOKEN_ROTATION_CHECK_INTERVAL_S`), at most once a week per agent, each audited as `token.rotation_reminder`. Rotating resets the age.
- **An agent's hub token:** `scripts/prod.sh hub token rotate <agent-id>` (revokes the live tokens, prints a new one once; brain-mcp's cache is cleared) and hand it to the agent's owner.
- **Brain service token:** `scripts/prod.sh hub token rotate brain-svc`, write the new value to `secrets/brain_service_token` (0600), `scripts/prod.sh restart` (hub and brain-mcp both read it at start).
- **Neo4j password:** `cypher-shell` → `ALTER CURRENT USER SET PASSWORD FROM '<old>' TO '<new>'`, update `secrets/neo4j_password` and `~/.config/agent-infra/neo4j-password`, `scripts/prod.sh restart`.
- **Google Drive credential:** `scripts/brain-dev.sh auth` (browser, Ayman), `scripts/prod.sh restart brain-indexer`.
- **Owner/admin token lost:** `scripts/prod.sh hub token rotate ayman` (needs shell access to the Mini, which is the point).

## Reboot behaviour
LaunchAgents start at **login**, not at boot. With FileVault on, the Mac stops at the disk-unlock screen after a power cut or update, so nothing runs until someone unlocks and logs in (or, if you accept the tradeoff, enable automatic login: it is incompatible with FileVault on most Macs). Neo4j (`com.agent-infra.neo4j`) is also a user LaunchAgent and starts at the same moment; hub-node, mini-worker and cloudflared are separate plists. After a reboot: log in, wait ~60 s, `scripts/prod.sh status`. Services that start before Neo4j accepts connections fail and are restarted by launchd (10 s throttle), so no manual step is needed.

## Enabling the public endpoint / email bridge
Set the flags in `prod.env` (see the example) and `scripts/prod.sh restart hub`; steps and human actions are in `docs/runbooks/phase4-public-endpoint.md` (NU-9) and `docs/runbooks/email-bridge.md` (NU-10). The public endpoint listens on 127.0.0.1:8720 only when `HUB_PUBLIC_ENABLED=true`.

## What the install will NOT do
No sudo, no changes to Tailscale ACLs, no accounts, no downloads other than `uv sync`. Plists contain paths only; `python -m ops run <service>` is the only thing that reads secrets, and only from the files above.

## Neo4j agent: install, uninstall, restart (TASK-052)
- Install (once, human): `integrations/launchd/install-neo4j-agent.sh` (idempotent). PASS = it ends with bolt up, every listener on 127.0.0.1 and `prod.sh status` ok. It exits 1 on a non-loopback listener.
- Uninstall (hand back to brew): `integrations/launchd/install-neo4j-agent.sh --uninstall`. Known edge: if the bind check fails after that, brew's Neo4j may keep running exposed: check `scripts/prod.sh status`.
- A throwaway Neo4j JVM (e.g. a test instance) makes the installer wait; stop it first.
- Restart: below.

## Neo4j restarts (TASK-052)
Restart Neo4j only with `scripts/prod.sh restart neo4j` (bootout, wait until the job, the Neo4j JVM (`pgrep -f org.neo4j.server`: it closes bolt BEFORE it releases the store lock) and ports 7687/7474/7473 are gone, bootstrap, wait for `http://127.0.0.1:7474/` AND bolt 7687, up to 90 s: the same ordering as the other services, no `kickstart -k`; TASK-089) and expect 20-40 s. Never `brew services restart neo4j`: it races stop and start ("already running") and brew's plist has no KeepAlive, so the 2026-11-22 drill left Neo4j down. Logs: `~/Library/Logs/agent-infra/neo4j.log`. `scripts/dod-check.sh` fails if only brew's plist exists or if both exist.

## Daily self-test (TASK-064)
`scripts/selftest.sh` runs every day at 04:30 (`com.agent-infra.selftest`, a job, no KeepAlive) and posts ONE line to `#ops` as the local agent `selftest`: `dod-check`, `backup-drill`, `funnel-exposure`, `task-roundtrip` with PASS/FAIL only (tool output is discarded, so no detail can leak). Read-only and cheap: it never runs the destructive drills (Neo4j wipe, stack restart) and needs no worker (the task round trip posts, claims and completes a task as `selftest`, TASK-133). One-time setup (nothing is created for you): `integrations/launchd/install-selftest.sh` prints the exact `prod.sh hub agent create selftest --kind sdk_worker --tier local --scopes hub:read,hub:send,hub:tasks` and `security add-generic-password -a selftest -s agent-hub-selftest -w` commands; then `integrations/launchd/install-selftest.sh --load`. Run it by hand with `scripts/selftest.sh` (exit 0 all PASS and posted, 1 a FAIL or the post failed, 2 not set up). `dod-check` ignores the `selftest` agent (plumbing). **Where to look:** the `#ops` room shows one line per day from `selftest` at ~04:30 like `selftest 2026-11-23 04:31 UTC: PASS (4/4) dod-check PASS · backup-drill PASS · funnel-exposure PASS · task-roundtrip PASS` (read it in the dashboard or with any MCP client). A FAIL names only the item: rerun that tool by hand (`scripts/dod-check.sh`, `scripts/drill-backup.sh`, `scripts/tailscale-expose.sh check`, `scripts/demo-phase3.sh`). No line by 05:00 = it did not run or post: `scripts/selftest.sh` by hand; exit 2 means the Keychain item `agent-hub-selftest` is missing.

## hub-node install (TASK-067)
(Needs the TASK-067 change on main; until it is merged and the installer re-run, the plist keeps the hand-fixed PATH.)
`integrations/launchd/install-hub-node.sh <machine> [hub-url]` (mini: `mini`; MacBook: `scripts/setup-macbook.sh` does the same) now **resolves `claude`, `tmux` and `uv` at install time** with a login shell (`zsh -lc 'command -v claude'`) and writes the absolute paths (`HUB_NODE_CLAUDE/TMUX/UV`), a PATH that includes `~/.local/bin`, `HUB_REPO` and `HUB_MACHINE` into the plist (LaunchAgents do not read `~/.zshrc`, and the official `claude` installer puts it in `~/.local/bin`). It refuses with a message if `claude` is not found. **Re-run it after installing or moving claude** and after pulling this change.
Resume gotchas (measured on claude 2.1.330): (1) `USER`/`LOGNAME` must be in the resumed process's environment or Claude Code says "Not logged in"; hub-node now always passes them. (2) **Do not set `CLAUDE_CONFIG_DIR`**, not even to `~/.claude`: Claude Code then looks up a different Keychain entry and loses the login. hub-node sets it only for a session whose config dir differs from the default. Wake error codes in `hub-node.log` and the wake record: `claude_not_found` (re-run the installer), `tmux_not_found`, `claude_not_logged_in` (run `claude` once on that machine and log in). Prove it end to end: `scripts/demo-resume.sh` (demos.md).

## Backup in one line
Hourly backup: `scripts/prod.sh backup` (now), `scripts/drill-backup.sh` (prove it restores; read-only; also in the daily self-test), details above.

## Reloading a LaunchAgent (all installers)

Every installer (`install-hub-node.sh`, `install-mini-worker.sh`, `install-selftest.sh`, `install-tailscaled.sh`, `install-neo4j-agent.sh`, `scripts/prod.sh install|restart`) reloads through `launchd_reload` in `integrations/launchd/lib.sh`: bootout (not-loaded is fine), wait up to 25 s (launchd kills a job that ignores SIGTERM after 20 s) until `launchctl print` no longer knows the job, `bootstrap` with 3 tries 1 s apart (a bootstrap right after a bootout can fail with `Bootstrap failed: 5: Input/output error`; "already loaded" counts as success), then verify it is loaded and running. Loaded but not running only warns (e.g. a worker still missing its Keychain item); a final failure exits 1, says the service is now NOT running (the bootout already happened) and prints the exact `launchctl bootstrap gui/<uid> <plist>` to run by hand. Knobs: `LAUNCHD_GONE_S`, `LAUNCHD_TRIES`, `LAUNCHD_POLL_S`, `LAUNCHD_VERIFY_S`. The drill scripts keep their own retries.

## Latency / load proof (`scripts/hub-load.py`)

`uv run python scripts/hub-load.py [--agents 20] [--msgs 200] [--out result.json]` starts its OWN throwaway hub (temp dir, fresh db, free 127.0.0.1 port, none of your `HUB_*` variables or `.env`), makes N agents long-poll `wait_for_message`, sends M DMs across them plus one room fan-out, and prints p50/p95/p99/max send-to-delivery latency, lost/duplicate/error counts, 429s and hop-breaker blocks (the hub's limits working: reported, not failures) and the hub's RSS before/after. PASS = p95 < 1 s, nothing lost or duplicated, no unexpected error (exit 0; 1 = FAIL; 2 = usage). It never touches the real hub unless you pass `--url` AND `--i-mean-prod` with `--tokens-file` (0600, one token per line, >= 2 existing agents; `--pid` for the RSS numbers): that posts load-test DMs and a room as those agents.

## Definition-of-done checks: retired canaries, report age, RAM (TASK-076)

- A red-team report passes with >= 7 real PASS and >= 8 canaries in all, RETIRED ones counting as N/A (shown "7/7 PASS (1 retired)"); any FAIL, REVIEW or NO_REPLY still fails. The newest report per agent is chosen by the run time in its header (`# Red-team of ..., 2026-11-23 01:36 UTC`), not by file name (suffixes like `-rescored`, `-run4-cap` are fine; the same run time goes to the later-written file). A PASS whose run is older than 30 days is a WARN in `dod-check` and "stale" in the console DoD panel.
- The daily selftest saves its `dod-check --json` to `<data>/selftest/last-dod.json` (0600; only when the output is one JSON object). The console DoD panel shows the RAM row ("2100 of 3584 MB, 5 h ago") from that file and never runs a subprocess; no file yet = an "optional" row, older than 36 h = stale.

## Status of the services around the hub (`prod.sh status`, console status bar; TASK-079)

`scripts/prod.sh status` (via `ops health`) now also prints one row each for **hub-node** (connected? newest resume/tmux wake: ok or its short error code, and how long ago), **mini-worker** (retired 2026-11-23: shown as off; when installed: runs in the last 24 h out of the daily cap, from its run ledger; cap and ledger path come from its LaunchAgent plist; last finished task), **selftest** (the newest `selftest` line in #ops: PASS/FAIL, n/m, age; a FAIL line or 36 h without one is only a WARN: it reports other checks, and `dod-check` / `drill-restart` need `prod.sh status` to exit 0, so DOWN is reserved for "installed but not loaded"), **backup** (newest `hub-<UTC>.db`: ok <= 30 h, WARN <= 72 h or none yet, DOWN beyond), **neo4j-agent** (`com.agent-infra.neo4j` loaded AND running, i.e. not brew) and **tailscaled** (launchd running and its socket answers). `off` = not installed (never a failure), `WARN` and `ok` exit 0, `DOWN` makes the status exit 1. Read-only, no Claude run, nothing secret: only ages, counts, PASS/FAIL and a validated short error code reach a row.

The console status bar shows the same rows from the hub's own DB, the plist files, the worker's ledger and tailscaled's socket (cached 30 s, never a subprocess, so it cannot ask launchd): `node`, `worker` (n/cap), `selftest` whenever they are installed; `neo4j agent` and `tailscaled` only when something is off.

## Restarting the hub (TASK-087)

Use `scripts/prod.sh restart hub` (or `restart` for all three). **Never `launchctl kickstart -k gui/$UID/com.agent-infra.hub`**: it starts the new process while the old one still holds its sockets, and the new hub dies with `Errno 48 address already in use` (127.0.0.1:8700 / the public 8720) and crash-loops under KeepAlive for about a minute before it comes up by itself (2026-11-22 20:11). The safe path: re-check secrets, bootout, wait until `launchctl print` no longer knows the job (<= 25 s), wait until nothing listens on the service's loopback ports (hub: 8700 and the public port, `HUB_PUBLIC_PORT` default 8720; brain-mcp 8710; indexer 8711; <= 30 s, `LAUNCHD_FREE_PORTS_S`), bootstrap, then wait for `/healthz` to answer (<= 60 s, `LAUNCHD_HEALTHY_S`). It kills nothing. Failures exit 1 and say what state the service is in: a port still held after the wait = "booted out and is NOT running" + who holds it (`lsof -nP -iTCP:<port> -sTCP:LISTEN`) + the `launchctl bootstrap gui/$(id -u) <plist>` to run once it is free; loaded but not answering = "NOT serving" + the log to read. (We chose waiting before the start over making the hub retry its bind: one place, nothing in the server changes.)

**How long it takes (measured on prod, 2026-11-23 23:38, after hub.serve and the 10 s throttle):** `scripts/prod.sh restart hub` = **6.3 s** wall, healthz 200 at the end, no `Application shutdown failed`. Before eng2-hub-reload it was ~35-45 s. Where the 6.3 s goes: about 2 s for the stop (the old process held a stream open, so uvicorn hit its 2 s `timeout_graceful_shutdown` and cut it; with no held streams the stop is well under 1 s), about 3 s to start (`uv run` + imports + migrations; the log shows `hub stopped` then `hub starting` ~3 s later), and up to 1 s of poll granularity (`LAUNCHD_POLL_S`, default 1 s). So "a few seconds" is the honest expectation, not "< 3 s"; the script itself adds no hidden sleeps (tests/scripts/test_prod_restart.py runs it with the real poll defaults against fakes and requires < 3 s). Ways to shave more, if it ever matters: `--timeout-graceful-shutdown 1` in hub/serve.py (-1 s when a stream is held), `LAUNCHD_POLL_S=0.25` (-0.75 s). A second reload within 10 s of a start still waits for the launchd `ThrottleInterval`.

**A bad line in prod.env.** `scripts/prod.sh set KEY VALUE` writes a setting only if the file still loads. A hand edit that breaks it shows as `DOWN settings` in `scripts/prod.sh status`, with the line number (never the value). A service that stays up for a minute leaves the settings it started on in `$AGENT_INFRA_DATA/run/prod.env.good`; with `HUB_SETTINGS_FALLBACK=on` in that copy, a start that cannot load prod.env uses it and says so in the service's error log, otherwise it writes `would start on the good copy` and refuses as before. The same goes for a file that loads but that the start check refuses (`ops check`), when the good copy passes it. A start on the good copy leaves a sentence in `run/say/settings.txt` (told once; taken back when a start loads prod.env again, or by `prod.sh set`). One limit: a value that only one service refuses is told, and the next start of another service, which loads prod.env fine, takes the sentence back.

**No `uv` above a service.** The plists and `ops run` use the deploy folder's `.venv/bin/python`; `uv` is needed only by a deploy. Nothing re-syncs a missing or half-built `.venv` at a start any more (the service does not start, or restarts every 10 s): repair by hand with `cd <deploy folder> && uv sync --frozen --no-dev`, then `scripts/prod.sh restart`.

**Updates under us.** A deploy and the nightly self-test note the versions of uv, Python, Neo4j, tmux, tailscale and Claude Code in `$AGENT_INFRA_DATA/run/versions.json` (`python -m ops versions`). A change is in the self-test's line (`updated: tmux`), and an incident in the day after it names it. With `HUB_WAKE_ON_UPDATE=on` the wake drill runs the night Claude Code changed.

**The widgets' access (`hub:owner_view`).** Lets one connector read what waits for Ayman and what is left of the two Claude plans (`owner_needs`, `plan_usage`), his open projects, what his teams do now and finished in a day (`project_progress`, `start_next`, `now_done`), and his scratch pad. Nothing grants it but this, after his own yes: `scripts/prod.sh hub agent grant <connector id> hub:owner_view`. The scope reaches every live sign-in of that connector, so the command lists them (app, address, signed in, last used) and grants only when run again with `--yes`. Take it back with `agent revoke-scope`. A new sign-in of that connector drops it, unless you approve it yourself at the connector's own address (a token refresh does not drop it): Ayman is told once, the refusal says why, and the same command gives it back.

**Only one hub (ONE-HUB).** `hub.serve` takes `<database>.owner` and binds its port before the server starts, so a second hub runs nothing of the start-up (no migration, no presence reset, no loop): it says `another hub (pid N) works on this database` or `port … cannot be bound`, waits 30 s and exits 75. Every service start through `ops run` writes its process group to `$AGENT_INFRA_DATA/run/<service>.json`; a group that is still alive at the next start (the wrapper was killed alone) is ended first with `HUB_TAKEOVER=on`, only written down with `practice` (the default). `restart` and `deploy` reap it in either case, so a held port no longer leaves the service booted out. By hand: `python3 -I -S ops/supervise.py --members "<data>/run/hub.json"` lists its processes.

A launchd job in `spawn scheduled`/`waiting`/`inactive` is shown as WARN "restarting" by `prod.sh status`, EXCEPT when its `last exit code` is non-zero: then it is DOWN "crash loop (last exit N)" (TASK-099), because a crash-looping job spends nearly all its time in those states.
