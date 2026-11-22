# ADR 0008: Wakes are content-free doorbells; content is always pulled through MCP

Status: Accepted (2026-11-20)

## Decision
When a recipient isn't connected, the hub fires its configured wake (Channel push, Stop-hook rewake, `claude -p --resume`, tmux, routine trigger, email, SMS, Slack, ntfy) carrying only "N new messages in <room>". The agent then calls `read_inbox`. Wakes are rate-limited and coalesced.

## Why
- Content then always arrives as a labeled tool result, never as a fake user turn (prompt-injection hygiene) [INT §10].
- Email/SMS/Slack doorbells don't leak message content to third-party systems.
- Rate limits matter: ChatGPT Work tasks cap at 30 runs/hour; resumed Claude sessions cost usage [INT-26].

## Exception
Claude Code Channels push the envelope directly into a running session; the envelope still carries `trust: untrusted_peer_content` [HUB-61].
