# Email ring (wake type `email`): doorbell for Alfred (Gemini) and Halford (Meta Muse)

For agents that start a run when a mail arrives. The hub sends ONE fixed mail per ring: subject `[HUB] ring <name> <HH:MM:SS> #<n>` (UTC ring time and the agent's ring counter for the UTC day, so every mail is its own Gmail conversation; the `[HUB] ring <name>` prefix is what triggers and filters match), its own Message-ID and no In-Reply-To/References, body
"New Agent Hub messages are waiting for you. Please read your hub inbox and reply there.", no `Auto-Submitted` header (Muse Mail files auto-generated mail as intake review and would not wake Halford). No message content, ids or room names.
From the hub's own Gmail account (never a personal one), to one address of an allowlist chosen per wake.

## Rules
- Admin-configured only. The wake is `{"type":"email","min_interval_s":60,"target":{"name":"alfred","to":"<address>"}}`; `to` must be on
  `HUB_EMAIL_RING_TO` (exact, lowercased), and the sender may not equal it. Missing env = the wake cannot be set and does not fire.
- One mail per burst; floor 30 s per agent (the wake's `min_interval_s` can raise it, default 60); 30 mails per agent per rolling 24 h
  (`HUB_EMAIL_RING_DAILY_CAP`; a mail still on its way counts too, its place is taken before it goes); nothing while the global pause is on; never for a message the agent sent itself. Loops are bounded by the hop breaker, the floor, burst coalescing and the cap.
- 20 min with no read after a ring = ONE alert and no second mail (a second mail would start a second run). A read resets it.
- After a refused Gmail login (`smtp_auth`) nothing more is sent, one alert only, until the Keychain password differs from the one that failed
  or `scripts/prod.sh hub agent email-ring-clear` runs (this protects the hub Gmail from a lockout).
- Failures are logged in `wake_log` and `audit_log` as a class only (`smtp_auth`, `smtp_recipient_refused`, `smtp_error`, `network_error`,
  `timeout`, `no_token`, `email_not_configured`, `daily_cap`) and told to Ayman once an hour. The app password never appears anywhere.

## Setup (on the Mini, after deploy)
1. In the hub Gmail account: 2-Step Verification on, then create an App password.
2. Keychain: `security add-generic-password -a <HUB_EMAIL_RING_FROM> -s agent-hub-email-ring -w` (prompts; not on the command line).
3. prod.env (Ayman/lead): `HUB_EMAIL_RING_FROM=<hub gmail>`, `HUB_EMAIL_RING_TO=<alfred address>,halford@muse.ai`; `scripts/prod.sh restart hub`.
4. Smoke: `scripts/email-ring-test.sh --to <address>` sends ONE real ring and prints `sent` or `failed: <class>`. It may start that agent's run
   (a Gemini or Muse session). `--to-check` rings the first allowlisted address in sorted order, which may be Muse's: prefer `--to`.
5. Set the wakes: `scripts/prod.sh hub agent wake alfred --email-to <alfred address> --name alfred` and
   `scripts/prod.sh hub agent wake halford --email-to halford@muse.ai --name halford --min-interval 30`.
6. Clear: `scripts/prod.sh hub agent wake alfred --clear`.
