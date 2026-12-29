# Review 1: items 1, 2, 4, 7, 10, 11, 12

Re-run on main 788d60bd: A 24 failed / 7 passed, C 28 failed / 10 passed. My tests (uncommitted): `inv-A/tests/delivery/test_review_1_{attention,rings}.py`, `inv-C/tests/claude_code/test_review_1_channel.py`, `inv-C/tests/teams/test_review_1_pushes.py`. Prototype: scratch copy `/home/user/rev1-proto`, diff in `review-1.patch` there. Not for merging.

## 1. The four questions

### Is a `deliveries` table plus reconciler needed? No, not for these defects.
I built the small version: one predicate over stored data (`received.py`, 35 lines: read cursor, `wait_seq`, `displayed`, ack, working_on, an answer in that DM/thread), used by the alarm, held rings, `wake_unread` and retry/lapse; waiting rings kept in the existing `wake_held`; passing send errors retried; "listening" looked at again. About 155 changed lines, no migration.

| A's 24 failures | Result |
|---|---|
| 17 | pass unchanged |
| 7c, 7d | behaviour fixed. A's tests also assert internals (`_pending`, exact log rows); my behaviour-only versions fail on main and pass here |
| 1h, 4b, 4c, 7g, 7h | not covered: policy or behaviour that existing tests pin (section 2) |

Existing suites (delivery, messages, bridges): 795 passed on main, 791 on the prototype. The four: one pins the lapse mute (must change), one counts callers in the source, two are test artefacts. After one later small change I re-ran only the wake, alarm, webhook and attention files (same four).

The table would be a second copy of state for the same coverage. Two things the small version does **not** solve:
- `displayed` keeps 300 ids per agent, so a long unread backlog that was shown could still look unread (READ).
- Mail marked read before a hung-up client received it (A's fix 8). Nor does the table.

I would add a stateless sweep (not built): each minute, open direct mail with no `wake_log` row since it was sent goes to the existing `wake_unread`. That also catches errors swallowed in `WakeDispatcher.run`.

### Is "a heartbeat counts as read" deliberate? For the lapse alert yes, for retries no sign of it.
The wake.py header and `docs/runbooks/duet-doorbell.md` say it for lapse detection (62fac441). RING-RETRY (ecd350c1) reused the same function; its commit text speaks only of reading, and no test pins a heartbeat. So 2b STANDS for retries. The harm is smaller than stated: the unread alarm ignores heartbeats and still fires for a DM or mention (my control passes). Thread replies have no such net.

### Do 1f/1i hold with attention on? Yes, by the real path. The common Duet case is not affected.
| HUB_ATTENTION | Agent already lapsed over room chatter | Pushes for the lapse | Pushes for Ayman's own DM, unread 12 h |
|---|---|---|---|
| on | no | 0 | 1 |
| **on** | **yes** | **0** | **0** |
| off | yes | 1 | 0 |

For an ordinary fresh DM the alarm (15 min) comes before the lapse (45 min for GitHub rings), so he is told. So C's "that is the Duet case of item 6" is wrong. The hole needs an earlier lapse over something the alarm doesn't judge: room posts or thread replies. `test_the_doorbell_or_ladder_already_told_him` pins the mute; its premise is false with attention on. That attention is on live is from my task; I could not read it.

### Does "1 for you" replay with the plugin's channel on? Not normally, but yes in two cases.
| Case (all messages already read; transcript simulated) | Doorbell on main |
|---|---|
| Channel on, message shown | quiet |
| Channel on, 90 shown since the last ring | quiet |
| **Channel on, 130 shown since the last ring** | **"30 for you"** |
| **Channel on, message not pushed** (over 20 a minute, only counted) | **"1 for you"** |
| No earlier ring in this session | quiet |

Cause C missed: the doorbell saves its cursor only when it **rings**, while `shown_ids` returns the newest 100 ids. With a channel it rarely rings, so the cursor gets old and every shown message past 100 comes back. So 04f589cd (channels for the team) makes 12a rarer but not gone.

**Fix, tested:** two lines in `fetch_inbox`: with `mentions_only` and `since`, also require `seq > last_read_seq`. C's and my replay tests pass; all 212 tests in the hook, channel and inbox files are green. Server only, so old plugins benefit. A mention read with an unscoped `wait_for_message` still replays until `wait_seq` is counted too (READ).

## 2. Findings A

| Claim | Verdict | Evidence / correction |
|---|---|---|
| Root cause A (several meanings of "received") | STANDS | one predicate removed most failures |
| Root cause C (rings can be lost) | STANDS | 7c, 7d, 7e |
| Root cause D (lists of names) | STANDS WITH CORRECTION | real for 7a/7b; 7h, 4c are written decisions |
| 1a, 1d | STANDS | fix covers both |
| 1b | STANDS WITH CORRECTION | "no second alert in the same outage" is pinned. It hurts when the first alert was false or never pushed. Let Ayman's own message re-raise once |
| 1c | STANDS | likely live: fact 2 shows Malachi mostly calls get_history and send, and get_history doesn't move the cursor |
| 1e | STANDS, rare | needs a hold over 24 h |
| 1f, 1i | STANDS | above |
| 1g | STANDS, **wider than stated** | every ntfy push to Ayman is one try, not only the alarm: any DM ring lost on one 503 (my test) |
| 1h | STANDS WITH CORRECTION | documented budget policy. **Ayman's own message is exempt** (passes with budget 0 in quiet hours). His choice |
| 2a | STANDS WITH CORRECTION, near-latent | only a channel push can be "shown", and a live channel long-polls, so the ring is skipped as "listening" (control passes). Needs a channel that died after showing |
| 4: reported case fixed; cause in doubt | STANDS | runbook agrees with A |
| 4a | STANDS | small fix in `forward.py` |
| 4b | NOT PROVABLE as live | the known send-only agent has a reader; the sender is told `offline` |
| 4c | REFUTED as a bug | pinned: a connected agent "is left alone". |
| 7a | STANDS, latent | Halford shows no way to be rung today |
| 7b, 7c, 7d | STANDS | 7d matters most: every deploy can lose a ring |
| 7e | STANDS | but never retry `routine` |
| 7g | REFUTED for `routine` | even a refused fire is never retried, by a pinned test: "a retry would start a second session" |
| 7h | REFUTED as late waking | pinned: this ladder has no wake for cloud agents, only a Home card after 4 h; the alarm is at 15 min |

## 3. Findings C

**Item 10: root cause STANDS. Rows to correct:**
- "One dead agent, three senders = 3 pushes": REFUTED for production. With the real ladder and the unread alarm on, 1 push (15 min beats the ladder's 17.5). With the alarm off, 3.
- Machine alerts: fact 4 supports C. All 58 rows are the MacBook, none the Mini. "This machine may sleep" removes that class by itself.
- Overload hourly, second need on a card swallowed, 07:00 push for a need that ended, ask + block: STAND.
- Fix: `owner_events` is better justified than `deliveries`: open/closed is stored nowhere for these. But start smaller: the sleep flag; `release` drops closed needs; the block reason in the subject; repeats of a lasting alarm go to the digest.

**Item 11: STANDS.** The 403 is deliberate ("only from agents of the hub's own machines"). Switching off the vendors' own watchers is the real fix, and only Ayman can do it.

**Item 12a: STANDS WITH CORRECTION.** Two "should be 0" rows are wrong or need a decision:
- "DM displayed, new session": counting it is deliberate (`record_displayed`: "a new session of the same agent still learns of them"). The full `received` rule in the inbox broke three existing tests, one for exactly this. So `message_seen` must keep *shown* and *read* apart.
- "Mention in a muted room" is a policy choice.

**Item 12b: STANDS; the fix is too big.** 27 changed lines in `forgotten.py` with no new table (open question, quota hold, active child card, paused team or hub, the queue tickets beside `waits.jsonl`) make 6 of C's 7 failing tests pass and the existing card tests stay green. Left: blocking on a job, card, machine or date. That needs typed waits (item 19). Limits: it covers the hub's own host only, and excuses all of an agent's cards while one job waits. Flagging paused teams was deliberate: confirm.

## 4. What to ship, in order
1. Two lines in `fetch_inbox` (12a).
2. A lapse no longer mutes the unread alarm; Ayman's message re-raises an open outage; ntfy pushes to him are retried.
3. Keep every waiting ring in `wake_held`; retry passing errors except `routine`; look again after "listening".
4. The one `received` predicate in alarm, held rings, `wake_unread`, retry; thread replies and `webhook` ring at once; thread replies to a send-only address are copied.
5. Machine sleep flag; the 12b exclusions.
6. The stateless sweep and "last ran" marks for the loops.
7. `owner_events`, then typed waits with item 19. `deliveries` only if step 6 still shows lost rings.

**Risk in step 3:** a terminal agent that was listening is now looked at again after 75 s, so it can get a typed nudge it didn't get before. The busy check applies.

## 5. Still needed from the Mini
Values of HUB_ATTENTION and `room_addressing_mode`; `wake_log` counts of `listening` and `http_*`; the lead's `.since` file against its newest read message.
