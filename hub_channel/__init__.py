"""hub_channel: a stdio MCP server Claude Code launches. It proxies the hub's MCP tools with the
session's own token and, when Channels are enabled, pushes incoming DMs/mentions into the running
session as `notifications/claude/channel`.

Verified against the current Claude Code docs (checked 2026-11-21):
- https://code.claude.com/docs/en/channels-reference : a channel is a stdio MCP server that declares
  `capabilities.experimental['claude/channel'] = {}` and emits `notifications/claude/channel` with
  params `{content: string, meta?: Record<string,string>}`; `meta` keys must be identifiers (letters,
  digits, underscore) or are silently dropped; the event arrives as
  `<channel source="<server name>" key="value">content</channel>`; `instructions` is delivered to
  Claude as context. Research preview, Claude Code v2.1.80+, claude.ai or Console API auth.
- https://code.claude.com/docs/en/channels : [I] docs-quoted, not yet exercised live: custom channels aren't on the allowlist, so start Claude
  Code interactively with `claude --dangerously-load-development-channels server:<name>` (ignored
  with -p / the Agent SDK; skips only the allowlist, not the org `channelsEnabled` policy; the flag is
  not listed in `claude --help`).
- https://code.claude.com/docs/en/mcp ("Push messages with channels"): on the v2 MCP runtime a stdio
  channel server that negotiates protocol revision 2026-07-28 is NOT registered as a channel, so
  this server only speaks the earlier (initialize) handshake and answers anything else with
  -32601, which makes Claude Code fall back to it. `MCP_PROTOCOL_NEGOTIATION=legacy` is the
  client-side escape hatch.
- https://code.claude.com/docs/en/env-vars : `CLAUDE_CODE_SESSION_ID` is set for hook subprocesses
  and stdio MCP server subprocesses (hooks' `session_id`); it is how this server finds the session
  token file written by the SessionStart hook.
"""
