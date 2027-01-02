# Runbook: MacBook client setup and "test it from outside" (TASK-041)

Run on the **MacBook**. Everything goes through Tailscale to `https://mini.tail497910.ts.net:8443` (hub at the root, brain at `/brain`).

## Setup (one command, safe to rerun)

```bash
git clone <repo> ~/dev/agent-infra && cd ~/dev/agent-infra     # once
scripts/setup-macbook.sh --dry-run     # shows every change, makes none
scripts/setup-macbook.sh               # does it
```

It checks Tailscale and `https://…:8443/healthz`, asks for two tokens at a hidden prompt (you need a real terminal), checks each one against the hub BEFORE storing it (a wrong or old token is refused and nothing is stored), stores it in the Keychain (never a file, never the repo, never a command line), sets `HUB_URL`, `HUB_MACHINE=macbook` and `HUB_REPO` in `~/.zshenv`, installs the `agent-hub` plugin from `integrations/claude-code`, installs the hub-node LaunchAgent (only when the node token is stored; `--skip-node` leaves it out), and registers brain-mcp for Claude Code. If you press Enter at a token prompt it skips that token: rerun the script after creating it. Needs `uv` on the MacBook for `scripts/outside-test.sh` (the script warns if it is missing).

Create the tokens **on the Mini** (`ssh aymanmohammed@mini.tail497910.ts.net`, then `cd ~/dev/agent-infra`); each prints once. The script shows the exact commands, which are:

```bash
scripts/prod.sh hub agent create launcher-macbook --kind sdk_worker --machine macbook \
  --scopes agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content   # -> Keychain agent-hub-launcher
scripts/prod.sh hub agent create node-macbook --kind sdk_worker --machine macbook --scopes hub:read   # -> Keychain agent-hub-node
```

Rotate later with `scripts/prod.sh hub token rotate <id>`, then `security add-generic-password -U -a macbook -s <item> -w` and, for brain, `claude mcp remove brain` + rerun the script.
Note: `claude mcp add --header` keeps the brain bearer in `~/.claude.json` (your user only); the Keychain remains the source.

## What it warns about and cleans by itself

With `--teams` the team-supervisor runs here too, and while this Mac is awake it sends one message when: the disk has under 20 GB free, memory
stays short for 15 minutes, a Claude login is about to end or has ended, or the Tailscale key is about to end. It reports the machine's health to
the hub every 30 s.

`--teams` also sets up a clean-up every 30 minutes, **in practice**: it writes what it would remove to `~/Library/Logs/agent-infra/disk-sweep-leaks.log` and
deletes nothing. It looks at three things only, unused for at least an hour and open in no program: unpack folders of Edge, folders of old
test runs, and the scratch folders of agent sessions. In a scratch folder an entry with git work that is nowhere else stays (changed or
new files, stashes, commits that no remote and no other repository here has). Every entry is named, also the ones it keeps for that reason.
When its list looks right, let it clean for real:

```bash
integrations/launchd/install-disk-sweep.sh --leaks              # for real (running the setup again keeps it so)
integrations/launchd/install-disk-sweep.sh --leaks --practice   # back to listing only
integrations/launchd/install-disk-sweep.sh --uninstall          # none at all
```

Do not use `--load` here: its daily pass also takes any other old temp folder of yours, and merged work folders.

## Test it from outside (10 checks)

1. **SSH** (Remote Login is on; userspace tailscaled needs the forward: `scripts/tailscale-expose.sh apply --ssh --vnc` on the Mini, see `remote-access.md`): `ssh aymanmohammed@mini.tail497910.ts.net 'cd ~/dev/agent-infra && scripts/prod.sh status'` lists launchd services and every `/healthz` OK.
2. **Curtain off** (the Screen Sharing viewer sees the black cover, so lift it first): `ssh aymanmohammed@mini.tail497910.ts.net ~/.local/bin/curtain off`; check with `... ~/.local/bin/curtain status`. Put it back with `... curtain on` when done (it also returns by itself after 5 min without physical or Screen Sharing input). If it will not lift: `ssh aymanmohammed@mini.tail497910.ts.net killall Hammerspoon`. Details: `mac-control/curtain/README.md`.
3. **Screen Sharing** (on; reached through the `--vnc` forward): Finder → Go → Connect to Server → `vnc://mini.tail497910.ts.net`, log in with the Mini user's macOS account, confirm you see the desktop.
4. **Tailscale:** `curl -s https://mini.tail497910.ts.net:8443/healthz` returns 200.
5. **Dashboard:** on the Mini run `scripts/prod.sh hub dashboard-login`; open `https://mini.tail497910.ts.net:8443/dashboard/login`, paste the token; your agents show as online.
6. **Plugin identity:** open a new terminal, `cd` into a project, run `claude`; the session context shows a hub id `cc-macbook-<project>-<4hex>` (ask: "whoami on the hub").
7. **DM, MacBook → Mini (Phase 1 Done-when):** in the MacBook Claude session send a DM to the Mini session's id (hub `list_agents` shows it) with `send`.
8. **DM, Mini → MacBook:** in the Mini session `read_inbox`, reply; the MacBook session's doorbell says "hub: N for you - call read_inbox" and `read_inbox` shows the reply (stamped untrusted peer content).
9. **Brain:** in the MacBook session run `/mcp` (brain connected) and ask for `search_notes` on a known note title.
10. **Neo4j Browser:** open `https://mini.tail497910.ts.net:7473` (published by `scripts/tailscale-expose.sh apply`; connect URL `bolt+s://mini.tail497910.ts.net:7687`; password in the Mini's `secrets/neo4j_password`). Fallback without the tailnet forward: `ssh -L 7474:127.0.0.1:7474 -L 7687:127.0.0.1:7687 aymanmohammed@mini.tail497910.ts.net`, open `http://127.0.0.1:7474`.

Troubleshooting: `FAIL … /healthz` means the Mini is asleep or `scripts/tailscale-expose.sh apply` was not run; hub-node logs are in `~/Library/Logs/agent-infra/`.

## Outside test (one command: TASK-051)
Run on the MacBook, Tailscale connected, from a clone of the repo (needs `uv`; the token comes from the Keychain item `agent-hub-launcher` that `setup-macbook.sh` stored):
```
scripts/outside-test.sh                 # all checks
scripts/outside-test.sh --skip-worker   # no agent run, no credit used
scripts/outside-test.sh --skip-spectre  # without the Slack round trip
scripts/outside-test.sh --node          # also: the Mini's hub-node is online
scripts/outside-test.sh --hub https://mini.tail497910.ts.net:8443
```
It prints a timeline per round trip and a PASS/FAIL/SKIP table; exit 0 = all passed, 1 = a check failed, 2 = setup problem (no Keychain token, a cleartext `--hub`). The token is never printed or put on a command line, and what agents say is never printed (only that a matching reply arrived).

| Check | What passes |
|---|---|
| tailnet | `tailscale status` lists the Mini (SKIP when the CLI is not installed) |
| reachable | `<hub>/healthz` 200 and `<hub>/dashboard` answers 303 to the login (the private app) |
| public | `https://mini…/dashboard` 404 and `/mcp` without a token 401 (the public app only) |
| identity | MCP `whoami` over `<hub>/mcp`; must be a local or owner token |
| worker | a harmless task in #work-queue is claimed and completed, and the worker's DM carries a random marker (about 3 s live; spends one agent run; **SKIPped when the mini-worker is retired, TASK-133**) |
| spectre | DM `ping OUTSIDE-xxxxxx: reply with the word received`; a NEW message from spectre containing `received` or the marker must arrive within 180 s. If the hub refuses the DM (an external agent's contact policy is usually `contacts_only` and the launcher is not the owner) it posts a mention in `#general` instead (`--spectre-room`), which the Slack bridge carries just the same; the table says which path was used |
| node | (`--node`) a `node-*` agent of machine `mini` is online |

If spectre FAILs: look at the `#hub-spectre` thread, the ring on the console Security page (switched off? session expired?) and whether Instinct is running; the worker FAIL text says whether the task was never claimed, failed, or completed without the marker.
