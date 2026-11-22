"""mini-worker: an always-on Claude Agent SDK worker for #work-queue on the Mini.

Loop: long-poll the hub inbox (REST, with a seq cursor) -> pick up `task` messages from #work-queue
or DMs -> claim atomically -> busy -> run the agent with a MINIMAL tool set -> DM the result to the
poster, update_task completed/failed -> idle.

Verified 2026-11-21 against the Claude Agent SDK docs (code.claude.com/docs/en/agent-sdk, python
reference, github.com/anthropics/claude-agent-sdk-python):
- PyPI package `claude-agent-sdk` (Python >= 3.10, bundles the Claude Code CLI); `query()` yields
  messages ending in a `ResultMessage` (subtype success | error_max_turns | error_max_budget_usd,
  `total_cost_usd`, `num_turns`, `result`).
- `ClaudeAgentOptions`: `tools=[]` disables ALL built-in tools (`allowed_tools` only auto-approves;
  it does not remove tools), `mcp_servers` + `strict_mcp_config=True` (ignore project/user/plugin MCP
  config), `permission_mode`, `max_turns`, `max_budget_usd` (a client-side estimate that can
  overshoot: leave headroom), `disallowed_tools`, `setting_sources`, `cwd`, `system_prompt`.
- Terms: Anthropic does not allow third-party products to offer claude.ai login or subscription
  rate limits for agents built on the SDK: use API-key auth. For personal use on one's own machine
  subscription usage has covered the SDK / `claude -p`, but from 2026-06-15 SDK and `claude -p` usage
  on subscription plans draws from a separate monthly "Agent SDK credit" (support article
  15036540). Which to use is Ayman's decision: see NEEDS-USER (NU-W1).
Account independence (ADR 0009): the config dir and API key are configurable and nothing durable
lives in a Claude account.
"""
