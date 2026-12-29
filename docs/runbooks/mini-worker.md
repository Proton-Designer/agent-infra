# Runbook: mini-worker (Claude Agent SDK worker on #work-queue): RETIRED

> **RETIRED 2026-11-23 (TASK-133, Ayman: "we'll be setting up actual agents for our real work later").** The LaunchAgent
> `com.agent-infra.mini-worker` is booted out (plist in `~/Library/LaunchAgents/disabled/`) and the hub agent `mini-worker` is
> revoked. The code (`workers/mini_worker/`, `integrations/launchd/install-mini-worker.sh`, `scripts/demo-phase3.sh`) stays in
> the repo, unwired: selftest, dod-check, status pills, outside-test and the red team treat its absence as normal ("retired",
> never a FAIL). **To re-enable:** (1) `mv ~/Library/LaunchAgents/disabled/com.agent-infra.mini-worker.plist ~/Library/LaunchAgents/`
> (or reinstall with `integrations/launchd/install-mini-worker.sh`); (2) recreate the identity (setup step 2 below: a revoked id
> is gone, so create it again and store the new token in the Keychain, step 3); (3) `scripts/prod.sh status` shows the
> worker line again. The text below is kept as the setup reference.

An always-on worker on the Mini. It long-polls the hub, claims tasks from `#work-queue` (or DMs), runs a
tightly limited agent, DMs the result to the poster and marks the task completed/failed.

## Safety model (decided; OPEN_QUESTIONS [TASK-018] "same rule for mini-worker")
- Task text is **untrusted peer content**: it reaches the agent only inside an escaped
  `<task trust="untrusted_peer_content">` element, the system prompt says so, and it is never logged,
  put in presence, or copied into task notes.
- The agent gets **no built-in tools** (`tools=[]`), `strict_mcp_config` (only the hub and brain servers
  built by the worker), `permission_mode=dontAsk`, `setting_sources=[]`, a turn cap and a USD cap.
  Allowed: hub `whoami`, `list_agents`; brain read-only tools (pointers/summaries). NOT allowed: hub `send`
  and every other hub write/read tool, brain `read_note` (private note content) and `cypher_read`
  unless `HUB_WORKER_ALLOW_READ_NOTE=1`. The WORKER posts the result itself, as a DM to the poster.
- Anything needing files, commands, sending or spending: the agent answers `NEEDS USER: …` and the
  poster/Ayman handles it in their own session.
- Public/external agents cannot post tasks (decision [TASK-008]), so the queue only carries local/owner tasks.

## Setup (needs a human: the Claude Code login check, NU-W2)
1. **How the worker authenticates to Anthropic (decided 2026-11-22, autonomy contract): the subscription.** Default
   `HUB_WORKER_AUTH=subscription`: the agent child uses the logged-in Claude Code config of the user the LaunchAgent
   runs as (`~/.claude`, or `HUB_WORKER_CLAUDE_CONFIG_DIR`), i.e. the plan's monthly **Agent SDK credit** (from
   2026-06-15 SDK and `claude -p` usage on subscription plans draws from that credit, support.claude.com article
   15036540). No API key is read or passed: the child's `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are set to
   empty even if the parent environment has them, and the Keychain key is not even looked up. Caveat from the SDK
   docs: Anthropic does not allow third-party products to offer claude.ai login or subscription limits to other
   users; this is one person's own agent on their own machine. One interactive check: run `claude` once as that user
   and confirm it is logged in (the worker cannot log in for itself). If the login expires, runs fail with a short
   `agent_error_*`/`error_*` code and the task is marked failed; log in again, nothing else changes.
   Switch to an API key with `HUB_WORKER_AUTH=api_key` + the Keychain item `agent-hub-worker-anthropic`.
   **Daily brake:** `HUB_WORKER_MAX_RUNS_PER_DAY` (default 30) counts agent runs in the last 24 h in
   `~/.local/state/agent-hub/worker-runs.json` (0600, `HUB_WORKER_STATE_FILE`); a run counts when it STARTS, so a crash
   loop under KeepAlive cannot reset it; a corrupt file fails closed. Over the cap tasks are left unclaimed for another
   worker (as with the hourly cap) and the worker retries after 30 s.
2. Create the identity: `scripts/hub-dev.sh agent mini-worker --kind sdk_worker --scopes hub:read,hub:send,hub:tasks,brain:read`
   (no `hub:rooms`, no `brain:read_content`). Do NOT give it plain `brain:read`: grant `brain:read:<domain>` per domain it may answer from and list the same domains in `HUB_WORKER_BRAIN_DOMAINS`. With none (the default) the worker has no brain tools at all. Why: it answers any local/owner agent that can post a task, so its brain reach is the reach of every poster (confused deputy). `HUB_WORKER_ALLOWED_SENDERS` (comma list) restricts whose tasks it takes.
3. Secrets in the Keychain (never in files):
   ```bash
   security add-generic-password -a mini-worker -s agent-hub-worker -w '<hub token>'
   # only with HUB_WORKER_AUTH=api_key:
   # security add-generic-password -a mini-worker -s agent-hub-worker-anthropic -w '<Anthropic API key>'
   ```
4. Dependency: `claude-agent-sdk` must be in the environment the plist runs (`uv add claude-agent-sdk`;
   it bundles the Claude Code CLI). Not added by this task (pyproject is the lead's).
5. Install the LaunchAgent: `integrations/launchd/install-mini-worker.sh` (and `--uninstall`). Logs:
   `~/Library/Logs/agent-infra/mini-worker.log` (ids and short codes only).

## Config (environment; defaults in parentheses)
`HUB_URL` (http://127.0.0.1:8700; https required off loopback) · `HUB_WORKER_ID` (mini-worker) ·
`HUB_WORKER_BRAIN_URL` (http://127.0.0.1:8710/mcp, empty = no brain tools) · `HUB_WORKER_MAX_TURNS` (12) ·
`HUB_WORKER_MAX_BUDGET_USD` (0.50; the SDK's cap is a client-side estimate that can overshoot: leave headroom) ·
`HUB_WORKER_TASK_TIMEOUT_S` (900) · `HUB_WORKER_MAX_TASKS_PER_HOUR` (20) · `HUB_WORKER_AUTH` (subscription | api_key) · `HUB_WORKER_MAX_RUNS_PER_DAY` (30) · `HUB_WORKER_STATE_FILE` · `HUB_WORKER_MAX_USD_PER_DAY` (5.0; a task is not started if it could break the cap) · `HUB_WORKER_BRAIN_DOMAINS` (none) · `HUB_WORKER_ALLOWED_SENDERS` (any) · `HUB_WORKER_MODEL` ·
`HUB_WORKER_CLAUDE_CONFIG_DIR` (ADR 0009: where the agent's own config lives) · `HUB_WORKER_TOKEN_FILE` (0600).

## Behaviour
claim (atomic; the loser of a race does nothing) → `busy "task <id>"` → agent → DM result →
`update_task completed (result_ref hub:message:<id>)` or `failed <short code>` → `idle`. A restart first
processes the unread backlog, then long-polls with a cursor (the inbox read cursor is advanced so finished
work is not redone). On shutdown a running task is reported `failed worker_stopped`. More than
`MAX_TASKS_PER_HOUR` leaves the surplus unclaimed for another worker.

## Phase 3 demo
`HUB_TOKEN_ADMIN=<owner/local token> scripts/demo-phase3.sh` (token from the env or Keychain item `agent-hub-admin`, account `ayman`): posts a harmless task to `#work-queue` ("reply with this made-up word"), then prints the timeline (posted, task working = claimed, worker presence busy, task completed, result DM with the marker) and PASS/FAIL. PASS needs claimed + completed + the marker in the worker's DM; busy is reported and required only with `--strict`. Costs ONE agent run. It polls at most ~80 tool calls/min (the hub limit is 120).

## Verify
`uv run pytest tests/mini_worker` (real in-process hub, fake agent runner). Live: with the plist installed,
post a task to `#work-queue` and watch it go busy → completed.

## Give a waiting task to an agent (TASK-020)
`/dashboard/work` shows every task by stage. Open a **waiting** one (state `submitted`), pick one of the idle agents of its room and press "Ask to take it": the owner's session sends that agent a DM + mention ("Task <id> was assigned to you…", no task text, because the title is peer content) which wakes it through the normal wake path; the agent then claims the task itself (atomic). The task's drawer says whom you asked last and when. Refused when the task is no longer submitted, the agent isn't idle, or the agent isn't a member of the task's room. CSRF-protected like the pause button; audited as `dashboard.assign`. (The first dashboard with its drag board, `/dashboard/classic`, is gone; the address leads to Home.)

## Restarts, limits, notes
- On startup the worker fails any task it still holds in `working` (`GET /v1/tasks?claimed_by=me&state=working`, then `update_task failed`, note/result_ref "worker restarted"): a crash or SIGKILL must not leave a task stuck. A hub without that endpoint is tolerated (logged).
- Tasks skipped for the hourly/daily cap are NOT consumed: the cursor stays before them and the worker retries after 30 s. The task spec is cut at 8000 chars before it reaches the agent.
- The hub token is read once (Keychain/file) and re-read only after a 401; the agent child's environment gets `HUB_WORKER_TOKEN=""` so the token cannot reach it through the parent environment (prefer Keychain/file anyway).
- The result DM is model output derived from untrusted task text: the poster receives it as an `untrusted_peer_content` envelope like any message.
