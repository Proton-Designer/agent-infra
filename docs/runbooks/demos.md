# Runbook: demo and proof scripts

Each script prints a PASS/FAIL table and exits 0 only on PASS (1 = a check failed, 2 = setup problem). Tokens come from the environment or the Keychain, never argv, and are never printed.

## `scripts/demo-phase3.sh` (run on the Mini; needs a worker: the mini-worker is RETIRED, TASK-133, and selftest now uses `scripts/selftest-task.sh`, which needs none)
Posts a harmless task ("reply with this made-up word") to `#work-queue` as the admin and watches mini-worker claim it, go busy and complete it. PASS = claimed AND completed AND the worker's DM carries this run's random marker. Needs the hub and the mini-worker LaunchAgent (`integrations/launchd/install-mini-worker.sh`). Spends ONE agent run. `--strict` also requires the busy presence state; `--worker NAME`, `--timeout-s 300`. FAIL: `scripts/prod.sh status`, `scripts/prod.sh logs mini-worker`. The daily self-test runs it.

## `scripts/demo-resume.sh` (run on the Mini, by the owner)
Proves a **closed** Claude Code session is resumed by hub-node when it is DMed: starts a session in detached tmux through the plugin, closes it, waits until the hub stops counting it as listening, DMs it a random marker, and PASS = the same agent replies with the marker. Takes 3-6 minutes, two short Claude turns. Close mode is `--close kill` (default): SIGKILL, the way a crash, a closed lid or a killed terminal ends a session. **Abrupt close only:** a clean exit (`--close window`, `/exit`, Ctrl-D) runs the SessionEnd hook, which revokes the session agent and deletes its record, so there is nothing to resume (the demo reports that plainly); that is by design. Needs hub, hub-node (production.md "hub-node install": `claude_not_found` / `claude_not_logged_in` show up here) and the agent-hub plugin with the launcher token in the Keychain. `--keep` leaves the session for inspection.

## `scripts/oauth-smoke.sh` (run on the Mini)
Live proof of the public OAuth flow: discovery, client registration (CIMD), PKCE authorize, approval through the private dashboard as the owner, token, public `/mcp` (`tools/list`, `whoami`, one DM) and revoke. `HUB_TOKEN_ADMIN=<owner token> scripts/oauth-smoke.sh [--base https://mini.tail497910.ts.net] [--keep] [--client-id URL]`. Needs the public endpoint enabled (phase4-public-endpoint.md). On FAIL the failing step is named; nothing it created is left behind unless `--keep`.

## `scripts/outside-test.sh` (run on the MacBook, Tailscale connected)
The "test it from outside" check: tailnet, hub reachable (`/healthz` 200, dashboard 303), public app shows nothing private (dashboard 404, `/mcp` without token 401), identity via MCP `whoami`, a worker round trip (one agent run), and a Spectre ping through Slack. Token from the MacBook Keychain item `agent-hub-launcher`. Flags: `--hub URL`, `--skip-worker` (no credit used), `--skip-spectre`, `--node` (also check the Mini's hub-node). See macbook.md.
