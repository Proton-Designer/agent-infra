# ISSUE-INVESTIGATION, eng1 half: delivery, wakes, data

By agent-hub-eng1, 2026-12-29. Investigation only: no code changed, live state not touched. Data: a `.backup` copy of hub.db taken
06:51Z, `~/Library/Logs/agent-infra/`, main `d0e7a699`, probes in my own worktree. Labels: **REPRODUCED** (I made it happen),
**DATA** (shown by live rows or logs), **CODE** (read, not run), **UNPROVEN**.

## Biggest risk
Every database read takes the same lock as writes, one stall of 5 s turns requests into 500s and drops wake ticks, and the log
then blames the last writer, not the holder (item 6). We would "fix" the ladder sweep and the fault would stay.

## 1. Agents stop reading and nobody notices; doorbell retries ignore "displayed"
1. **Status.** Unread alarm shipped and on (`8437fb21` + `7e675d5d`; hub_state `unread_alarm_mode=on`). Reach check still `shadow`.
   "Retries ignore displayed": fixed for the ladder (`channel_state.settle_shown`, called from `ladder.sweep`), not for the cloud
   retry ladder, where it cannot matter today (cloud agents report nothing displayed). The Log's "open" line looks stale.
2. **Root cause.** The hub's only proof of life was a send that succeeded. Remaining gaps (CODE, `hub/delivery/unread.py`):
   (a) only DMs and @mentions count, so work posted to a team room is never "unread"; (b) a message *displayed* counts as read, so a
   session that shows a push and then hangs is never reported; (c) only the last 24 h is examined when an outage is opened;
   (d) one alert per outage, never repeated; (e) `_said_elsewhere` suppresses the alarm when a lapse alert already fired;
   (f) **an outage opened while the mode was `shadow` never alerts after it is switched on** (raised by eng2, checked by me):
   `sweep` records it with `alerted: false`, and from then on the `if state:` branch only updates counts and `continue`s.
   **REPRODUCED** (probe: opened in shadow, switched on, swept at +2 h, +5 h, +20 h: no alert). **DATA:** live `unread_alarm`
   holds `alfred` (since 27 Dec 05:16Z) and `team-provisioner` (since 27 Dec 10:02Z), both `alerted:false`; mode set `on` 28 Dec
   05:55Z. So the Log's "first real alert is likely the team provisioner" will not happen. An outage closes only on a read, so a
   dead agent stays silent for good.
3. **Reproduction.** (f) run, above. (b) and (d) follow from `_unread`/`_shown` and `sweep`; not run.
4. **Variants.** Cloud agents (claude.ai, ChatGPT, Gemini, Muse): no displayed proof, so (b) does not apply; (a), (c), (d) do.
   Claude Code on either machine: all five. Send-only and `inbox_to` addresses are skipped by design. Personas are judged through
   their connector's sign-in. Network path makes no difference.
5. **Effects.** Ayman learns once that an agent is deaf; a hung-but-connected session can stay silent with no alert.
6. **Root fix.** Judge on *acted*, not shown: a directive/task DM with no read, reply or claim after N minutes alarms even if displayed;
   repeat the alarm daily while open; count task cards in team rooms. An open outage with `alerted: false` alerts once the mode is `on`. Tests: opened in
   shadow then switched on alerts; displayed-then-silent alerts; an open outage alerts again after 24 h. Turning reach check `on` covers wakes nobody has used lately.
7. **Files.** `hub/delivery/unread.py`, `tests/delivery/test_unread*.py`.

## 2. Duet silent 3 days; receiver hand-overs (Atlas, Sage, new sessions)
1. **Status.** Receiver replaced by Ayman 26 Dec. The class is partly fixed (item 1's alarm).
2. **Root cause (DATA).** `github_comment` wake is fire-and-forget: 88 posts with `ok=1` 23-26 Dec (17 more suppressed as
   recently_seen) while nobody listened. The listener is a subscription held by one chat session; nothing registers it with the hub,
   so a new or ended session changes nothing the hub can see. Told once: seq 6936, 24 Dec 04:35Z, "doorbell may have lapsed", to
   Ayman's system DM; the state machine allows one alert per lapse, then 2 more days of silence.
3. **Reproduction.** A wake target that accepts the POST and never reads is exactly the test hub's fake; not re-run here. The claim
   that the dead part was the receiver rests on Ayman replacing it (UNPROVEN beyond that).
4. **Variants.** Same for every doorbell without an end-to-end ack: GitHub comment (duet-persona, sage, malachi), email (alfred,
   halford), ntfy, routine, webhook, Slack. Not tmux doorbells (the host checks the pane) or channel push (displayed proof).
   Claude plan/account: a shared connector or a persona changes who reads, not this mechanism.
5. **Effects.** Days of backlog (553 messages per the Log), work waiting on an agent that will never come.
6. **Root fix.** Receiver handshake: each ring carries an id; the receiving session confirms it (a tool call) and a session that
   subscribes says so to the hub. No confirm after K rings = receiver dead: alert with repeat, and tell senders in the send result.
   Test: ring, no confirm, alert and `offline` delivery state; new session subscribe clears it.
7. **Files.** `hub/delivery/wake.py`, `unread.py`, `hub/mcp/tools.py` (confirm), runbook for each cloud doorbell.

## 3. Cloud agents woke late (75 s hold) and the 60 s floor
1. **Status.** Hold fixed (`c293234e`). Floor is a setting and still 60 s.
2. **Root cause (CODE).** A recent heartbeat meant "is listening" for agents that never listen between calls
   (`wake.py` `LIVE_GRACE_S`, now skipped for `NEVER_LIVE_TYPES`).
3. **Reproduction.** `tests/delivery/test_ring_dm_now.py` (in main).
4. **Variants (DATA, DMs since 27 Dec 19:10Z, time to first ring):** duet-persona 13 (9 within 10 s, 4 within 75 s), malachi 28
   (24, 4), sage 21 (21, 0); none above 75 s. The 10-75 s ones fit the floor. **Not fixed for:** webhook wakes (still held; none
   configured today), node wakes (codex), and room chatter and Ayman by design. Email floor is its own (`email_ring.MIN_INTERVAL_S`).
5. **Effects.** Up to 60 s extra on a burst.
6. **Root fix.** Add webhook to `NEVER_LIVE_TYPES`; keep the floor. Test: DM to a webhook agent with a fresh heartbeat rings at once.
7. **Files.** `hub/delivery/wake.py`.

## 4. Duet's scheduled run could not post (#7868)
1. **Status.** Open. Not reproducible from here.
2. **Root cause: UNPROVEN.** DATA: between 14:35Z and 16:52Z on 27 Dec the audit log has only reads from duet-persona's connector
   (briefing, list_rooms, get_history, one 404 for room "tenure"); **no send attempt reached the hub**, refused or not. Its post
   arrived 20:05Z. So the block is before the hub. Likeliest: an unattended claude.ai run may not use write tools without approval
   (vendor behaviour, not checked). Not a hub permission: the same connector posted later.
3. **Reproduction.** Needs a claude.ai scheduled task on Duet's account: ask it to post one line, then compare audit rows.
4. **Variants.** Possibly every scheduled/unattended cloud run (claude.ai routines, ChatGPT tasks); not Claude Code.
5. **Effects.** Results are held until a person opens the chat.
6. **Root fix.** First reproduce. If it is the approval gate: connector instructions/setting for the run, and a hub-side watch
   "scheduled agent called briefing but sent nothing" is not reliable, so prefer the vendor setting.
7. **Files.** Probably none in the hub; `docs/40-agent-integrations.md`.

## 5. Duplicate pings, noise, false "N for you", "forgotten card"
### 5a. Owner pushes twice
1. Fixed `61f504ee`. 2. One event had two subjects. 3. Not re-run. DATA: since 28 Dec 08:00Z the repeated texts to Ayman are distinct
events (3 MacBook recoveries; loop-breaker notices with different chain keys, all Tenure agent pairs). 4-5. They still read as
repeats. 6. Group loop-breaker notices per pair per day. 7. `hub/limits/`, `hub/messages/system_posts.py`.
### 5b. False "hub: N for you" (REPRODUCED from live data)
1. **Open.**
2. **Two causes.** (i) *Two definitions of "for me".* `peek` (Stop, prompt and tool hooks) counts `ayman OR addressed`; the idle waiter
   reads `/v1/inbox?mentions_only=true`, which also includes every message in rooms where the reader hears everything
   (`inbox.py` `hears_all_sql OR addressed_sql` vs `peek_counts` `mine`). `hub/delivery/addressed.py` says they cannot disagree.
   (ii) *Race with the push.* "Already shown" is read from the transcript; a message pushed in the same burst, or while another is
   being processed, is not there yet, so it is counted and then shows up as "[already pushed]" in read_inbox.
3. **Reproduction.** On a copy, eng1's cursor at 9104: waiter returns #9105 and #9107, peek counts 1 (#9107 is a card for eng2).
   Live: nudge "1 for you" at 06:51:10Z; #9105 was in the transcript, #9107 was pushed at 06:51:06.876Z. Nudge at 06:50:18.324Z:
   #9101/#9102 were pushed at 06:50:18.077-.400Z and written after the hook ran.
4. **Variants.** Claude Code only (hooks), both machines; worse for channel sessions and busy rooms. Cloud agents: no hooks.
5. **Effects.** A wasted turn each time; agents learn to ignore the nudge.
6. **Root fix.** One server count used by all three hooks (the waiter asks `peek`), and the hub, which knows what it pushed seconds ago,
   holds those out for a short settle window. Test: room post addressed to another agent gives 0 on both paths; push then immediate
   peek gives 0.
7. **Files.** `integrations/claude-code/plugin/scripts/hub_hook.py`, `hub/delivery/inbox.py`, plugin version bump (sessions reload).
### 5c. "Forgotten card" while waiting in the test queue
1. **Open** (CODE). 2. `hub/teams/forgotten.py` `scan`: no open turn and no recent activity = forgotten; a queued or background
   `agent-job` is neither. 3. Not run. 4. Any agent with long background work, any team. 5. Wasted lead turns. 6. `agent-job` reports
   running/queued jobs per agent to the hub; scan skips them (bounded, e.g. 2 h). Test: card with a queued job is not flagged.
   7. `hub/teams/forgotten.py`, `hub_teams/jobs.py`.
### 5d. Several agents ping about one email/event
Needs Ayman's "go" (Brain + Board: one owner per item). Not investigated further.

## 6. DB write lock: stalls, "wake ladder sweep failed", "wake tick failed", 500 on agent-cards
1. **Status.** Open. DATA: 2026-12-29 05:33:56-05:34:01Z, 10 log lines in 5 s naming `ladder.py:223 (sweep)`, one failed wake tick,
   one failed sweep. One incident, not ten. An earlier, far larger storm on 2 Dec (thousands of lines, many different sites).
2. **Root cause.** Structural (CODE `hub/db/conn.py`): one aiosqlite connection; `_reading` acquires the **write lock** for every
   read; a waiter gives up after 5 s and raises `ReadStalled` (HTTP 500 / skipped tick). `_writer` is set by `write()` and never
   cleared, so the message names the last writer even when a reader, or a queue of readers, holds the lock.
3. **REPRODUCED** (`scratchpad inv/stall.py`): with no write open, one slow read and, separately, eight short queued reads both log
   "a read waited ... for the write opened at (innocent_sweep)".
   What stalled on 29 Dec is **UNPROVEN**: the sweep's SQL takes about 20 ms on the copy; it happened during full test runs, and the
   Mini was at 9.3 of 10.7 GB swap with pressure "warn" at 06:51Z. Paging of the hub process is the likeliest cause, not shown.
4. **Variants.** Mini only (the hub). Every client on every network and vendor sees the 500 or the late wake.
5. **Effects.** 500s in the console and on API calls, a wake tick or ladder pass skipped (late rings).
6. **Root fix.** A separate read-only connection (WAL allows concurrent readers), so reads never wait on writers or each other;
   log the actual holder (read or write) and hold time; retry a skipped tick at once. Tests: slow read does not delay another read
   or a write; the message names the holder. Separately, memory pressure on the Mini is its own item.
7. **Files.** `hub/db/conn.py`, `tests/`.

## 7. Room addressing ON prerequisites; shadow data
1. **Status.** `shadow` live; ON blocked on three items.
2. **Root cause.** (i) `addressed.hears_all_sql`: in ON only Ayman-as-reader and DMs keep "hear all", so **Ayman's untagged post
   reaches no agent**. (ii) read cursors are one number per room (`mcp/tools.py` `_mark_read`: max seq shown), so a
   `mentions_only` read passes over what it did not return. (ii) happens **today** in rooms with notify `mentions` (#general, #ops),
   not only in ON. (iii) console shows no cc label.
3. **REPRODUCED** (probe tests): in `on`, Ayman's untagged room post is returned to no agent by `mentions_only`; after a
   `mentions_only` read that returned only the tagged message, unread is 0 although the untagged one was never shown.
4. **Variants.** All agent types that use read_inbox(mentions_only) or are rung; Ayman's console unaffected.
5. **Effects.** ON today would lose Ayman's words and silently mark messages read.
6. **Root fix.** Owner untagged posts ring as today; mentions_only never advances past an unreturned message; cc label. Tests are the
   two probes inverted. Shadow data: 275 `room.would_skip` rows since 28 Dec 23:36Z (by would-be-skipped agent: tenure engineer-1 99,
   engineer-2 91, tenure lead 32, eng3 6, others fewer), and **no untagged post of Ayman's** in that window, so the data says nothing
   about (i). Review it with a day that includes his posts.
7. **Files.** `hub/delivery/addressed.py`, `inbox.py`, `hub/mcp/tools.py`, console chat template.

## 8. MacBook machine_silent alerts
1. **Status.** Open. DATA: 45 silence notices to Ayman's system DM, all MacBook, 29 since 23 Dec (my count; the card says 58, which
   may count pushes or the #ops lines). Of the 45: 13 recovered within 10 min of the alert, 15 within 1 h, 12 in 1-6 h, 5 longer.
2. **Root cause (CODE `hub/machines/vitals.py:44`).** Any host silent 60 min is an incident, class INTERRUPT. A laptop asleep on
   battery is normal. That the MacBook was asleep each time is **UNPROVEN** (no sleep log read; its last report says battery).
3. **Reproduction.** Set the macbook row's `last_report_at` 61 min back in a test hub: the alert fires (rule has no host condition);
   not run.
4. **Variants.** Any roaming or battery machine; also off-network (Tailscale down) with the laptop awake. Mini: a real outage.
5. **Effects.** Interrupting pushes about nothing; he learns to ignore the one that will matter.
6. **Root fix.** A machine has a kind: always-on (alert as now) or roaming (no push; shown on Machines; alert only if it has work
   assigned to it, or was silent while on AC and awake). Test per kind. Reporter could send a "going to sleep" mark.
7. **Files.** `hub/machines/vitals.py`, the reporter, `tests/`.

## Summary
Reproduced: 1(f) shadow outages never alert, 5b false counts (live data), 6 misattributed stall message, 7(i)(ii) room
addressing. Data plus code: 2, 3, 8. Unproven, each needing a step: 4 (a scheduled claude.ai run), 6's trigger, 8's sleep.
Probes were temporary files, not committed; copies in eng1's session scratchpad `inv/`.
