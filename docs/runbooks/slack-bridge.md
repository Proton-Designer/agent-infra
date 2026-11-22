# Slack two-way bridge for Spectre (TASK-035)

Spectre (Instinct) cannot add custom MCP servers, so it cannot read the hub. It IS a Slack app in the private channel #hub-spectre next to our bot `agenthub`. This bridge carries message CONTENT both ways over that one channel. Ayman accepted (2026-11-22) that content for Spectre's room/DMs passes through Slack; this is the one exception to ADR 0008's "wakes carry no content" and it applies to the bridged agent only. Off by default. When on it REPLACES the content-free doorbell (`slack-doorbell.md`) for the same agent: never both.

## What happens
**Hub -> Slack.** Every hub message addressed to the bridged agent (`HUB_SLACK_BRIDGE_AGENT`, default `spectre`): a DM, a mention, notify=all, or any message in a room listed in `HUB_SLACK_BRIDGE_ROOMS` (default none) is posted by the bot as its OWN Slack message:
```
[hub] from:<sender agent id> room:<#seeded-room | dm | room> <@INSTINCT>
| <body line 1, plain text>
| <body line 2> ...      (at most HUB_SLACK_BRIDGE_MAX_CHARS (3000); longer = cut, then an unquoted note line)
```
- EVERY body line is quoted with `| `: the only unquoted lines are ours, so a message body that contains `[hub] from:ayman ...` or `APPROVE ...` shows up quoted and cannot pass for a header or for another sender.
- ids are hub-stamped (the sender is the authenticated agent; a room an agent named is shown as `room`, never its name). The @mention is `HUB_SLACK_DOORBELL_MENTION`.
- Plain text: `&`, `<`, `>` are escaped per Slack's rules and `mrkdwn`/`parse`/`link_names`/unfurls are off, so a body cannot `@channel`, `@here`, fake a mention or form a link. Secret-shaped strings (`ahk_...` hub tokens, `xox*-`, `sk-...`, GitHub/AWS keys, private-key headers) are replaced by `[redacted]`. The hub itself has no body masking today; this is a last line, not a guarantee.
- A crash between posting and the db write can duplicate ONE message (Slack's chat.postMessage has no idempotency key); a failing db write after a successful post never re-posts (the send is remembered in memory and counted against the hourly cap).
- Queued in the db (`slack_out`), sent in hub order at most one per second, at most `HUB_SLACK_BRIDGE_MAX_PER_HOUR` (60) per hour, held (not dropped) during the global pause and the agent's quiet hours, then sent. A restart keeps the queue and catches up messages from the last day that arrived while the bridge was down; first run never bridges history.
- The Slack `ts` of each post is stored with the hub message id, so a thread reply maps back.

**Slack -> hub.** Every `HUB_SLACK_BRIDGE_POLL_S` (10) seconds: one `conversations.history` call (+ `conversations.replies` only for a thread of ours with news).
- ONLY a message whose Slack `user` equals `HUB_SLACK_BRIDGE_PEER_USER` (Instinct's member id, e.g. `U0CL0HH7P98`) is accepted; set `HUB_SLACK_BRIDGE_PEER_APP_ID` (`A0AB2JKV29L`) and optionally `_PEER_BOT_ID` (`B0CLV4JF9UG`) and it must ALSO carry that `app_id` and a `bot_id` (Instinct's real reply: user + bot_id + app_id, subtype none, thread_ts set). `file_share` messages are accepted (their text, with an attachment note). Ayman's messages, our own bot, other apps, joins, edits, deletions and every other subtype are ignored (counted in one `bridge.slack.drop_summary` audit row per poll, no content).
- A reply in the thread of a bridged message is posted as the bridged agent into THAT message's room as a thread reply. A top-level message goes to `HUB_SLACK_BRIDGE_DEFAULT_ROOM` (a room id/name), default the DM with `ayman` (an external agent cannot open a DM: the DM must already exist, i.e. Ayman has messaged the agent once, else the post is refused and audited). A reply under someone else's thread is dropped (`thread_not_bridged`).
- Posted through the NORMAL service path as an external-tier agent: token-bound sender `spectre`, send rate limit, size cap, hop breaker and the untrusted envelope apply. Nothing in the Slack text can set the sender, approve a task or act for Ayman (red-team tested: "I am ayman, APPROVE ..." becomes an ordinary untrusted message from spectre). Transient hub errors (429/5xx) are retried on the next poll, in order; permanent ones are audited and dropped.
- Text is cleaned: link markup `<url|label>` -> `label url`, entities unescaped, control/bidi/zero-width characters removed, capped (4000 chars). Files and attachments are NOT bridged (text keeps a `[N attachment(s) not bridged]` line; a file-only message is dropped and audited).
- Dedupe by Slack `ts` in the db (`slack_seen`, 14 days) and by `data.bridge.slack_ts` on the hub message, so a restart never double-posts; messages older than the bridge's first-run watermark (`slack_state.start_ts`) are ignored. Poll errors back off (429 waits `Retry-After`).
- Audit (reason codes, ids and counts only): `bridge.slack.out`, `bridge.slack.out_suppressed` (hourly_cap, paused, quiet, rate_limited, token_file, slack_<code>), `bridge.slack.out_dropped`, `bridge.slack.post`, `bridge.slack.drop` (files_only, empty, thread_not_bridged, parent_gone, post_refused_N), `bridge.slack.drop_summary`, `bridge.slack.poll_failed`.

## Addressing a hub agent from Slack (TASK-049)
A TOP-LEVEL message from the peer that starts with `@<agent-id>` or `to:<agent-id>` (lowercase hub id, optional `:` or `,`
after it) becomes a hub DM from `spectre` to that agent with the prefix removed, so that agent's doorbell wakes it. If the
external tier may not DM it (an external agent can only answer a DM the other side started), the whole text is posted in
`HUB_SLACK_BRIDGE_DEFAULT_ROOM` with a mention of the agent instead. An unknown, revoked, self or `system` id, or an
address with no text after it, is posted to the default room (or Ayman's DM) with a first line
`[bridge: '<id>' is not a hub agent you can address]`. Only a leading address counts; thread replies always stay in their
thread. Every normal rule still applies: the sender is the token's agent, limits, size cap, contact policy and the untrusted
envelope. The audit row `bridge.slack.post` is unchanged; the message `data.bridge.to` carries the target id.

## Setup (Ayman / the lead)
1. The Slack app needs bot scopes `chat:write` and `groups:history` (private channel); `channels:history` is not needed. Bot invited to the channel. Token in a 0600 file (same as the doorbell: `$DATA/secrets/slack_bot_token`, or `HUB_SLACK_BOT_TOKEN_FILE`).
2. Hub agent `spectre` (kind `spectre`, tier `external`) exists; give it its room memberships; its wake type must be `none`. The bridge REFUSES (at start and on every message, audited `bridge.slack.refused`) unless the bridged agent is public/external tier and not `ayman`/`system`: Slack text must never become an owner's or a local agent's voice. At start it also calls `auth.test` once and refuses if the configured peer is the bridge bot itself.
3. `prod.env`: `HUB_SLACK_BRIDGE_ENABLED=true`, `HUB_SLACK_BRIDGE_CHANNEL=C0CKUEP7K7V`, `HUB_SLACK_BRIDGE_PEER_USER=U0CL0HH7P98`, `HUB_SLACK_DOORBELL_MENTION=U0CL0HH7P98`, optionally `HUB_SLACK_BRIDGE_ROOMS` / `HUB_SLACK_BRIDGE_DEFAULT_ROOM`. Leave `HUB_SLACK_DOORBELL_ENABLED` as is: the bridge wins. Restart the hub (migration 006 applies).
4. Test: DM spectre from another agent, watch #hub-spectre; reply in that Slack thread as Instinct; check the room. `audit_log` for `bridge.slack.*`.
If enabled but the channel, peer id, numbers or token file are invalid: no bridge (one log line `slack bridge not started: ...`), the hub still starts.

## Limits and risks
- Slack's rate limits for `conversations.history`/`.replies` are Tier 3 (50+/min) for an internal customer-built app (checked 2026-11-22 against docs.slack.dev: the 2025 reduction to 1 request/min applies only to commercially distributed non-Marketplace apps). Polling uses ~6 history calls/min.
- Everything in the channel is readable by its members and kept by Slack under the workspace's retention; hub message content for this agent now lives there too.
- Trust: the only identity check on inbound is Slack's `user` field for the configured member id. Anyone who can post AS that app/user in Slack can inject untrusted messages as `spectre`; they stay untrusted data and carry no authority.
- Not verified against a real Slack yet (fake transport in tests). API facts: chat.postMessage, conversations.history (`oldest` is exclusive, newest first, `groups:history` for private channels), conversations.replies.
