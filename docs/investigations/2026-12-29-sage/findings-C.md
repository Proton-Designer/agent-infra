# Findings C: items 10, 11, 12 (duplicate pushes, several agents on one event, false "for you" and "forgotten card")

Code: main 788d60bd. Worktree /home/user/inv-C. Marks: PROVEN (run, or evidence seen), READ (code only), INFERRED.

## Short version
| Item | Log says | Real status | Root cause |
|---|---|---|---|
| 10 | fixed | **Partly.** The two pairs that were found are fixed. 5 more double-push shapes and 4 noise shapes reproduce (a sixth double, hub down, is read from code), and the same rule also swallows real news | A push has no event behind it. Each producer invents a text key; sameness is one hand-written pair plus a 60-minute clock. Nothing knows when an event starts, ends, or is caused by another |
| 11 | needs you | **Open.** Once on, the Board covers what the hub and local agents see. Cloud agents are outside it | Same as 10, across products: no shared identity for "this mail/event", and vendors' own agents notify him without passing the hub |
| 12a | open | **Open, cause found.** The exact symptom reproduces | The doorbell counts messages *after its own saved cursor*, not *unread* ones: what was read during the turn is announced again when the turn ends. Five separate "seen" marks exist, and counters pick different ones |
| 12b | open | **Open, cause found** | "Waiting" is only representable as blocked on an agent, team or Ayman. The sweep reads silence as forgetting |

**Shared cause.** The hub stores *messages* and derives *state* from them with timers (60 min dedupe, 3 h silence, saved cursors). It has no record of the thing itself: this event is open, this message is dealt with, this card waits for X. So it repeats itself and also misses things.

---

## Item 10. The same alert twice

### Status
- The fix 61f504ee holds for its two shapes: machine alert + #ops twin, and `needs-you:` + `input:`. PROVEN: `tests/messages/test_dedupe_owner.py` 4 passed; my control through the real `block` API pushes once.
- "Each event now has one name and reaches him once" is not true in general. PROVEN below.
- "Only real outages skip quiet hours" is not true: a sleeping laptop counts as an outage. PROVEN.

### How a push is decided (READ)
Every producer calls `system_posts.dispatch_owner / notify_owner / insert_shared` or is classed in `wake._owner_may` (hub/delivery/wake.py). `attention.judge` (hub/messages/attention.py:261) pushes unless an item with the same `subject_key` was pushed or queued in the last `DEDUPE_S = 3600` s. `_same_event` (attention.py:248) holds one hard-coded pair, needs-you/input. So uniqueness rests on hand-picked strings.

### Every producer of something for Ayman
"Push" = class interrupt, or question/decision with a ring or a deadline. `@hub` = also skips quiet hours and the daily budget.

| Producer | Subject key | Push? |
|---|---|---|
| teams/pipeline.py:740 card blocked on him | `needs-you:<card>` | yes |
| delivery/wake.py `_owner_may`, card goes input_required | `input:<agent>:<card>` | yes |
| teams/ask_owner.py:130 question | `ask:<ask id>` | yes |
| teams/permission_asks.py, phone permission prompt | `ask:<ask id>` | yes |
| attention.collect, terminal permission prompt > 2 min | `permission:<agent>:<since>` | yes |
| attention.collect, end of wake ladder | `stuck:<agent>:<sender>:<since>` | yes |
| delivery/unread.py:244 unread alarm and reach check | `unread:<agent>:<seq>` | yes (@hub if his message) |
| teams/reports.py:80 directive question / report | `<kind>:<agent>:<directive>` | yes |
| teams/delivery.py:664 directive not acknowledged | `directive:<id>` | yes |
| machines/vitals.py:145 machine silent / service down | `machine:<host>`, `service:<host>:<names>` | yes, @hub |
| machines/service.py:134 overload | `overload:<host>` | yes, @hub |
| oauth/service.py:428 app auto-approved | `oauth_auto_approve` (one key for all apps) | yes |
| oauth/service.py:688 connector cut off | `oauth-disconnected:<family>` | yes |
| wake.py:2075 Codex refused | `codex-auth:<agent>` | yes, @hub |
| insert_shared: public_exposure_failed, email_bridge_auth, slack_ring_expired, slack_reply_dropped, **slack_peer_changed** | `ops:<key>` | yes, @hub (default for any key not in SHARED_QUIET) |
| items/sender.py Board notices | `item:<push id>` | yes (when on) |
| scripts/heartbeat.sh hub down | none: own ntfy topic, outside the hub; recorded later as `hubdown:<time>` | yes, directly |
| items/sender.py QUIET_ID "Mini has gone quiet" | none: scheduled at ntfy; recorded later | yes, directly (when on) |
| pipeline._send_voice to jarvis-mini | none | spoken, second channel by design |
| hub_teams/supervisor.py `check_lost`, dialog alert | plain DM to him, `msg:<seq>` | no (report) |
| doorbell failed/lapsed, token rotation, revoked, loop breakers, brain notices, gates, identity restored, quota hold, digest, plan usage, reach result, selftest line | own keys | no (report) |

Channels: his only push channel is his own wake setting (ntfy). Slack and email bridges carry agents' messages; I found no path by which they push him hub alerts (READ). The console only lists. So duplicates come from producers, not from channels, except heartbeat.sh, the quiet push and the voice line.

### Reproduced (tests/teams/test_repro_C_10_owner_pushes.py; each asserts what should hold)
| One real event | What happens today | Mark |
|---|---|---|
| Card blocked on him and the same agent uses ask_owner for it | 2 pushes (`input:`, `ask:`). ask_owner takes no card id, so the hub cannot link them | PROVEN |
| Permission prompt asked on the phone, not answered in time, then shown at the terminal | 2 pushes (`ask:`, `permission:`) | PROVEN (needs HUB_PERMISSION_ASK_MIN on) |
| One dead agent, three senders | 3 pushes (`stuck:` per sender) | PROVEN with a stubbed `ladder.stuck`; its SQL groups by agent and sender (READ) |
| MacBook sleeps with two agents on it that have unread DMs | 3 pushes (`unread:` x2, `machine:`) | PROVEN |
| One card waiting on him, told by two agents within the hour | 2 pushes | PROVEN |
| Hub down | heartbeat.sh push, and the Board's "gone quiet" push 25 to 45 min later; neither knows of the other | READ |
| Overload that lasts 00:00 to 05:00 | 6 pushes at night: ALERT_REPEAT_S = DEDUPE_S = 3600, and @hub skips quiet hours | PROVEN |
| Card blocked at 02:00 (queued) and unblocked at 02:10 | still pushed at 07:01: `release` never asks whether it is still true | PROVEN at the attention level |
| Slack identity note marked "accepted" | his own notice is a report, but its #ops twin interrupts as @hub | PROVEN (class) |

**The opposite error, same root:**
| Event | Today | Mark |
|---|---|---|
| Card blocked for the API key, unblocked, blocked again 20 min later to approve a deploy | the second need is filed as "repeat": **no push** | PROVEN |
| Agent whose doorbell lapsed has an unread DM for 30 min | the unread alarm stays silent because the lapse "was already told", but a lapse is only a report: **no push at all**. That is the Duet case of item 6 | PROVEN with a constructed lapse state |

The last row matters for item 1: the unread alarm has a hole exactly where a cloud receiver dies. Please pass it to whoever owns item 1.

### The machine_silent pairs and the red-team line
- #ops, 23 to 28 Dec: 28 `machine_silent` lines; **14 fell between 23:00 and 07:00 Chicago**. 6 recovered within about a minute of being told, i.e. at the 60-minute mark. PROVEN from message ids 01MAGSN392AC0NCBJDYN87ZKDB to 01MAYAHDTHWSNZW1R4WCX6PDMA.
- Do they push him? Yes by code: interrupt + @hub, so at night too and outside the budget (PROVEN with a clock at 02:00). A silence must last 60 min before it is told, so the 60-min dedupe can never merge two of them. The #ops twin and the recovery do not push. Whether each reached his phone needs the live database.
- Notification-side cause: vitals.py uses one rule for every machine. A laptop is expected to sleep; the Mini is not. There is no notion of an expected state. (Why the reports stop is investigator E's.)
- `redteam-due FAIL` **does not push** (agent post in #ops = report; PROVEN), as long as HUB_ATTENTION is on. With it off, every #ops line pushes.
- Its cause: it has failed in every daily run since 18 Dec, the day after 72158672, and once before on 2 Dec. A target answering nothing exits 0, so silence is not the cause (READ, redteam-spectre.py:787). On 27 and 28 Dec `dod-check` passed minutes after `redteam-due` failed, and a real red-team FAIL report would turn dod-check red. So the run most likely **could not run** (exit 2, or a crash) and leaves no report, so the agent stays "missing" and is due again every night. INFERRED. redteam_due.py prints which agent and why, but selftest.sh's `item` sends that output to /dev/null, so nobody can see it.

### Root cause
- Trigger: two code paths notice one thing. Mechanism: different strings, or the same string more than an hour apart.
- Root: `dispatch_owner` accepts free text plus an optional `subject`. There is no event record with an identity, an open/closed state and a cause.
- Why nobody noticed: the fix was tested against the two shapes in the baseline, and `test_distinct_events_still_push_once_each` checks chosen strings, not producers.

Tried to disprove: does the wake dispatcher's own coalescing merge them? No. The first goes at once and the rest after the minimum interval, so his phone still buzzes twice.

### Variants
| Variant | State | Why |
|---|---|---|
| Mini / MacBook / new machine | affected | one silence rule for all hosts; a new host gets the outage class too |
| Cloud agent | affected | no machine, but `stuck`, `unread` and `oauth-disconnected` can each fire for one dead connector |
| Tailscale or network loss | affected | looks like machine silent plus unread per agent |
| Hub restart | mostly safe | told-state is in the database; vitals has 180 s grace. In-memory `_failed_logged` and ExposureWatch forget, so an exposure alert is said again after a restart (READ) |
| Hub down | affected | two direct pushes |
| DM / mention / room post by an agent | safe | always report, never pushes (PROVEN for a DM with the Board on) |
| Task card, question, permission, directive | affected | table above |
| Rate limit | safe for push | quota hold is a report |
| Second account / expired sign-in | affected | disconnect alert plus unread for the same agent (READ) |
| Voice | second channel | spoken line plus push. If migration 068 forwards jarvis-mini to jarvis-orch, that agent also receives it as work (READ) |
| Persona, Gemini, ChatGPT, Perplexity | affected | same as a cloud agent |
| Scheduled runs, sdk_worker, bridges | affected only through unread, stuck and their own error keys | READ |

### Proposed fix: one event table, no free strings
1. `owner_events(kind, entity, opened_at, closed_at, pushed_at, cause_id, last_seq)`, unique on (kind, entity) while open. Kinds are a closed enum in code: `card_needs_him`, `agent_not_reading`, `machine_down`, `service_down`, `overload`, `permission`, `app_access`, `exposure`, `hub_down`, `item`.
2. `dispatch_owner` for interrupt/question takes an `Event`, not a subject. The producer says `open(event)` and `close(event)`. **One push per open episode.** A new episode, or a new reason on the same card, pushes again. The 60-minute window goes away.
3. Causes: `agent_not_reading` under an open `machine_down`, `hub_down` or `app_access` of its connector adds a line, not a push. `stuck`, `unread` and `lapsed` become one kind per agent. A lapse can then never silence the alarm.
4. `ask_owner` and permission asks take an optional card id / the agent's open prompt and join that event.
5. `release` and `put_off` push only events that are still open.
6. Each machine has `expected: always_on | sleeps`. A `sleeps` machine is a report unless something waits for an agent there. An event that lasts is said once, then in the digest.
7. SHARED_QUIET inverted: a shared line pushes only if it is listed as an outage.
8. heartbeat.sh and the quiet push share one ntfy message id, so the second replaces the first.
9. `selftest.sh` keeps each failing item's last line in a local file, and the summary separates "could not run" from FAIL.

Files: hub/messages/{system_posts,attention}.py, migration, every producer above, hub/delivery/{unread,ladder,wake}.py, hub/machines/{vitals,service}.py, hub/teams/{ask_owner,permission_asks,pipeline}.py, hub/items/sender.py, scripts/{heartbeat.sh,selftest.sh}.

Tests that catch the class: a guard like the one for `INSERT INTO messages` that fails when anything calls dispatch_owner with a push class and no Event; a matrix test that runs every producer pair for one entity and allows one push; my 13 tests.

His step: say which machines may sleep.

Confidence: high on mechanism and root. Medium on how often each new pair happens live.

---

## Item 11. Several agents ping about one email or event

### Status
Open. The Board is merged and off. Existing cases for one mail seen by several agents, a gate change plus an agent's report, the same event on two calendars, and one item for invitation + call + recording: 9 selected cases passed. My tests are in tests/board/test_repro_C_11_same_event.py.

### What the Board covers once on, and what it does not
| Case | Result | Mark |
|---|---|---|
| The hub sees a mail or event itself | one item, one push | PROVEN |
| A local agent reports the same mail by id | joins the item, no second push | PROVEN |
| Any agent DMs him about it on the hub | no push | PROVEN |
| An agent uses ask_owner or blocks a card about the same item | **second push**: `ask:` is not tied to the item. Arguably a real question, but it should be one line | PROVEN |
| A cloud agent wants to report what it saw | **403** for public and external tier (owners/service.py:824). It cannot say "seen", nor learn that the hub has told him | PROVEN |
| Duet, Gemini, ChatGPT, Perplexity watch mail themselves and notify through their own apps | **cannot be covered**: nothing passes the hub | INFERRED: no hub interface exists for it, and no hub evidence shows their pings |
| Google's own calendar and mail notifications | the hub avoids repeating a Google reminder; it cannot stop Google's | READ |
| A second mailbox, Slack, iMessage | not collected: one Google sign-in per scope, `calendars = ("primary",)` by default | READ |
| Mini off | the hub is silent and vendor agents still ping: no duplicate, but nobody owns the item | READ |

### Root cause
Every watcher decides alone whether he knows. There is no shared "told" fact, and four of the watchers live in products the hub neither starts nor hears. The Board fixes the first half. The second half is a setting in each product, not code.

### By agent type
| Agent | State |
|---|---|
| Local Claude Code, lead, engineers, librarian, jarvis-orch | covered once on: rules plus report_item apply to them |
| Duet, Sage and other claude.ai personas; Gemini (Alfred); ChatGPT (Malachi); Perplexity | not covered: own schedule, own notifications, 403 on report |
| Voice (jarvis-mini) | send-only; speaks what others send |
| Spectre (bridge) | not covered: its own product |
| Scheduled runs on the Mini | covered if they use the hub; a direct ntfy call is caught by the hub's guard test only inside `hub/` |

### Proposed fix
1. Turn the Board on (already decided), after the other watchers are off. The runbook says so in step 6; make it a checklist on the Board page with one line per known watcher, and refuse "sender on" until he has ticked them.
2. Register watchers: a passport field `watches: [mail, calendar]` that he sets. The hub then shows "mail has 3 watchers" instead of nobody knowing.
3. Give cloud agents a write-only `report_item`: always answers "noted", never whether it was known (keeps today's privacy reason for the 403), limited by the existing budget.
4. `ask_owner` / block take an item id, so the question joins the item's event (item 10's table).
5. A one-line rule for every agent: "The hub tells Ayman about mail and calendar. Do not, unless he asked you for that one."

**His own steps, no code can replace them:** in Duet, Gemini, ChatGPT, Perplexity and Spectre, delete or pause the mail and calendar schedules and their notifications. Vendor pages exist for this ([ChatGPT scheduled tasks](https://help.openai.com/en/articles/10291617-scheduled-tasks-in-chatgpt), [Gemini schedules](https://support.google.com/gemini/answer/16316416)); I found them by search but did not read them, so exact menu names are unchecked.

Confidence: high on what the Board covers. Medium on which vendor agents really ping: I could not see it from the rooms I may read.

---

## Item 12a. False "1 for you"

### The exact symptom, reproduced
tests/claude_code/test_repro_C_12_for_you_hook.py runs the plugin's real script against a real hub:
1. An earlier doorbell saved its cursor (`<session>.since`).
2. A DM arrives; the prompt hook says "1 for you"; the lead reads it.
3. The turn ends. Stop hook: nothing waits (correct, `for_me = 0`).
4. The doorbell then says **`hub: 1 for you - call read_inbox`** and exits 2, which starts a new turn. read_inbox returns only `#ops: A machine is reporting again.` PROVEN.

Cause: `wait_for_messages` (hub_hook.py:2425) polls `/v1/inbox?since=<own cursor>`, and `fetch_inbox` uses `COALESCE(:since, last_read_seq)` (hub/delivery/inbox.py:95): **with a cursor, the read mark is ignored.** The only guards are "displayed by channel" and "announced", and `announce()` is called by the Stop and doorbell hooks, not by the prompt hook. The typed "Check your hub inbox" flow therefore always ends with a false ring. Old, since TASK-017 (Nov). It hits sessions without the channel hardest: eng1, eng2 and lead (item 13).

The #ops lines were never what was counted. System lines there count 0 in all eight counters (PROVEN), and no #ops line since 19 Dec addresses the lead. They are only what is left to see afterwards. **So "rooms that don't need replies" in the log is a wrong lead.**

That this path produced the 27 Dec instance is INFERRED. It matches every detail; the Mini's hook files would prove it.

### Eight counters, one inbox
From tests/delivery/test_repro_C_12_counters.py. Correct value in the second column; wrong answers in bold.

| Case | Should be | Hook peek | Doorbell, hub-wait, session start | wait_for_message | briefing | role load | unread alarm | queue position | blocked-in-command |
|---|---|---|---|---|---|---|---|---|---|
| one plain DM | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| 5 #ops lines, not followed | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 5 #ops lines, room followed | 0 | 0 | **5** | 0 | 0 | 0 | 0 | 0 | 0 |
| mention in a muted room | 0 (policy choice) | **1** | **1** | **1** | **1** | **1** | 0 | **1** | **1** |
| my own card in progress, nothing unread | 0 | 0 | 0 | 0 | **1** | 0 | 0 | 0 | 0 |
| mention that wait_for_message already returned | 0 | **1** | **1** | 0 | **1** | **1** | **1** | **1** | **1** |
| DM already displayed in the chat, seen from a new session | 0 | **1** | **1** | **1** | **1** | **1** | 0 | **1** | **1** |
| read mention on somebody else's backlog card | 0 | 0 | 0 | 0 | **1** | 0 | 0 | 0 | 0 |

Also PROVEN: with 25 old #ops lines and one new DM, the nudge says 1, but the `read_inbox` it asks for returns 20 #ops lines and not the DM (oldest first over all rooms; admission control off, as in the test).

Console: Needs-you, `unread` DMs and room badges are three further queries. They count for Ayman, not for agents, and leave out automatic senders (READ).

### Root cause
`hub/delivery/addressed.py` says these "can never disagree again". It unified **whom** a message is for. It did not unify **whether it is still waiting**. Five marks answer that separately: `last_read_seq`, `wait_seq`, `displayed:<agent>` in hub_state, the hook's `.since` file, and `.announced` / `.peek` files. Each counter picks its own, plus its own filters (rings_sql, notify, admission, expiry).
Not noticed: every test checks one counter, or one message never read between two hooks.

### Variants
| Variant | State |
|---|---|
| Claude Code without channel (team members, plugin sessions) | affected by the replay (same function for both) |
| Claude Code with channel | mostly safe: displayed ids are filtered; affected once the text leaves the transcript tail |
| Any machine, any network | same: files are per session. A lost `.since` file is safe (falls back to unread); a kept one replays |
| Hub restart, second account, new sign-in | same behaviour; new session with a kept pid file replays (READ) |
| DM / mention / thread reply | affected |
| Task card update | affected if it rings; routine ones are filtered |
| Room post in a team room | doorbell counts it, peek does not |
| cc | safe |
| Role address | arrives as a DM; `role load` disagrees after a wait_for_message, so work may go to the wrong holder |
| Cloud agents (claude.ai, Gemini, ChatGPT, Perplexity) | no hooks, so no replay; affected through briefing and wait_for_message |
| Voice, send-only, sdk_worker, bridges | voice: wait only. Others not nudged this way |
| Codex, webhook, email, GitHub rings | the wake dispatcher rings on `last_read_seq`, so no replay (READ); an agent that uses wait_for_message is still seen as unread |

### Effects
An extra model turn per false ring (up to 8 in a row, MAX_REWAKES), plan usage, and an agent that learns to ignore the nudge. wait_for_message users can raise the unread alarm for a mention they have already seen.

### Fix
1. One SQL view/function `waiting_for(agent)`: message, why it is mine, and `state` in {new, handed_over, displayed, read, answered}. All eight counters and the alarm select from it.
2. One table `message_seen(agent, seq, how, at)` replaces wait_seq and `displayed:`. wait_for_message, channel display and read_inbox all write it.
3. The doorbell asks the hub "anything waiting that is newer than what I announced?" (`since` AND unread). Small first step that kills today's symptom: `GET /v1/inbox?unread=1` = `seq > max(since, last_read_seq)`. The server change alone helps every old plugin if applied when `mentions_only=true`; check first that hub_channel's push may use it too.
4. The nudge names the call that shows it: `read_inbox(mentions_only=true)`, or read_inbox puts what is for me first.
5. briefing separates "waiting for you" from "your cards".

Tests: the table above as one parametrised test over all counters, plus the hook replay.

---

## Item 12b. "Forgotten card" while the test is queued

### Reproduced
tests/teams/test_repro_C_12_forgotten.py, with the real `agent-job` held by memory pressure as on 24 to 27 Dec. `agent-job status` shows the job queued for that agent; the sweep still sends "Forgotten card ...". PROVEN.
Cause: `forgotten.scan` (hub/teams/forgotten.py:38) flags `working` + no blocker + 3 h without a sign of life. The job's ticket names the agent but **no card**; it lives on the host; the one file the hub reads (`waits.jsonl`) is written only when a job ends.

### Every legitimate wait
| Waiting for | Flagged today | Mark |
|---|---|---|
| test/build/deploy queue | yes | PROVEN |
| his answer to ask_owner | yes | PROVEN |
| paused team | yes (scan includes `paused` on purpose) | PROVEN |
| whole hub paused | yes | PROVEN |
| agent held by its usage limit | yes | PROVEN |
| parent card whose child is being worked on | yes | PROVEN |
| another card, a machine, a date | yes; `block` refuses these kinds (422), so the reminder's own advice "block it" cannot be followed | PROVEN |
| running long job (not queued) | yes, if the turn ended and it runs over 3 h | READ |
| cloud job or routine | yes: no turn hooks, no sign of life | READ |
| agent, team or Ayman, set as a blocker | no | PROVEN |
| review, asked under 24 h ago | no; after 24 h "Review waiting" goes out even if the reviewer is paused, limited or offline | READ |
| approved, waiting for merge or deploy | no | READ |
| stopped team | no | READ |
| MacBook asleep with the holder on it | yes | READ |
| after a progress note | no for 3 h, then yes: a 9 h wait needs three notes | PROVEN |

It repeats every 12 h per card (REPEAT_S).

### Root cause
A card has no field for "waits for X until Y". The only typed wait is `task_blockers.on_kind in (agent, team, owner)`. Everything else looks the same as neglect, and the sweep guesses from silence. This is also behind item 19: a/b (nobody re-checks blockers) and c (parked work has nowhere to go).

### Fix: typed waits that end by themselves
1. `card_waits(card, kind, ref, since, expect_by, ended_at)`, kinds: agent, team, owner, ask, job, card, review, merge, deploy, machine, limit, time, cloud_run. `task_blockers` becomes three of them.
2. The hub opens and closes most by itself: ask created/answered; child cards; quota hold/release; team or hub paused; machine down; review; deploy.
3. `agent-job` puts the card on its ticket (from the branch binding, as hub-card does). The supervisor's 30 s machine report carries the queue: who, card, lane, position, held reason.
4. The sweep flags only a card with **no open wait**, or a wait whose target is gone or overdue, and says which. The clock starts when the last wait ended.
5. One line for "9 jobs held for memory for 3 h" to the lead, instead of one per card.

Tests: the table above as one parametrised test, plus "a wait ends and the card is really left: flagged once".
His step: none.

---

## Commands and output
`uv run pytest -q <file>`; failures are the reproductions, passes are controls.
```
tests/teams/test_repro_C_10_owner_pushes.py          11 failed, 2 passed
tests/board/test_repro_C_11_same_event.py             2 failed, 2 passed
tests/claude_code/test_repro_C_12_for_you_hook.py     1 failed, 1 passed
tests/delivery/test_repro_C_12_counters.py            7 failed, 2 passed
tests/teams/test_repro_C_12_forgotten.py              7 failed, 3 passed
tests/messages/test_dedupe_owner.py (existing)        4 passed
tests/board/test_cases.py -k "two_agents or same_event or gate or one_item or digest or busy_day or newsletters or no_id"   9 passed
```
Key lines:
```
doorbell says 'hub: 1 for you - call read_inbox'; peek says for_me=0; what read_inbox then returns: [('#ops', 'A machine is reporting again.')]
['unread:mb1:1', 'unread:mb2:2', 'machine:macbook']          one sleeping MacBook
6 pushes between midnight and 05:00 for one overload
rang at 02:00: ['machine:macbook']
pushed []; owner lines ['doorbell_lapsed=report']            deaf agent, nothing pushed
{'job': 422, 'card': 422, 'machine': 422, 'time': 422}       kinds a card cannot be blocked on
```

## Cannot be reproduced from here; needed from the Mini (read only)
1. `SELECT subject_key, cls, state, source, repeats, created_at, pushed_at FROM attention_items WHERE created_at > '2026-12-16' ORDER BY seq` : real pushes per event, before and after the fix.
2. `SELECT room_id, notify, last_read_seq, wait_seq FROM members WHERE agent_id='lead'` : does the lead follow #ops? If so the doorbell counts every line there as well.
3. The lead's hook state on 27 Dec: `.since`, `.announced`, `.peek`, hook.log.
4. Which switches are on: HUB_ATTENTION, HUB_PERMISSION_ASK_MIN, HUB_ADMISSION, HUB_COMMS_V2_SCOPED_WAIT, HUB_PEEK_HOOK.
5. One run of `scripts/redteam-due.sh` with its output kept: which agent, exit 1 or 2. **It sends test DMs to agents**, so it is the lead's call; the newest files in redteam-auto/audit may already answer it.
6. The two card ids flagged on 27 Dec, and `waits.jsonl` for that day.
