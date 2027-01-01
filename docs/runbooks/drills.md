# Resilience drills (Definition of done: graph restore + reboot survival)

The drills are written to be run by a human or the lead on the Mini. They are **not** run in CI (tests use fakes). Each prints a PASS/FAIL table and exits 0 only on PASS. `--dry-run` prints the plan and changes nothing; without `--yes` a real run refuses.

## 1. Graph restore: `scripts/drill-neo4j.sh`

The graph is derived data (ADR 0001): Drive is the source of truth. The drill proves that.

```
scripts/drill-neo4j.sh --dry-run
scripts/drill-neo4j.sh --yes [--tolerance-pct 2] [--skip-neo4j-restart] [--embed-wait-s 900]
```

0. **Preflight (before anything changes):** `scripts/prod.sh brain auth --check` must succeed (it loads the service-account key or refreshes the OAuth token; it does **not** read the Drive folder, so it proves the credentials load and refresh, not that every folder is reachable). A wipe is only allowed when the rebuild can work: `brain auth` is a human step.
1. `brain counts` → BEFORE `{notes, links, embedded, suggested}` (read-only; `links` = every real relation leaving a note, `SUGGESTED_LINK` is counted apart and is informational). An empty graph aborts: nothing to restore from.
2. `launchctl kickstart -k gui/$UID/com.agent-infra.neo4j` (atomic; Neo4j runs under our KeepAlive agent, see production.md): bolt AND the same counts must come back, with one more kickstart before FAIL. Refused, nothing changed, if Neo4j is not under that agent (`integrations/launchd/install-neo4j-agent.sh`). Never `brew services restart` (its start races the stop and, with no KeepAlive, left Neo4j down on 2026-11-22). Skip with `--skip-neo4j-restart`.
3. Stop `com.agent-infra.brain-indexer` (prod.sh refuses a rebuild while it runs).
4. `brain wipe --yes`: **new** command, the same `clear_all` Cypher that `rebuild` uses. It touches only brain-owned labels (`Note, Folder, Tag, Stub, Domain, NoteKey, IndexerRun, BrainMeta`); no file is deleted, Drive and `indexer.db` are untouched. Counts must be 0.
5. `scripts/prod.sh brain rebuild`: re-crawls Drive.
6. Start the indexer again (**always**, also on any failure or Ctrl-C).
7. Wait for re-embedding (Ollama) up to `--embed-wait-s`.
8. Compare. `notes` and `links` must be ≥ BEFORE (more is fine: you added notes meanwhile; less than BEFORE minus `--tolerance-pct` is a FAIL). `embedded` is checked only if BEFORE had embeddings.

If Drive was edited during the drill and it FAILs by a few rows, rerun or pass `--tolerance-pct 2`. A FAIL leaves the graph as the rebuild produced it; `scripts/prod.sh brain rebuild` again is always safe.

Expect the brain tools to be degraded (empty or partial results) from step 4 until the rebuild finishes (minutes for a few hundred notes). The hub is not affected.

## 1b. Backup restore: `scripts/drill-backup.sh` (TASK-060)

Proves the newest nightly `hub.db` backup really restores. **Read-only on production**: it works on a temp copy; no `--yes` needed (accepted for symmetry). Safe to run any time, also from the daily self-test.

```
scripts/drill-backup.sh [--dry-run] [--max-age-h 36]
```

Rows (any FAIL = FAIL, exit 1): `newest` (newest `hub-<UTC>.db`, younger than `--max-age-h`), `integrity` (`PRAGMA integrity_check` on the copy = ok), `schema` (an older backup must migrate cleanly to the live level; a newer one is a FAIL), `rows` (agents/rooms/messages/tasks: backup ≤ live and > 0). **PASS** = every row PASS and `RESULT: PASS` in the evidence file. **On FAIL:** `newest` too old = the 03:15 backup did not run (`scripts/prod.sh backup`, then `launchctl print gui/$(id -u)/com.agent-infra.backup`); `integrity`/`schema` = take another backup now and rerun; if that also fails, restore by hand from an older file (production.md "Restore drill") and tell the lead.

## 2. Reboot survival (simulated): `scripts/drill-restart.sh`

A real reboot is **not** drilled unattended: with FileVault the Mini stops at the unlock screen and nothing runs until someone logs in (production.md, "Boot behaviour"). The same chain is exercised with `launchctl`.

```
scripts/drill-restart.sh --dry-run
scripts/drill-restart.sh --yes
```

To skip the monthly run once, put that day's date (`YYYY-MM-DD`) in `<AGENT_INFRA_DATA>/run/restart-drill.skip`; any other date or content is ignored.

**The whole stack goes down for a minute or two**: hub, brain, Neo4j, ollama, tailscaled (so Tailscale access to the Mini drops), hub-node, mini-worker. Run it from the Mini's console or something that survives that, **not** from an agent that rides the hub.

Services are discovered from `~/Library/LaunchAgents` (`com.agent-infra.*`, `com.agent-infra.neo4j` (legacy brew labels `sh.brew.neo4j|homebrew.mxcl.neo4j` still recognised), `sh.brew.ollama|homebrew.mxcl.ollama`); ones that are not loaded are SKIPped and never started.

- **Phase A**: bootout in reverse install order, bootstrap in install order (tailscaled, neo4j, ollama, hub, brain-mcp, brain-indexer, hub-node, mini-worker, others, backup), then wait (up to 240 s) for `prod.sh status` = ok and `tailscale-expose.sh check --require` plus `--require-neo4j/--require-ssh/--require-vnc` for every private forward that was up before the drill (`tailscale-expose.sh ports` is recorded first): the Funnel and the remote-access forwards must all be back, not merely absent.
- **Phase B**: `kill -9` the main pid of every service whose plist has `KeepAlive`; launchd must give it a new pid (ThrottleInterval is 10 s; waits up to 90 s). `backup` is a scheduled job (no KeepAlive) and is SKIPped. Final `status` + exposure check again.

Anything booted out is bootstrapped again on exit, even on Ctrl-C/errors. If something is left down: `scripts/prod.sh restart`, `launchctl kickstart -k gui/$(id -u)/com.agent-infra.neo4j`, `brew services restart ollama`, `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`.

Tunables (env): `POLL_S` (3), `STATUS_WAIT_S` (240), `KILL_WAIT_S` (90).

## Drills with our Neo4j agent (TASK-052/055)
Neo4j runs as `com.agent-infra.neo4j` (KeepAlive). `launchctl bootout` returns **before** the process is gone, so both drills wait (up to 30 s, integer-second deadline) until the Neo4j JVM and port 8711 (indexer) are really gone, and refuse to wipe if they are not. The exit trap re-bootstraps what the drill stopped, retries the bootstrap up to 3 times (EIO / "in progress" right after a bootout is normal) and waits for `/healthz`. If a run is interrupted and something is still down: `scripts/prod.sh status`, then `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.agent-infra.<service>.plist` (or `launchctl kickstart -k gui/$(id -u)/com.agent-infra.neo4j`).

## What this does not prove

A real power cut/reboot: after FileVault unlock + login, `scripts/prod.sh status` within ~60 s is the manual check (production.md). Not drilled: restoring `hub.db` from a backup (`scripts/prod.sh restore-check FILE` covers integrity).


## Evidence
Every real run writes `drill-neo4j-<UTC>.txt` / `drill-restart-<UTC>.txt` (first line `RESULT: PASS|FAIL`) under `$DRILL_EVIDENCE_DIR` (default `<AGENT_INFRA_DATA>/drills`, 0700/0600). `scripts/dod-check.sh` reads the newest of each, plus `drill-backup-<UTC>.txt`.

Look at them: `ls -t "$HOME/Library/Application Support/agent-infra/drills" | head`; `head -3 <file>` shows `RESULT:` and `AT:`.

## What `scripts/dod-check.sh` shows for the drills
Read-only table (`--json` for machines; exit 0 = nothing FAIL, 1 = a FAIL, 2 = usage). Drill rows: **graph rebuild drill** (required, evidence < 7 days), **backup restore drill** (required, < 7 days), **simulated reboot drill** (optional). A missing or stale file is a FAIL for the required ones: run the drill (`scripts/drill-neo4j.sh --yes`, `scripts/drill-backup.sh`) and rerun `dod-check`. The same table also has services, agents (a worker's round trip = a completed task plus its result DM), red-team (newest report per agent) and RAM sections; plumbing agents (`brain-svc`, `console-brain`, `selftest`, `launcher-*`, `node-*`) are ignored.
