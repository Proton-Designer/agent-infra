# Runbook: mini-worker (Claude Agent SDK worker on #work-queue)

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

## Setup (needs Ayman: NU-W1, NU-W2)
1. **Decision NU-W1: how the worker authenticates to Anthropic.** Facts (Claude Agent SDK docs,
   2026-11-21): Anthropic does not allow third-party products to offer claude.ai login or subscription
   rate limits for SDK agents, so API-key auth is the documented path; for personal use on one's own
   machine subscription usage has covered the SDK/`claude -p`, but from 2026-06-15 SDK and `claude -p` usage
   on subscription plans draws from a separate monthly "Agent SDK credit" (support.claude.com article
   15036540). Recommended: an **API key** with a spend limit in the Console, stored in the Keychain.
2. Create the identity: `scripts/hub-dev.sh agent mini-worker --kind sdk_worker --scopes hub:read,hub:send,hub:tasks,brain:read`
   (no `hub:rooms`, no `brain:read_content`: the worker can reply by DM and read pointers, nothing else).
3. Secrets in the Keychain (never in files):
   ```bash
   security add-generic-password -a mini-worker -s agent-hub-worker -w '<hub token>'
   security add-generic-password -a mini-worker -s agent-hub-worker-anthropic -w '<Anthropic API key>'
   ```
4. Dependency: `claude-agent-sdk` must be in the environment the plist runs (`uv add claude-agent-sdk`;
   it bundles the Claude Code CLI). Not added by this task (pyproject is the lead's).
5. Install the LaunchAgent: `integrations/launchd/install-mini-worker.sh` (and `--uninstall`). Logs:
   `~/Library/Logs/agent-infra/mini-worker.log` (ids and short codes only).

## Config (environment; defaults in parentheses)
`HUB_URL` (http://127.0.0.1:8700; https required off loopback) · `HUB_WORKER_ID` (mini-worker) ·
`HUB_WORKER_BRAIN_URL` (http://127.0.0.1:8710/mcp, empty = no brain tools) · `HUB_WORKER_MAX_TURNS` (12) ·
`HUB_WORKER_MAX_BUDGET_USD` (0.50; the SDK's cap is a client-side estimate that can overshoot: leave headroom) ·
`HUB_WORKER_TASK_TIMEOUT_S` (900) · `HUB_WORKER_MAX_TASKS_PER_HOUR` (20) · `HUB_WORKER_MODEL` ·
`HUB_WORKER_CLAUDE_CONFIG_DIR` (ADR 0009: where the agent's own config lives) · `HUB_WORKER_TOKEN_FILE` (0600).

## Behaviour
claim (atomic; the loser of a race does nothing) → `busy "task <id>"` → agent → DM result →
`update_task completed (result_ref hub:message:<id>)` or `failed <short code>` → `idle`. A restart first
processes the unread backlog, then long-polls with a cursor (the inbox read cursor is advanced so finished
work is not redone). On shutdown a running task is reported `failed worker_stopped`. More than
`MAX_TASKS_PER_HOUR` leaves the surplus unclaimed for another worker.

## Verify
`uv run pytest tests/mini_worker` (real in-process hub, fake agent runner). Live: with the plist installed,
post a task to `#work-queue` and watch it go busy → completed.

## Dashboard task board (TASK-020)
`/dashboard` shows tasks by A2A state (submitted, working, input_required, completed, failed, canceled) and the idle agents grouped with their machine. Drag a **submitted** card onto an idle agent (confirm dialog): the owner's session sends that agent a DM + mention ("Task <id> was assigned to you…", no task text, because the title is peer content) which wakes it through the normal wake path; the agent then claims the task itself (atomic). Refused when the task is no longer submitted, the agent isn't idle, or the agent isn't a member of the task's room. CSRF-protected like the pause button; audited as `dashboard.assign`.
