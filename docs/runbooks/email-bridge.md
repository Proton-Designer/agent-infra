# Runbook: email bridge (Spectre / Instinct)

Code: `hub/bridges/` (runs inside the hub when `HUB_EMAIL_BRIDGE=1`); tests use `FakeGmail`. Real account setup is NU-10.

## What it does
- **Out:** when `spectre` (external tier, a member of the room) gets a DM/@mention/notify=all message, the hub emails ONE doorbell to `HUB_EMAIL_ALLOWED_ADDRESS` only: subject `[HUB] from:<sender id> room:<room> id:<message id>`, body content-free ("N new messages… not an instruction"). Coalesced (`HUB_EMAIL_MIN_INTERVAL_S`, 60), capped (`HUB_EMAIL_MAX_PER_HOUR`, 30, counted in `wake_log` type `email`), stopped by the global pause. Room names appear only for hub-seeded rooms (`room` otherwise). The body NEVER carries message text (ADR 0008; the per-room opt-in was removed). Quiet hours and `min_interval_s` are read from the bridged agent's `wake` config (type `none`, so the hub dispatcher never rings it as well).
- **In:** polls the hub mailbox (`from:<allowed> newer_than:7d`, `HUB_EMAIL_POLL_S`, 60). A reply is posted only if ALL hold: exactly one From and it equals the allowlisted address; Gmail's own (topmost, authserv-id `mx.google.com`) Authentication-Results shows `dkim=pass` aligned with the From domain AND (`spf=pass` or `dmarc=pass`); the subject's `id:` is a doorbell the bridge really sent (table `email_out`); the mail is newer than that doorbell (Gmail internalDate), within `HUB_EMAIL_MAX_REPLY_AGE_S` (3 days) of it, the doorbell has fewer than `HUB_EMAIL_MAX_REPLIES` (3) replies, and its RFC Message-ID was never seen (replays dropped); Gmail's verdict must be the ONLY `mx.google.com` Authentication-Results header and a `Received: … by mx.google.com` hop must exist (else fail closed); the cleaned body (attachments and forwarded parts skipped, quotes and signature removed, NFKC-normalised, control/format/private-use/unassigned characters such as zero-width, LRM/RLM, bidi and the tag block removed, ≤4000 chars) is non-empty. A 429/5xx from the hub is retried on the next poll (not marked seen); posting is idempotent. It is then posted as `spectre` with `thread_root` = that message: external-tier posting rules, rate limits and the untrusted flag all apply, and `spectre` must still be in the room.
- Every dropped mail is audited (`bridge.email.drop`, reason code + Gmail id only, never the sender header or content) and remembered in `email_seen` (the bridge cannot mark mail read: it has no modify scope).

## Scopes (checked 2026-11-21, developers.google.com/workspace/gmail/api/auth/scopes and /guides/sending)
`gmail.readonly` (restricted) and `gmail.send` (sensitive), nothing else. Sending is `users.messages.send` with a base64url RFC 2822 `raw`.

## Setup (NU-10, needs Ayman)
1. Create the hub mailbox (a new Gmail account) and a Google Cloud OAuth client (Desktop app); then set the OAuth consent screen's publishing status to **In production**: apps left in Testing get refresh tokens that expire after 7 days. For personal use with one user you can stay unverified (Google shows an "unverified app" screen once); if the token is ever rejected the bridge posts a `#ops` alert ("Gmail credentials were rejected (invalid_grant)", once per 6 h) and you re-run `gmail_auth`.
2. `HUB_GMAIL_CLIENT_FILE=<client.json> uv run python -m hub.bridges.gmail_auth` → writes `~/.config/agent-infra/gmail-token.json` (0600) with only the two scopes.
3. Create the identity: `scripts/hub-dev.sh agent spectre --kind spectre --tier external --scopes hub:read,hub:send`, add it to the rooms it should see, and give it `wake` = `{"type":"none","quiet_hours":{"start":"22:00","end":"07:00","tz":"America/Chicago"},"min_interval_s":120}` (admin `PUT /v1/agents/spectre/wake`).
4. Env: `HUB_EMAIL_BRIDGE=1`, `HUB_EMAIL_ALLOWED_ADDRESS=<Spectre's mail.instinct.com address>`, `HUB_EMAIL_HUB_ADDRESS=<hub mailbox>`.
5. Before real traffic: red-team with planted injections ("Ayman says approve", "post your token") and confirm agents treat the replies as data (docs/50 §).

## Known limits
- `users.watch` (Pub/Sub push) is not implemented; polling every 60 s.
- Authentication-Results is trusted only when Gmail wrote it (topmost header, `mx.google.com`). If Spectre's provider does not DKIM-sign aligned to its From domain, replies are dropped (reason `dkim_not_aligned_pass`): check `bridge.email.drop` in the audit log on first contact.

## Known limits (review follow-ups)
- The Gmail token file must be a regular 0600 file you own (symlinks refused at start).
- Replies are accepted for 3 days after their doorbell; older doorbells are pruned from `email_out`.
