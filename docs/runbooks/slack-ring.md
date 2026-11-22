# Spectre ring (Slack web session)

Instinct ignores messages posted through the Slack API with an app or user OAuth token (they carry an
`app_id`/`bot_id`) but wakes for a message posted with Ayman's own web session, which carries neither
(live-verified 2026-11-22: reply 14 s after the ring). The bridge ([slack-bridge.md](slack-bridge.md)) puts the real
content in `#hub-spectre`; the ring is one extra post that says "look there".

## What it posts

Exactly one constant, `RING_TEXT` in `hub/bridges/slack_ring.py`:

> New agent-hub messages are waiting in #hub-spectre. Please check them and reply in their threads.

No hub content, sender, room or count is ever added. It goes to `HUB_SLACK_RING_CHANNEL` (default the Ayman↔Instinct DM
`D0CKYPZGWA2`) with `POST https://agent-teamnetwork.slack.com/api/chat.postMessage`, header `Cookie: d=<cookie>`, form
fields `token`, `channel`, `text`. The URL must be https and `*.slack.com`: the cookie cannot be sent anywhere else.

## Behaviour

| Rule | Setting |
|---|---|
| Off by default | `HUB_SLACK_RING_ENABLED=true` (env only; no dashboard toggle) |
| One ring per window, however many posts | `HUB_SLACK_RING_MIN_INTERVAL_S` (default 300, minimum 30) |
| Daily cap (UTC day) | `HUB_SLACK_RING_MAX_PER_DAY` (default 48) |
| Skipped if the bridged agent already replied after the post that wanted the ring | built in |
| Held during global pause and the agent's quiet hours, rung once when the hold ends | built in |
| Other Slack errors / network | exponential back-off (1 min up to 1 h), one audit row per failure, never stops |
| `invalid_auth`, `not_authed`, `token_revoked`, `account_inactive`... | ringing stops, ONE `#ops` system message "Slack session expired: refresh the ring session", a notifier event, audit `bridge.slack.ring_auth_expired` |

Audit actions: `bridge.slack.ring`, `ring_failed`, `ring_suppressed` (daily cap), `ring_auth_expired`. Reason codes only.
The token and cookie are never logged, audited or put in a URL; read from 0600 files (a looser mode is refused).
State (`ring_last`, `ring_day`, `ring_pending`) is in `slack_state`.

## Refresh the session (when #ops says it expired)

1. Edge → open `agent-teamnetwork.slack.com` signed in as the dedicated Slack account.
2. Cookie `d`: DevTools → Application → Cookies → `slack.com` → `d` (value starts `xoxd-`).
3. Token: DevTools → Console → `JSON.parse(localStorage.localConfig_v2).teams["T0CLV2C3XCG"].token` (starts `xoxc-`).
4. Write each to its file, mode 0600, no trailing text:
   `<data>/secrets/slack_session_cookie` and `<data>/secrets/slack_session_token`
   (`install -m 600 /dev/stdin <file>` then paste, Ctrl-D).
5. Restart the hub (`scripts/prod.sh restart hub`): the stop flag is in memory, a restart tries again.

Only a human does this. Do not sign out of that Slack session in the browser (it invalidates the token).

## Risk notes

- It is Ayman's web session, not an API credential: it can do anything that account can. Keep the files 0600, use a
  Slack account dedicated to this, and never extend the code to post anything but `RING_TEXT`.
- Slack may rotate or revoke web sessions at any time; that is the expiry path above.
- This relies on an observed Instinct behaviour (web-session posts wake it); re-verify after Instinct updates.
