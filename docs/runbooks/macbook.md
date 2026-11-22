# Runbook: MacBook client setup and "test it from outside" (TASK-041)

Run on the **MacBook**. Everything goes through Tailscale to `https://mini.tail497910.ts.net:8443` (hub at the root, brain at `/brain`).

## Setup (one command, safe to rerun)

```bash
git clone <repo> ~/dev/agent-infra && cd ~/dev/agent-infra     # once
scripts/setup-macbook.sh --dry-run     # shows every change, makes none
scripts/setup-macbook.sh               # does it
```

It checks Tailscale and `https://…:8443/healthz`, asks for two tokens (hidden prompt, stored in Keychain, never in a file or the repo), sets `HUB_URL`, `HUB_MACHINE=macbook` and `HUB_REPO` in `~/.zshenv`, installs the `agent-hub` plugin from `integrations/claude-code`, installs the hub-node LaunchAgent (`--skip-node` to leave it out), and registers brain-mcp for Claude Code with the launcher token as a bearer header.

Create the tokens **on the Mini** (`ssh aymanmohammed@mini.tail497910.ts.net`, then `cd ~/dev/agent-infra`); each prints once. The script shows the exact commands, which are:

```bash
scripts/prod.sh hub agent create launcher-macbook --kind sdk_worker --machine macbook \
  --scopes agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content   # -> Keychain agent-hub-launcher
scripts/prod.sh hub agent create node-macbook --kind sdk_worker --machine macbook --scopes hub:read   # -> Keychain agent-hub-node
```

Rotate later with `scripts/prod.sh hub token rotate <id>`, then `security add-generic-password -U -a macbook -s <item> -w` and, for brain, `claude mcp remove brain` + rerun the script.
Note: `claude mcp add --header` keeps the brain bearer in `~/.claude.json` (your user only); the Keychain remains the source.

## Test it from outside (10 checks)

1. **SSH** (Remote Login is on; userspace tailscaled needs the forward: `scripts/tailscale-expose.sh apply --ssh --vnc` on the Mini, see `remote-access.md`): `ssh aymanmohammed@mini.tail497910.ts.net 'cd ~/dev/agent-infra && scripts/prod.sh status'` lists launchd services and every `/healthz` OK.
2. **Curtain off** (the Screen Sharing viewer sees the black cover, so lift it first): `ssh aymanmohammed@mini.tail497910.ts.net ~/.local/bin/curtain off`; check with `... ~/.local/bin/curtain status`. Put it back with `... curtain on` when done (it also returns by itself after 5 min without physical or Screen Sharing input). If it will not lift: `ssh aymanmohammed@mini.tail497910.ts.net killall Hammerspoon`. Details: `mac-control/curtain/README.md`.
3. **Screen Sharing** (on; reached through the `--vnc` forward): Finder → Go → Connect to Server → `vnc://mini.tail497910.ts.net`, log in with the Mini user's macOS account, confirm you see the desktop.
4. **Tailscale:** `curl -s https://mini.tail497910.ts.net:8443/healthz` returns 200.
5. **Dashboard:** on the Mini run `scripts/prod.sh hub dashboard-login`; open `https://mini.tail497910.ts.net:8443/dashboard/login`, paste the token; your agents show as online.
6. **Plugin identity:** open a new terminal, `cd` into a project, run `claude`; the session context shows a hub id `cc-macbook-<project>-<4hex>` (ask: "whoami on the hub").
7. **DM, MacBook → Mini (Phase 1 Done-when):** in the MacBook Claude session send a DM to the Mini session's id (hub `list_agents` shows it) with `send`.
8. **DM, Mini → MacBook:** in the Mini session `read_inbox`, reply; the MacBook session's doorbell says "You have N hub messages" and `read_inbox` shows the reply (stamped untrusted peer content).
9. **Brain:** in the MacBook session run `/mcp` (brain connected) and ask for `search_notes` on a known note title.
10. **Neo4j Browser:** open `https://mini.tail497910.ts.net:7473` (published by `scripts/tailscale-expose.sh apply`; connect URL `bolt+s://mini.tail497910.ts.net:7687`; password in the Mini's `secrets/neo4j_password`). Fallback without the tailnet forward: `ssh -L 7474:127.0.0.1:7474 -L 7687:127.0.0.1:7687 aymanmohammed@mini.tail497910.ts.net`, open `http://127.0.0.1:7474`.

Troubleshooting: `FAIL … /healthz` means the Mini is asleep or `scripts/tailscale-expose.sh apply` was not run; hub-node logs are in `~/Library/Logs/agent-infra/`.
