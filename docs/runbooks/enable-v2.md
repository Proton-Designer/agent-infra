# Runbook: switching on Brain v2 and Comms v2

Every v2 behaviour is off until its setting is present. This is the order to switch things on, how to see that each one works, and
how to switch it off. Written 2026-11-26 from the code on `main`; none of these settings was in production's `prod.env` that day.

## How to change a setting
```
$EDITOR "$HOME/Library/Application Support/agent-infra/prod.env"     # one KEY=VALUE per line, 0600, no secrets
scripts/prod.sh restart hub            # for HUB_* keys
scripts/prod.sh restart brain-mcp      # for BRAIN_* keys read by search/read/propose
scripts/prod.sh restart brain-indexer  # for BRAIN_* keys read by the indexer
scripts/prod.sh status                 # every line must be ok
```
- The hub service only sees `HUB_*` keys; the two Brain services only see `BRAIN_*` / `NEO4J_*`.
- **Deploy first.** `scripts/prod.sh deploy --dry-run`, then `scripts/prod.sh deploy`. Production runs the deploy checkout, not `main`.
- **Rollback of any setting:** delete its line and restart the same service(s). Database migrations stay (they only add tables);
  anything extra is noted per setting below.
- **Agents ("relaunch").** An agent session reads its tool list, server instructions and its own environment when it starts. Where a
  setting adds a tool or changes what a hook does, running sessions pick it up only after they are restarted (team members through
  the team host or their `launch.sh`; cloud connectors on their next connection).
- **The librarian's writer** (`brain_write`) is not a prod service, but it reads the `BRAIN_*` lines of the same `prod.env` when it
  starts (its own environment wins). Settings marked **W** go into `prod.env` like the others; then restart the librarian session
  (`scripts/librarian.sh stop`; the watchdog starts it again). No `"env"` block in `.mcp.json` is needed. A `prod.env` the writer
  cannot read safely, or with a bad line, stops it from starting.

Shell shorthand used below (never type a token into a file or a command line that is logged):
```
H=http://127.0.0.1:8700
read -rs OWNER_TOKEN      # the owner token, from where you keep it
auth() { curl -sS -H "Authorization: Bearer $OWNER_TOKEN" "$@"; }
```

## Order
1. Safety and visibility (nothing changes how messages flow): 1.1-1.6.
2. Comms v2, in this order: 2.1 → 2.13. One at a time, a few hours apart, so a surprise has one cause.
3. Brain v2: 3.1 → 3.12. 3.1 (indexer v2) before anything that needs findings or proposals.

## 1. Already safe to switch on (visibility, guards)

| # | Setting | What it does | Needs | Restart / relaunch | Check it works | Rollback notes |
|---|---|---|---|---|---|---|
| 1.1 | `HUB_HOOK_PRESENCE=1` | Presence from the Claude Code plugin's beacons; a Home card when a permission prompt waits over 2 min | plugin installed on the agents | hub; sessions need the current plugin | open the console's Agents page: a working agent shows busy while it works | off: stored beacons are cleared at start |
| 1.2 | `HUB_DIGEST_AT=07:30` | One standup digest to you each morning (hub wake time zone) | none | hub | `auth "$H/v1/digest?since=24h"` returns `text`; next morning a DM from `system` | empty value = off |
| 1.3 | `HUB_HANDOFFS=1` | `write_handoff` / `handoff` tools and the plugin's compaction and resume pointers | plugin | hub; relaunch agents | an agent's tool list shows `write_handoff` | |
| 1.4 | `HUB_LEDGER=1` | Decision ledger per task (`ledger_add`, `ledger_read`) and the Stop hook's reminder of OPEN lines | plugin | hub; relaunch agents | `ledger_add` is listed; the task's page shows the line | |
| 1.5 | `HUB_ASK_OWNER=1` | `ask_owner`: a question with fixed answers, a default and a deadline | a wake for you (ntfy) to be told | hub; relaunch agents | have one agent ask a test question; it shows on Home; the default applies at the deadline | open questions still resolve after switching off |
| 1.6 | `BRAIN_WRITE_GUARDS=1` **W** | Extra refusals on every Brain write (broken header, dropped `.md`, cut read, whole rewrite, secrets, hidden characters) | none | librarian session | `scripts/prod.sh brain doctor` lists refusals by reason once one happens (needs 3.4) | remove from `prod.env`, restart the librarian |

## 2. Comms v2

| # | Setting | What it does | Needs | Restart / relaunch | Check it works | Rollback notes |
|---|---|---|---|---|---|---|
| 2.1 | `HUB_COMMS_V2_CHAINS=1` (`HUB_CHAIN_IDLE_RESET_S=1800`) | Hop counts per chain; a long silence starts a new chain | none | hub | two agents' DM after 30 min starts at hop 0 (`seq`/`hop` in the send result) | |
| 2.2 | `HUB_COMMS_V2_PAIR_LIMIT=20` | Gives a two-agent ping-pong a break (15 min up to 4 h, reopens by itself) after N messages within an hour with nothing finished (a commit, a verdict, a card to review or complete, a deploy), or at `HUB_PAIR_CEILING` (100) in 24 h; `HUB_PAIR_WINDOW_S` (3600) sets the hour. With W2-1 merged it also stops @mention chatter loops (pairs and rings) in group rooms at the hop limit; work handed out with `post_task` (with `mentions`) and reported with `update_task` is not counted | 2.1 | hub | a loop ends in 409 `pair_limit` or `hop_limit` saying when to write again; nothing is sent to you | `0` or removed = off. Never set `1`: it pauses at once |
| 2.3 | `HUB_COMMS_V2_SCOPED_WAIT=1` | An unscoped `wait_for_message` returns only what is for the agent and leaves other rooms unread | none | hub | a waiting agent is not handed room chatter; the room stays unread | |
| 2.4 | `HUB_COMMS_FORMAT=compact` | One-line headers and a one-character trust code instead of the full envelope | none | hub; relaunch every agent (the rule is given at connect) | `scripts/prod.sh hub stats comms --days 1`: bytes per message drops | `full` or removed; relaunch again |
| 2.5 | `HUB_ADMISSION=1` | Each recipient gets what is for it whole, the rest as a header or not at all (you and addressed-to-me always whole) | 2.4 recommended | hub | `hub stats comms`: bytes per call drops; a room bystander sees a header | |
| 2.6 | `HUB_PEEK_HOOK=1` (hub; every plugin session asks it) | The plugin's hooks check the inbox by counts only, with no model tokens | plugin 0.2.1 (`claude plugin update`) | hub; agents need no variable and no relaunch once they run 0.2.1. In one agent's environment `HUB_PEEK_HOOK=1` or `0` overrides the hub. Under the rule "No wakes (quiet)" a turn is never continued for waiting messages (Ayman's own still are) | `auth "$H/v1/inbox/peek"` returns counts; a waiting message is announced at the next turn | remove the line and restart the hub (also remove any agent override) |
| 2.7 | `HUB_QUOTA_AWARE=1` (`HUB_QUOTA_LITE_PCT=80`, `HUB_QUOTA_HOLD_PCT=90`) | Near its 5-hour limit an agent gets headers; non-urgent requests wait for the reset | plugin + status line writing usage readings | hub; sessions with the plugin | an agent's passport/Agents card shows its 5 h %; above the hold line a send returns "held" | off: held messages are released |
| 2.8 | `HUB_ROLES=1` | `reviewer@` goes to one available holder; with none it waits (directives too) | you grant roles: the agent popup in the console, or on the Mini `scripts/prod.sh hub role grant <role> <agent_id>` (also `role remove`, `role list`; works before the setting is on). An owner action, same trust as `hub agent grant`: agents must not run it (a granted role also counts in the rules `role` layer, so removing one can drop a locked role rule) | hub; relaunch for `list_roles` | `auth "$H/v1/roles"` lists holders; a send to `role@` names who took it | queued items still go out |
| 2.9 | `HUB_WAKE_LADDER=1` | A message still unread climbs: next turn, tmux doorbell (idle non-lead team members only), then a Home card | team host running (deploy restarts it); 1.1 for the idle evidence | hub | `hub stats comms`: `read_latency_by_kind`; an unanswered test DM ends as a Home card after about 17 min | off: open rungs are dropped |
| 2.10 | `HUB_ATTENTION=1` (`HUB_ATTENTION_BUDGET=8`, `_PER_AGENT=2`, `_QUIET=23:00-07:00`, `_TZ`) | One daily push budget, quiet hours and one push per event for what reaches your phone; what has ended by the morning does not ring; outages of the hub and of an always-on machine (`HUB_ALWAYS_ON_MACHINES=mini`) always ring | your wake (ntfy) | hub | Home shows "Pushes today: x of y" | |
| 2.11 | `HUB_LIBRARIAN_GATE=1` (`HUB_LIBRARIAN_GATE_LOG`) | A librarian pass only when there is work, quota headroom, you are idle 1 h and none is running | status line usage file | hub | `scripts/prod.sh brain doctor` shows the gate's last decisions | off = the 4 h timer again |
| 2.12 | `HUB_CODEX_APPSERVER=1` | A Codex wake of type `codex` goes to its app-server on that machine, not tmux typing | `codex app-server --listen ws://127.0.0.1:PORT`; admin sets the agent's wake | hub; hub-node (and `HUB_NODE_CODEX_TOKEN_FILE` there if it uses a token) | send the agent a DM: the wake log shows `codex` ok; a refused token sends you one line. Never tried against a real Codex | |
| 2.13 | `HUB_OAUTH_SPLIT_SHARED=1` | The plain claude.ai connector gets its own identity | you have created the per-chat slots first (docs/runbooks/passports.md) | hub | the agents list shows the plain connector separately | removing the line does not undo a rename |

`HUB_HOP_LIMIT` (the hop breaker itself, always on) is already set in production; leave it.

## 3. Brain v2

| # | Setting | What it does | Needs | Restart / relaunch | Check it works | Rollback notes |
|---|---|---|---|---|---|---|
| 3.1 | `BRAIN_INDEXER_V2=1` | Strict headers (broken ones stay as bare pointers or out, with a finding), split hashes, tombstones | a backup is not needed (the graph is derived) | brain-indexer (it rebuilds), brain-mcp | `scripts/prod.sh brain rebuild --diff` says no differences; `scripts/prod.sh brain lint --broken` lists ids | switching back rebuilds again |
| 3.2 | `BRAIN_DETECTORS=1` | Zero-model health checks written as findings | 3.1 | brain-indexer | `scripts/prod.sh brain findings` | |
| 3.3 | `BRAIN_NIGHTLY=1` | 03:30 rebuild diff, detectors, health row, trend notices | 3.1, 3.2; `BRAIN_HUB_URL` + token file for notices; then `integrations/launchd/install-brain-nightly.sh --load` from the deploy checkout | none | `scripts/prod.sh brain nightly` once | `install-brain-nightly.sh --uninstall` |
| 3.4 | `BRAIN_USAGE_LOG=1` | Local log of tool calls and token counts (ids and queries, no note text) | none | brain-mcp | `scripts/prod.sh brain doctor` shows calls | the log file stays until deleted |
| 3.5 | `BRAIN_BUDGETS=1` | Capped, paged search and read output | 3.4 to measure it | brain-mcp | `brain doctor`: p50 tokens per call drops | |
| 3.6 | `BRAIN_INDEX_NOTE=1` | `brain_index` tool; with the same variable in an agent's environment (plus `BRAIN_URL`) it is added at session start | none | brain-mcp; relaunch agents that should get it | `brain_index` is listed | |
| 3.7 | `BRAIN_ADMIN_VIEWS=1` | The console's Brain tab reads health, findings, usage and eval | hub already points at brain-mcp | brain-mcp | the Brain tab shows health rows | |
| 3.8 | `BRAIN_SEARCH=hybrid` (`BRAIN_EMBEDDINGS=ollama` optional) | The v2 ranking | run the eval first and compare: `python -m brain.eval run --config v1 --compare v2 ...` | brain-mcp (and indexer for embeddings) | the eval gate passes; `brain doctor` search-then-read rate | `v1` |
| 3.9 | `BRAIN_PROPOSALS=1` **W** | `propose_edit` / `list_proposals`; one writer applies them | 3.1. The writer uses the services' `proposals.db` by itself | brain-mcp, brain-indexer, librarian session | the console Brain tab lists a test proposal; the librarian applies it | pending proposals stay in the file |
| 3.10 | `BRAIN_ACE=1` **W** | `add_bullets`: playbook notes only grow | 3.9 | brain-mcp, librarian session | propose one bullet on a `type: playbook` note and have it applied | |
| 3.11 | `BRAIN_LINK_SUGGEST=1` **W** | Deterministic link suggestions as proposals | 3.1, 3.9 | librarian session | `scripts/prod.sh brain link-suggest` prints ids and counts; `--propose` stores them | |
| 3.12 | restricted-domain filtering | Always on since W2-5: there is nothing to switch | | | | |
| 3.13 | `BRAIN_ABSTRACT=1` | The librarian's `abstract` and `topics` header fields are indexed and embedded (the keyword ranking reads them only with `BRAIN_ABSTRACT_TEXT=1` on brain-mcp, default off); `summary` is still what hits and the INDEX show. A `stale_abstract` finding says the body changed since | 3.1; set it for brain-indexer (and the nightly) | brain-indexer (it rebuilds), librarian session; brain-mcp only for `BRAIN_ABSTRACT_TEXT` | `python -m brain.eval run --config v2 --compare v2-abstract ...`; `scripts/prod.sh brain findings` | switching back rebuilds again. The two eval configs use one index: for off-vs-on embeddings, also run v2 before switching on |

## Already on with a deploy (no setting)
Restricted-domain filtering for every Brain read (W2-5), one visibility rule for indexer, `read_note`, write guard and applier
(W2-6), a short full message arriving whole in compact mode (W2-14), a role directive waiting instead of being refused (W2-2,
needs `HUB_ROLES`).

## Not covered here
W2-15 to W2-17 (case cards, card hook, search PageRank) were not merged when this was written; nor anything later (check `.env.example` for new keys). Each setting's behaviour was checked by tests and the
staging smoke run (`scripts/staging-smoke.sh`, `--brain-writes`), not on production; run the staging smoke on the deployed commit
before switching a group on.
