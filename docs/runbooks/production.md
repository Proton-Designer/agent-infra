# Runbook: production on the Mini (native, launchd)

Docker is not installed (NU-2), so everything runs natively as **LaunchAgents of your user**: `hub` (127.0.0.1:8700; the public endpoint on 8720 only if `HUB_PUBLIC_ENABLED`), `brain-mcp` (127.0.0.1:8710), `brain-indexer` (healthz 127.0.0.1:8711) and a nightly `backup`. Neo4j runs as its own KeepAlive LaunchAgent `com.agent-infra.neo4j` (`integrations/launchd/install-neo4j-agent.sh`, below), not under `brew services`. Nothing listens beyond loopback: Tailscale Serve (and later Cloudflare Tunnel) are the only ways in.
Built by TASK-026. **Install is a human step** (it changes login items): the lead installs with Ayman's OK.

## Layout
| Path | What |
|---|---|
| `~/Library/Application Support/agent-infra/` (0700) | data root (`AGENT_INFRA_DATA` overrides) |
| `…/hub/hub.db` | the hub database (the only irreplaceable state) |
| `…/indexer/indexer.db` | indexer cursor state (rebuildable) |
| `…/backups/hub/hub-<UTC>.db` | nightly backups, 14 kept, 0600 |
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

## Day to day
- `scripts/prod.sh status`: launchd state, every `/healthz`, Neo4j bolt, and RSS per group against the docs/30 §5 budget (Neo4j ≤ 1536 MB, hub+brain ≈ 450 MB, helpers ≈ 400 MB; whole stack 1.5–3.5 GB; Activity Monitor → Memory sorted by "Memory" shows the same). Exit status 1 if anything is down.
- `scripts/prod.sh restart [hub|brain-mcp|brain-indexer]` (kickstart; re-checks secrets first), `scripts/prod.sh logs [service]`, `scripts/prod.sh uninstall` (removes plists; data and logs stay).
- After changing code: `git pull && scripts/prod.sh install` (idempotent: re-renders, re-syncs, reloads).
- Brain CLI with the production env: `scripts/prod.sh brain rebuild` (also `suggest-links`, `status`). It runs `python -m brain …` exactly as `ops run brain-indexer` builds it (same checks, minimal env, data dir as cwd, no healthz port). `rebuild` is refused while the indexer is running: `launchctl bootout gui/$(id -u)/com.agent-infra.brain-indexer`, run the rebuild, then `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.agent-infra.brain-indexer.plist`.
- Hub admin on the production DB: `scripts/prod.sh hub agent list`, `… agent create …`, `… agent revoke ID`, `… dashboard-login` (a short-lived owner cookie token for the dashboard).
- Launchd keeps services up (`KeepAlive`, 30 s `ThrottleInterval`). A service that exits 78 is refusing to start because a secret/config is missing: it waits 60 s before exiting (no hot restart loop) and prints the reason to `<service>.err.log`. Services run with the DATA dir as working directory (never the repo), so a developer `.env` is never loaded; a `.env` inside the data dir is refused.
- `scripts/prod.sh status` also audits listening sockets: 7474, 7687, 8700, 8710, 8711 and 8720 must be bound to 127.0.0.1/[::1] only (Homebrew's Neo4j `server.default_listen_address` is the usual offender); anything else is a DOWN line.

## Backups and restore
Nightly 03:15 `com.agent-infra.backup` runs `python -m ops backup` (it also rotates the logs: copy-truncate at 10 MB, 5 kept): SQLite's online backup of `hub.db` (consistent with WAL while the hub runs, no downtime), `integrity_check` on the copy, mode 0600, newest 14 kept (`--keep` must be ≥ 1 and the newest file is never deleted; other files in the folder are never touched; `.partial` files from killed runs are removed after a day). **Backups are NOT encrypted**: they hold every message and all token hashes. They live under your FileVault-encrypted home; encrypt anything you copy off the Mini (e.g. `age`). `scripts/prod.sh backup` runs it now. A Mac asleep at 03:15 runs it on wake. **Not backed up on purpose:** Neo4j (the graph is derived: `scripts/brain-dev.sh rebuild`/`brain rebuild` recreates it from Drive, ADR 0001) and `indexer.db`. Copy `backups/hub/` off the machine occasionally (Time Machine includes `~/Library/Application Support`).
**Restore drill (do it once a quarter):**
1. `scripts/prod.sh status`; note the newest `backups/hub/hub-*.db`.
2. `launchctl bootout gui/$(id -u)/com.agent-infra.hub` (stop the hub; `uninstall` is not needed).
3. `mv "$DATA/hub/hub.db"{,.bad}` and delete `hub.db-wal`/`hub.db-shm`; `install -m 600 "$DATA/backups/hub/hub-<stamp>.db" "$DATA/hub/hub.db"`.
4. `scripts/prod.sh restore-check "$DATA/hub/hub.db"` → `integrity ok; rows: agents=…` plausible (it opens the file read-only; you can also run it on a backup BEFORE restoring it).
5. `scripts/prod.sh restart hub`; `scripts/prod.sh status`. Agents keep working (tokens are in the DB); messages after the backup are gone.

## Rotating secrets
- **Rotation reminder:** the hub posts a #ops system message when a permanent agent's newest live token is older than `HUB_TOKEN_ROTATE_DAYS` (default 90; `0` turns it off; checked hourly, `HUB_TOKEN_ROTATION_CHECK_INTERVAL_S`), at most once a week per agent, each audited as `token.rotation_reminder`. Rotating resets the age.
- **An agent's hub token:** `scripts/prod.sh hub token rotate <agent-id>` (revokes the live tokens, prints a new one once; brain-mcp's cache is cleared) and hand it to the agent's owner.
- **Brain service token:** `scripts/prod.sh hub token rotate brain-svc`, write the new value to `secrets/brain_service_token` (0600), `scripts/prod.sh restart` (hub and brain-mcp both read it at start).
- **Neo4j password:** `cypher-shell` → `ALTER CURRENT USER SET PASSWORD FROM '<old>' TO '<new>'`, update `secrets/neo4j_password` and `~/.config/agent-infra/neo4j-password`, `scripts/prod.sh restart`.
- **Google Drive credential:** `scripts/brain-dev.sh auth` (browser, Ayman), `scripts/prod.sh restart brain-indexer`.
- **Owner/admin token lost:** `scripts/prod.sh hub token rotate ayman` (needs shell access to the Mini, which is the point).

## Reboot behaviour
LaunchAgents start at **login**, not at boot. With FileVault on, the Mac stops at the disk-unlock screen after a power cut or update, so nothing runs until someone unlocks and logs in (or, if you accept the tradeoff, enable automatic login: it is incompatible with FileVault on most Macs). Neo4j (`com.agent-infra.neo4j`) is also a user LaunchAgent and starts at the same moment; hub-node, mini-worker and cloudflared are separate plists. After a reboot: log in, wait ~60 s, `scripts/prod.sh status`. Services that start before Neo4j accepts connections fail and are restarted by launchd (30 s throttle), so no manual step is needed.

## Enabling the public endpoint / email bridge
Set the flags in `prod.env` (see the example) and `scripts/prod.sh restart hub`; steps and human actions are in `docs/runbooks/phase4-public-endpoint.md` (NU-9) and `docs/runbooks/email-bridge.md` (NU-10). The public endpoint listens on 127.0.0.1:8720 only when `HUB_PUBLIC_ENABLED=true`.

## What the install will NOT do
No sudo, no changes to Tailscale ACLs, no accounts, no downloads other than `uv sync`. Plists contain paths only; `python -m ops run <service>` is the only thing that reads secrets, and only from the files above.

## Neo4j restarts (TASK-052)
Restart Neo4j only with `scripts/prod.sh restart neo4j` (= `launchctl kickstart -k gui/$UID/com.agent-infra.neo4j`, atomic) and give bolt 20-40 s. Never `brew services restart neo4j`: it races stop and start ("already running") and brew's plist has no KeepAlive, so the 2026-11-22 drill left Neo4j down. Logs: `~/Library/Logs/agent-infra/neo4j.log`. `scripts/dod-check.sh` fails if only brew's plist exists or if both exist.

## Daily self-test (TASK-064)
`scripts/selftest.sh` runs every day at 04:30 (`com.agent-infra.selftest`, a job, no KeepAlive) and posts ONE line to `#ops` as the local agent `selftest`: `dod-check`, `backup-drill`, `funnel-exposure`, `phase3-demo` with PASS/FAIL only (tool output is discarded, so no detail can leak). Read-only and cheap: it never runs the destructive drills (Neo4j wipe, stack restart) and spends ONE mini-worker run. One-time setup (nothing is created for you): `integrations/launchd/install-selftest.sh` prints the exact `prod.sh hub agent create selftest --kind sdk_worker --tier local --scopes hub:read,hub:send,hub:tasks` and `security add-generic-password -a selftest -s agent-hub-selftest -w` commands; then `integrations/launchd/install-selftest.sh --load`. Run it by hand with `scripts/selftest.sh` (exit 0 all PASS and posted, 1 a FAIL or the post failed, 2 not set up). `dod-check` ignores the `selftest` agent (plumbing).
