# Runbook: MacBook client setup and "test it from outside" (TASK-041)

Run on the **MacBook**. Everything goes through Tailscale to `https://mini.tail497910.ts.net:8443` (hub at the root, brain at `/brain`).

## Setup (one command, safe to rerun)

```bash
git clone <repo> ~/dev/agent-infra && cd ~/dev/agent-infra     # once
scripts/setup-macbook.sh --dry-run     # shows every change, makes none
scripts/setup-macbook.sh               # does it
```

It checks Tailscale and `https://…:8443/healthz`, asks for two tokens (hidden prompt, stored in Keychain, never in a file or the repo), sets `HUB_URL`, `HUB_MACHINE=macbook` and `HUB_REPO` in `~/.zshenv`, installs the `agent-hub` plugin from `integrations/claude-code`, installs the hub-node LaunchAgent (`--skip-node` to leave it out), and registers brain-mcp for Claude Code with the launcher token as a bearer header.

Create the tokens **on the Mini** (`ssh mini`, in the repo); each prints once. The script shows the exact commands, which are:

```bash
scripts/prod.sh hub agent create launcher-macbook --kind sdk_worker --machine macbook \
  --scopes agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content   # -> Keychain agent-hub-launcher
scripts/prod.sh hub agent create node-macbook --kind sdk_worker --machine macbook --scopes hub:read   # -> Keychain agent-hub-node
```

Rotate later with `scripts/prod.sh hub token rotate <id>`, then `security add-generic-password -U -a macbook -s <item> -w` and, for brain, `claude mcp remove brain` + rerun the script.
Note: `claude mcp add --header` keeps the brain bearer in `~/.claude.json` (your user only); the Keychain remains the source.

## Test it from outside (10 checks)

1. **SSH:** `ssh mini 'scripts/prod.sh status'` (in the repo dir) lists launchd services and every `/healthz` OK.
2. **Curtain:** while the Mini is being driven, start Screen Sharing with the curtain/privacy option (or lock the Mini's display) so the physical screen shows nothing sensitive.
3. **Screen Sharing:** Finder → Go → Connect to Server → `vnc://mini` (or the Screen Sharing app) and confirm you see the desktop.
4. **Tailscale:** `curl -s https://mini.tail497910.ts.net:8443/healthz` returns 200.
5. **Dashboard:** on the Mini run `scripts/prod.sh hub dashboard-login`; open `https://mini.tail497910.ts.net:8443/dashboard/login`, paste the token; your agents show as online.
6. **Plugin identity:** open a new terminal, `cd` into a project, run `claude`; the session context shows a hub id `cc-macbook-<project>-<4hex>` (ask: "whoami on the hub").
7. **DM, MacBook → Mini (Phase 1 Done-when):** in the MacBook Claude session send a DM to the Mini session's id (hub `list_agents` shows it) with `send`.
8. **DM, Mini → MacBook:** in the Mini session `read_inbox`, reply; the MacBook session's doorbell says "You have N hub messages" and `read_inbox` shows the reply (stamped untrusted peer content).
9. **Brain:** in the MacBook session run `/mcp` (brain connected) and ask for `search_notes` on a known note title.
10. **Neo4j Browser:** `ssh -L 7474:127.0.0.1:7474 -L 7687:127.0.0.1:7687 mini`, open `http://127.0.0.1:7474` (Neo4j is loopback-only on the Mini; password in the Mini's `secrets/neo4j_password`).

Troubleshooting: `FAIL … /healthz` means the Mini is asleep or `scripts/tailscale-expose.sh apply` was not run; hub-node logs are in `~/Library/Logs/agent-infra/`.
