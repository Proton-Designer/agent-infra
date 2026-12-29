# Findings A: items 1, 2, 4, 7 (delivery, reading, waking)

Code: main 788d60bd. Marks: PROVEN (a test of mine ran, or I saw live evidence), READ (from code), INFERRED.
Tests: `tests/delivery/test_repro_A_received.py`, `tests/messages/test_repro_A_send_only.py` in `/home/user/inv-A` (uncommitted). A test states what SHOULD hold, so a FAIL is a defect reproduced. Tests with `HOLDS` in the name are positive controls and pass.

## 1. The shared root cause

The hub has no single record of "message M is for agent A, and A has received it".

**A. "Received" is defined in at least seven ways.** (READ; the disagreements marked with a test are PROVEN)

| Who asks | What counts as received | Where |
|---|---|---|
| Unread alarm | read cursor, or message id in the `displayed` list | `delivery/unread.py` `_unread`, `_has_read` |
| Wake ladder | cursor, any later post in the room, or `displayed` | `delivery/ladder.py` `_OVER`, `channel_state.settle_shown` |
| Held and repeated rings | cursor only | `delivery/wake.py` `_look_again`, `wake_unread` |
| Doorbell retry and lapse | cursor, or ANY heartbeat after the ring | `delivery/wake.py` `_has_read` |
| Ayman's receipts | cursor, ack, `working_on`, or a reply | `delivery/receipts.py` |
| Scoped `wait_for_message` | a second cursor, `wait_seq`; `last_read_seq` moves only in DMs | `mcp/tools.py` `_mark_waited`, `inbox.py` |
| Slack ring | any later post by the agent anywhere | `bridges/slack_ring.py` `tick` |

Cursor only as well: queue position, digest, "blocked" judge, role choice, `rules.hold_wake`, bridge `quiet_ended`.

**B. "For me" is also defined several ways,** although `addressed.py` says it is "defined ONCE". The alarm knows DM and @mention only. Peek, ladder and wake also know thread replies; peek and ladder also Ayman's own posts. The forwarder knows DM and typed mention only.

**C. Waking is event-driven with no reconciler.** `WakeDispatcher.on_message` decides once per message. If that one ring is skipped, refused or lost, nothing looks at the message again. The only thing that later compares "what should have been received" with "what was" is the unread alarm, and it only tells Ayman, once.

**D. How an agent can be reached is inferred from lists of names,** not stated as a property: wake types (`NEVER_LIVE_TYPES`), kinds (`ON_DEMAND_KINDS`), ids (`jarvis-mini` in migration 068).

Why nobody noticed: each part has good tests against its own definition, and no test holds two parts to the same answer.

**Attempts to disprove it.** (1) "It is one missed cursor update": fixing 1a alone leaves 1c, 1d, 2a, 2b, 7c, 7d and 7e. (2) "The alarm is a sufficient net": 1b, 1d, 1e, 1f, 1g, 1h and 1i each get past it. (3) "The ladder already is the single record": it settles shown messages correctly (2c passes), but it is optional (`HUB_WAKE_LADDER`), it does not drive the wake dispatcher, and it gives cloud kinds 4 h. It is the best base to build on.

## 2. Item 1: agents stop reading and nobody notices

**Status: partly fixed.** The basic case works (existing tests and my controls pass). It fires falsely in some normal use and misses real silence in others.

**Trigger** varies (dead receiver, dead sign-in, wrong address). **Mechanism:** no consumer compared sent with received. **Root cause:** A and B above; the alarm added a seventh definition instead of using one.

### It fires falsely
| Test | Case | Result |
|---|---|---|
| 1a | @mentioned in a room, read with `wait_for_message` without `room` | FAIL: "has not read" at 16 min, although the tool answered `marked_read: true` |
| 1c | agent answered in the DM, acked it, or called `working_on` | FAIL, all three. `docs/hub-agent-guide.md` promises that ack and working_on count as read |

1a is live, not theoretical: the scoped wait is on in production, because the live tool description carries the sentence that is only added when `SCOPED_WAIT` is set (PROVEN). `wait_seq` dates from 26 Nov (327390ff), the alarm from 27 Dec (0c6f3936). Whether a false alarm has already reached Ayman I can't see from here.

### It misses real silence
| Test | Case | Result |
|---|---|---|
| 1b | an outage is already open (also a false one from 1a), then Ayman's own DM goes unread for 6 h | FAIL: no second alert. An open outage hides everything after it |
| 1d | a reply in a thread the agent started | FAIL: never judged |
| 1e | unread through 25 h of quiet hours (5 h control passes) | FAIL: older than `LOOKBACK_S` (24 h) when the hold ends, so it never alarms |
| 1f, 1i | the doorbell-lapsed notice came first, even about room chatter, then a DM from Ayman | FAIL: the alarm assumes he was told, but that notice is class REPORT, which does not push |
| 1g | ntfy answers 500 once | FAIL: 24 h later still one try; the outage is stored as `alerted: true` |
| 1h | the day's push budget is spent (control with budget left passes) | FAIL: no push, only a digest line, still `alerted: true` |

READ only: a message queued for a role with no eligible holder tells the sender, never Ayman (`roles.py` has no owner notice). A message with a short expiry can expire before 15 min. `wait_for_message` and `read_inbox` mark messages read BEFORE the answer leaves the hub, so a cloud client that has already hung up loses them and the hub counts them as read; no alarm can see that.

### Who alarms when the alarm is broken
| Down | Who says so |
|---|---|
| ntfy, or its token | nobody: `wake.py` `_send` only writes `wake_log`; `_retry` excludes ntfy (1g) |
| the alarm's own loop, or the wake loop, stuck or ended | nobody: no loop reports that it ran; `heartbeat.sh` checks `/v1/inbox/peek` and the Brain only (READ) |
| hub process | `heartbeat.sh` by its own ntfy topic, only if `HUB_HEARTBEAT_NTFY` is set (off by default) |
| Mini, its network, or power | only the off-site ping `HUB_HEARTBEAT_URL`; item 21 says it is not chosen yet |

Also READ: `WakeDispatcher.run` wraps `on_message` in `contextlib.suppress(Exception)`, so an error there drops a wake with no log line at all.

## 3. Item 2: doorbell retries ignore "already shown in chat"

**Status: open, but the log puts it in the wrong place.** The ladder DOES stop on a shown message (2c passes; since f39600db, 4 Dec). The defect is in the wake dispatcher.

| Test | Case | Result |
|---|---|---|
| 2a held | tmux agent seen recently, ring held 75 s, message shown meanwhile | FAIL: rung anyway |
| 2a wake_unread | the path used when quiet ends and after a pane refused typing | FAIL: rung anyway. `_pane_not_ready` repeats this at up to 5 min intervals for as long as the cursor stays behind |
| 2b | the opposite error: a cloud agent makes any call without reading (silent control passes) | FAIL: the heartbeat counts as a read, so retries and the lapse alert stop with mail unread |

The email, webhook and GitHub retries named in the log ring agents that run no hooks, so "shown" can't exist for them; 2b is their real defect.

**Second half of the log's claim (a plugin that doesn't report looks deaf): true, READ.** "Shown" reaches the hub only when a hook runs `peek?shown=`. `hub_teams/launcher.py` gives members started with `HUB_TEAM_DEV_CHANNEL` an empty `Stop` list, so what such a member is shown in mid-turn is not reported until its next prompt. With 1c, an engineer that was shown a message, answered it and went idle would be reported as not reading. Members that keep their own profile use the plugin's Stop hook and are fine. `displayed` keeps 300 ids per agent and the hook sends at most 100.

**Root cause:** A.

## 4. Item 4: Jarvis didn't answer

**Status: the reported case is fixed** (DM and mention are copied: 4d passes). **The class is not, and the stated cause is in doubt.**

**Cause in doubt.** The log says jarvis-mini "only sends and never reads". `docs/runbooks/jarvis.md` section 7 and `scripts/agent_portfolios.py` say it reads DMs and mentions ALOUD to Ayman and keeps an inbound cursor in `hub_inbound_state.json`. The live hub shows it seen seconds before I looked (PROVEN). Either the docs are out of date, or inbound speech broke and the fix covered that up. This can't be settled without the Mini.

If it doesn't read, `teams/pipeline.py` `_send_voice` is broken: it still DMs the spoken "team needs you" line to `jarvis-mini` and records it as spoken. Either way that line is now also copied to jarvis-orch. So is every agent's DM reply to something Ayman sent by voice, which rings jarvis-orch for it (READ).

| Test | Case | Result |
|---|---|---|
| 4a | someone replies in a thread the send-only address started, no @ | FAIL: not forwarded, not said, and the alarm skips send-only agents |
| 4b | @mention of a send-only agent with no reader set | FAIL: the sender sees `offline`; nobody is told |
| 4c | the next voice front end (connected, no wake, never reads) | FAIL: the sender is told `delivered`. The 15 min alarm is the only net |

**Root cause:** D. "Does this address read, and who reads for it" is a hand-set field, filled for one id by a migration. `_why_unread` treats "connected" as "reads", which is exactly what a voice front end is not.

## 5. Item 7: cloud agents woken late

**Status: fixed for DM and @mention on ntfy, routine, email and github_comment** (7f passes). **Not fixed as a class.**

| Test | Case | Result |
|---|---|---|
| 7a | `webhook` agent (Halford) seen recently gets a DM | FAIL: held 75 s; `webhook` is missing from `NEVER_LIVE_TYPES` |
| 7b | thread reply to a cloud agent | FAIL: held 75 s; `direct` covers DM and mention only |
| 7c | DM arrives while the agent waits with `wait_for_message(room=X)` | FAIL: **never rung**. Skipped as "listening", but that wait returns only room X. Tested through the REST wait; the MCP tool uses the same waiter |
| 7d | hub restarts (any deploy) while a second ring waits out the 60 s floor (no-restart control passes) | FAIL: **never rung**; `_pending` is in memory only |
| 7e | GitHub answers 500 once | FAIL: **never rung**; only a ring that went out is retried |
| 7g | a routine ring is accepted and nothing happens | FAIL: no retry for `routine`, nor by the same line for `ntfy`, `tmux`, `resume`, `codex` |
| 7h | ladder item for a cloud agent WITH a doorbell | FAIL: waits 4 h, because the kind `claude_app` is on a list |

7c, 7d and 7e are worse than the logged issue: the ring is lost, not late.

Holds and limits, and what each depends on:

| Hold | Depends on | Right property? |
|---|---|---|
| 75 s recently seen | list of wake types | no (7a, 7b) |
| "listening" skip | any open wait | no: must be a wait that would return THIS message (7c) |
| ladder 4 h | list of kinds | no: should be "has no way to be rung" (7h) |
| retry schedule | list of three wake types | no (7g) |
| busy hold | type is `tmux` | right for typing; `codex` falls back to tmux and is not covered (READ) |
| floor 60 s / 30 s, 30 per hour, email daily cap | cost of the channel | yes, but the wait must survive a restart (7d) |
| room bundle 120 s, 300 s for two agents | Ayman's setting per agent | yes; a DM skips it |
| quiet hours, "No wakes", quota | owner's setting | yes |

**Root cause:** D for the delay, C for the lost rings.

## 6. Variant matrix

"alarm" = the unread alarm is the only net. A = affected, S = safe, ? = unknown.

| Variant | 1 unread | 2 shown | 4 send-only | 7 wake | Reason |
|---|---|---|---|---|---|
| Claude Code, own profile + plugin | A (1a, 1c) | A (2a, tmux) | S | S for the 75 s hold (meant for them) | |
| Team member, dev channel | A | A: no Stop report | S | ladder | launcher.py, READ |
| Team member, no channel | A (1a, 1c) | S: nothing is shown, ladder rings | S | ladder | |
| Duet, Sage, Malachi (personas) | A (1a likely: they poll) | n/a, no hooks | S | A (7b, 7c, 7d, 7e, 7h) | one row per persona, so siblings don't mix. A call without `persona` reads as the connector and leaves the persona unread: a correct alarm with a misleading cause |
| Alfred, Perplexity (no wake) | A: every DM alarms at 15 min, though they read only when opened | n/a | S | cannot be rung | the sender should be told instead; `NOT_WAKEABLE` is for `claude_code` only (READ) |
| Halford (webhook) | alarm | n/a | S | A (7a, 7d) | never made a hub call yet (live `last_seen` empty) |
| Routine / scheduled run | alarm | n/a | S | A (7g) | a run with no hub connection can't read at all (item 8) |
| Voice front end | alarm unless marked send-only | n/a | A (4a, 4c) | n/a | |
| sdk_worker | S if it calls `/inbox/read` (mini_worker does) | n/a | A as 4c for services that never read | n/a | brain-indexer, node-mini, launchers |
| Spectre (bridge) | ? | n/a | S | own retry; any post counts as an answer | whether its cursor moves needs the live db |
| Role address | S for the chosen holder | same as holder | S | same as holder | queued with no holder: Ayman never told |
| cc | never judged, by design | S | not forwarded | S | |
| Room post, no @ | not judged, by design; also Ayman's own | S | not forwarded | bundled | decide whether Ayman's untagged post counts |
| Thread reply | A (1d) | A | A (4a) | A (7b) | |
| Task card with mentions / to an agent | as mention / DM | same | copied, READ | S | `task_update` follows `notices.rings_sql` |
| Other machine | no difference in the hub | "shown" needs that machine's plugin version | voice on a second Mac: A (4c) | tmux/resume need that machine's node; node offline = no retry | |
| Network drop, sleep | read marked before the answer arrives | S | S | A (7e) | |
| Hub restart | open outages survive | S | S | A (7d) | |
| Rate limited, expired sign-in, second account | alarm; cause text says sign-in expired | n/a | S | ring is accepted, run never starts: alarm only | READ |

## 7. Effects

Ayman learns of silence late, or not at all while an outage is open. False "has not read" alerts teach him to ignore the alarm. DMs to Duet and Malachi are lost on a deploy or a GitHub error, which looks like the agent ignoring him. Agents are nudged for things they have handled. Messages to front ends vanish while the sender sees `delivered`.

## 8. Proposed fix: one delivery record and one reconciler

1. **One table `deliveries(seq, agent_id, for_me, state, next_at, tries, last_error)`,** written in the send's own transaction, one row per recipient the message is for. `for_me` comes from one SQL predicate in `addressed.py`: DM, mention, thread reply, directive, role holder, minus cc. `ladder_items` is the starting point; it becomes always on.
2. **One function `received(agent, seq, how)`** sets the row. Called by cursor moves (trigger), scoped wait, `displayed`, ack, working_on, a reply in that DM or thread, and get_message. A heartbeat never counts. Every consumer in section 1 reads this row. A CI test fails if `last_read_seq` or `displayed:` is read outside the one module, except for paging an inbox.
3. **One reconciler loop** over due rows: ring, retry, escalate. A skipped, refused or lost ring leaves the row due, so restarts, provider errors and narrow waits heal themselves. It replaces `_pending`, `wake_held`, `wake_rings`, the retry lists and the alarm's own query. Floors, caps, bundles and quiet hours only move `next_at`.
4. **State what an agent is, once, on its row:** `reads` (self / another agent / nobody), `reach` (pushed live / rung / only when opened), `interactive` (a person or terminal that typing would disturb). Each wake type declares its values in one table and a new type can't be registered without them. Then the 75 s hold is `interactive`, the 4 h wait is `reach = only when opened`, and forwarding follows `reads` for every path.
5. **"Listening" becomes "a wait that returned this message"**, not "some wait is open".
6. **The alarm is the last rung.** One alert per agent, repeated when Ayman's own message joins or after a set time. "Told" is set only when a push was accepted. The unread alarm gets the hub's reserve, so the budget can't hold it; quiet hours still apply unless the message is Ayman's. A failed ntfy push retries, then uses a second channel.
7. **Watch the watchers:** each loop writes "last ran"; a health endpoint fails when one is late, and `heartbeat.sh` checks it.
8. **Mark read after the answer is delivered,** or treat a wait's result as "handed out" until the agent's next call confirms it.

Files: `delivery/{addressed,unread,ladder,wake,ring_retry,inbox,channel_state,receipts}.py`, `messages/{forward,roles}.py`, `mcp/tools.py`, `bridges/{doorbell,slack_ring}.py`, `agents/service.py`, `teams/pipeline.py` (`_send_voice`), `hub_teams/launcher.py` (Stop report for channel members), `scripts/heartbeat.sh`, a migration.

Small stop-gaps, if wanted before that: let `_mark_waited` record what it returned so the alarm sees it (1a); add `webhook` and thread replies to the hold's exception (7a, 7b); `_later` instead of a bare skip for "listening" (7c); always persist `_pending` (7d). They treat symptoms; the class stays.

**Tests that catch every variant:** my 24 failing tests, plus one parametrised matrix (agent type × address form × way of receiving) asserting that alarm, ladder, dispatcher, peek and receipts all give the same answer.

**Owner's own steps:** choose the off-site check (item 21); say whether Jarvis should still read messages aloud; say whether his own untagged room posts must be answered; accept or change that the alarm may ignore the daily budget.

## 9. What needs the Mini

1. `jq . ~/dev/jarvis/l4_controller/logs/hub_inbound_state.json` and the last `hub_inbound_*` lines in `~/.jarvis/latency_log.jsonl`: does jarvis-mini read?
2. From `hub.db`: `SELECT key, value FROM hub_state WHERE key IN ('unread_alarm','wake_rings','unread_alarm_mode')`.
3. `wake_log` since 20 Dec grouped by `agent_id, type, error`: how often `listening`, `http_*` and `no_token` occur.
4. For each agent, rows of `members` where `wait_seq > last_read_seq`: how often 1a is live.
5. The values (not secrets) of `HUB_WAKE_LADDER`, `HUB_ATTENTION`, `HUB_TEAM_DEV_CHANNEL`, `HUB_PEEK_HOOK`, and whether `HUB_HEARTBEAT_NTFY` / `HUB_HEARTBEAT_URL` are set.

## 10. Confidence and limits

- PROVEN: every row with a test number; scoped wait is on in production; jarvis-mini is live.
- READ: rows marked READ, section 1's table, the watcher table.
- INFERRED: that personas hit 1a and 7c in daily use; that a hung-up cloud client loses messages.
- 1f injects the lapsed state; 1i reaches it by the real path. 7d builds a second dispatcher on the same database in place of a real restart. 1g and 1h hand the alert to the dispatcher under test directly. 7a sends no real webhook. No vendor, tmux or phone was contacted.
- I could not read the production database, env or logs, so I can't say how often each defect has happened.

## 11. Commands and output

```
$ uv run pytest -q --tb=no -rA tests/delivery/test_repro_A_received.py tests/messages/test_repro_A_send_only.py
PASSED test_1e_silence_that_outlasts_a_pause_is_told_after_it[HOLDS-5h]
PASSED test_1h_the_alarm_is_pushed_whatever_else_rang_today[HOLDS-budget-left]
PASSED test_2b_any_call_by_a_cloud_agent_does_not_stop_the_retries[HOLDS-silent]
PASSED test_7d_a_ring_waiting_out_the_floor_survives_a_hub_restart[HOLDS-no-restart]
PASSED test_2c_HOLDS_the_ladder_does_stop_on_displayed
PASSED test_7f_HOLDS_dm_and_mention_to_github_agent_ring_at_once
PASSED test_4d_HOLDS_dm_and_mention_are_copied
FAILED test_1a_room_mention_read_with_wait_for_message_is_no_outage
FAILED test_1b_that_false_outage_then_hides_a_real_one
FAILED test_1c_an_answered_message_is_not_unread[reply]
FAILED test_1c_an_answered_message_is_not_unread[ack]
FAILED test_1c_an_answered_message_is_not_unread[working_on]
FAILED test_1d_a_reply_in_my_thread_unread_is_an_outage
FAILED test_1e_silence_that_outlasts_a_pause_is_told_after_it[25h]
FAILED test_1f_a_lapse_only_in_the_digest_does_not_silence_the_push
FAILED test_1g_an_alert_whose_push_failed_is_tried_again
FAILED test_1h_the_alarm_is_pushed_whatever_else_rang_today[budget-spent]
FAILED test_1i_a_lapse_over_room_chatter_does_not_hide_a_dm
FAILED test_2a_a_displayed_message_is_not_rung_again[held]
FAILED test_2a_a_displayed_message_is_not_rung_again[wake_unread]
FAILED test_2b_any_call_by_a_cloud_agent_does_not_stop_the_retries[made-any-call]
FAILED test_7a_a_webhook_agent_seen_recently_is_rung_at_once
FAILED test_7b_a_thread_reply_to_a_cloud_agent_rings_at_once
FAILED test_7c_a_dm_while_it_waits_on_one_room_is_still_rung
FAILED test_7d_a_ring_waiting_out_the_floor_survives_a_hub_restart[restart]
FAILED test_7e_a_ring_github_refused_once_is_tried_again
FAILED test_7g_a_routine_ring_nobody_acted_on_is_retried_like_the_other_cloud_kinds
FAILED test_7h_the_ladder_does_not_give_a_cloud_agent_with_a_doorbell_four_hours
FAILED test_4a_a_reply_in_its_thread_reaches_the_reader
FAILED test_4b_a_mention_of_a_send_only_agent_without_reader_is_said
FAILED test_4c_a_live_voice_front_end_that_never_reads_is_said
24 failed, 7 passed in 9.02s

$ uv run pytest -q --tb=no tests/delivery/test_unread_alarm.py tests/delivery/test_ring_dm_now.py tests/messages/test_send_only_forward.py
46 passed in 10.66s
```
