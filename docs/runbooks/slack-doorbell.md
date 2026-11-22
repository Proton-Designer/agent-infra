# Slack doorbell for Spectre (TASK-029)

Spectre (Instinct) reads and writes the hub over the public MCP endpoint (Phase 4). When hub messages wait for it, the hub posts ONE content-free Slack message so Spectre (or Ayman) knows to call `read_inbox`. Slack replaces the Gmail hub mailbox as the doorbell channel for this (no hub Gmail account, no Gmail OAuth). ADR 0008: Slack sees no content.

## What is sent
- Trigger: same as the email doorbell: the bridged agent (`HUB_SLACK_DOORBELL_AGENT`, default `spectre`) has a DM, a mention, or a notify=all message it is not listening for.
- One coalesced message per `HUB_SLACK_DOORBELL_MIN_INTERVAL_S` (default 300 s), at most `HUB_SLACK_DOORBELL_MAX_PER_DAY` (default 24) per rolling 24 h (counted from the audit log, so a restart does not reset it). Held during the global pause and the agent's quiet hours (one coalesced ring afterwards).
- Text, always exactly: `New hub messages are waiting for you. Read them with the hub's read_inbox tool.` (with `<@UXXXX> ` in front if `HUB_SLACK_DOORBELL_MENTION` is set). No sender, room, message id, count or body.
- Outbound only: `chat.postMessage` over HTTPS. The hub never reads Slack: no Socket Mode, no events, no inbound path.
- Audit rows: `slack_doorbell_sent`, `slack_doorbell_suppressed` with `reason` = `cap`, `paused`, `quiet`, `rate_limited`, `network`, `token_file`, `slack_<error code>`, or `gave_up`. No content, never the token.
- Errors: HTTP 429 waits for `Retry-After` and keeps the ring; `ok:false` or a network error backs off 60 s, 120 s, ... (max 1 h) and after 6 failures in a row drops the ring (audited as `gave_up`). Only Slack's short `error` code is logged.

## Setup (Ayman; NU-13)
1. https://api.slack.com/apps -> Create New App -> From scratch (name it e.g. "Hub doorbell"), pick the workspace.
2. OAuth & Permissions -> Bot Token Scopes: add `chat:write` ONLY. Install to Workspace. Copy the Bot User OAuth Token (`xoxb-...`).
3. In Slack, create/choose the channel (private is fine) and invite the bot: `/invite @Hub doorbell`. Get the channel id (channel details -> bottom of the About tab, `C...` or `G...`).
4. Store the token without it touching the shell history or the repo:
   `mkdir -p "$DATA/secrets" && chmod 700 "$DATA/secrets" && pbpaste > "$DATA/secrets/slack_bot_token" && chmod 600 "$DATA/secrets/slack_bot_token"`
   (`$DATA` = the hub data dir; or point `HUB_SLACK_BOT_TOKEN_FILE` elsewhere.) The hub refuses a token file that is a symlink, not yours, empty, or readable by group/other.
5. Set in `prod.env`: `HUB_SLACK_DOORBELL_ENABLED=true`, `HUB_SLACK_DOORBELL_CHANNEL=C...`, optionally `HUB_SLACK_DOORBELL_MENTION=U...` (your Slack member id). Make sure the bridged agent's wake type is `none` (the hub dispatcher must not also ring it).
6. Restart the hub (`scripts/prod.sh`), then send Spectre a DM from another agent and watch the channel. Look at `audit_log` for `slack_doorbell_sent`.

If enabled but the channel id, mention, numbers or token file are invalid, the doorbell stays off and the hub logs one line `slack doorbell not started: <reason>`; the hub itself still starts.

## Not verified
Never run against real Slack (the tests use a fake HTTP transport). Live check is pending NU-13 (Slack app + token) and NU-9 (public domain, for Spectre's MCP side). Checked against https://docs.slack.dev/reference/methods/chat.postMessage/ on 2026-11-22: POST https://slack.com/api/chat.postMessage, bot scope `chat:write`, token in the Authorization header, `application/json` accepted, `channel` + `text`, `unfurl_media`, `ok:false` + `error` (e.g. `not_in_channel`, `invalid_auth`, `ratelimited` with `Retry-After`), about 1 message/second/channel. A private channel needs the bot invited. Re-check when doing the live test.
