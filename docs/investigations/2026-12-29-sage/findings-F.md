# Findings F: item 19, the pipeline stages are not looked after (a to e)

Main 788d60bd. PROVEN = I ran it or saw it. READ = from code only. INFERRED = reasoned. "Ended" = completed, failed or canceled.

## 0. Answer in short

| Part | Status on main | Root cause (one line) | Confidence |
|---|---|---|---|
| a blocked cards not reviewed | Open. No timer covers them | Every "nobody is looking at this" check excludes blocked cards on purpose, treating "blocked" as "someone else's turn", but no code gives that turn an owner or a clock | PROVEN |
| b unblocked cards not updated | Open | A blocker records WHO and free text, never WHAT clears it. The hub cannot see it clear, so one person must remember one call | PROVEN |
| c backlog refused and unused | Open. The log's three refusals are true, plus five it missed | "Backlog" is not a place, it is the state "never claimed". There is no "not now" for started work. Dispatch skips it | PROVEN |
| d completed cards pile up | Open. **No 7-day age-out exists** on the board, API, MCP or phone | Ended cards have no end of life; the views cap by count. The same caps can hide old blocked cards | PROVEN |
| e stages handled differently | Open | 14 SQL statements in 10 files write a card's state, under 3 rule tables that disagree | PROVEN |

**The shared root.** The hub took its card model from "one agent runs one task" (A2A states, 21 Nov). Stages were laid over it on 24 Nov as a *view* (`stage_of`, pipeline.py:64). A run needs neither parking, dependencies, a review clock nor retirement. A board needs all four. Later fixes (truth, derive, forgotten, card truth) each patched one symptom with one more writer or one more timer, and each excluded blocked cards.

**Trigger:** something clears or is dropped away from the card. **Mechanism:** nothing in the hub connects that event to the card. **Why unnoticed:** the truth sweep, "forgotten", "stale" and derive all skip blocked cards, so they report a clean board; the daily digest says "blocked 3 (on Ayman)" with no card and no age.

**I tried to disprove it** ("the agents are just careless"). Partly true: a holder who remembers can call `unblock_task`, and that works and tells people (test_ok). But a perfectly careful agent still cannot park a card, cannot say "waits for card X", and is not shown its blocked or backlog cards at session start. The hub refuses or hides the right action, so discipline alone cannot fix it.

## 1. The state machine as coded

Seven states: `submitted, working, input_required, review, completed, failed, canceled` (tasks CHECK, migration 017). Plus one row in `task_blockers` (at most one open per card). The five stages are computed:

| Stage | = state |
|---|---|
| backlog | submitted |
| in progress | working, **or input_required with no blocker row** |
| blocked | input_required + open blocker |
| review | review |
| complete | completed, failed, canceled |

A card of no team uses a different mapping on the Tasks page: input_required is always "blocked" (console/loose.py:24-32).

### 1.1 Allowed moves per path (PROVEN: every state x every target run as the owner; `test_repro_F_matrix.py -s`)

`yes` moves, `-` refused, `0` answers 200 and changes nothing, blank = the path cannot ask for it. "waiting" = input_required without a blocker.

| From -> to | update_task (MCP, PUT /v1/tasks/id) | move_task (MCP, PUT .../stage) | block / unblock | console drag: hub does | console drag: page offers | owner Close / Park (stale list) | git (derive) |
|---|---|---|---|---|---|---|---|
| backlog -> in progress | - (claim only) | yes | | yes | yes | - | yes, first commit |
| backlog -> blocked | - | - | holder only (auto-starts it) | - | no | | - |
| backlog -> review, complete | - | - | | - | no | - | yes if already landed |
| backlog -> canceled | yes | | | no button | | | |
| in progress -> **backlog** | - | **-** | | **- (422)** | **YES** | **yes, Park** | - |
| in progress -> blocked | input_required, no blocker made | - (use block) | yes | yes | yes | | - |
| in progress -> review | yes | yes | | yes | yes | | yes |
| in progress -> complete | yes | yes | | yes | no | yes, Close | yes |
| waiting -> review, complete | - | **-** | | - | **YES (review)** | - | - |
| waiting -> in progress | yes | **0** | | 0 | | - | - |
| blocked -> in progress | yes, closes blocker | yes = unblock | yes | yes | yes | - | never |
| blocked -> **backlog** | - | - | | - | no | - | never |
| blocked -> review, **complete** | - | - | | - | no | - | never |
| blocked -> canceled, failed | yes, closes blocker | | | no button | | | |
| review -> in progress | yes | yes | | yes | yes | | verdict CHANGES |
| review -> complete | yes | yes | | yes | yes | yes, Close | yes |
| review -> **backlog** | - | - | | - | no | **yes, Park** | - |
| review -> blocked | - | | **-** "send it back first" | - | no | | |
| complete -> review | - | - | | **- (422)** | **YES** | | only a rollback |
| complete -> in progress | - | - | | - | no | | new commit only |

Code: `TRANSITIONS` delivery/tasks.py:27-36, claim :122, update :196. `move_task` pipeline.py:449-543 (final refusal :543), block :778, unblock :899, owner_resume :990. Park/Close truth.py:555. derive.py:319 (`_apply`), :291 (reopen), :357 (rollback). Commit mentions hygiene.py:273. Verdict reviews.py:158. Console table teams_data.py:29-35.

### 1.2 Other writers

| Who | What it does | Disagrees how |
|---|---|---|
| Reaper, agent expired (reaper.py:147) | working and input_required -> submitted, holder cleared | **Leaves the blocker open.** Board says Backlog, Needs-you still lists it, and the next holder gets 409 on complete (PROVEN). Cards in review stay with the dead agent (PROVEN) |
| **Agent revoked** (agents/service.py:453) | **nothing** | Reaper's outer filter keeps only `revoked_at IS NULL` (reaper.py:43), so a revoked agent's cards stay "in progress" with it (PROVEN) |
| Member removed (service.py:1096) | working -> submitted; blocked and review keep stage, no holder | Right rule, different from the reaper |
| Team archived (provision.py:212) | nothing to cards | Cards stay open for good; `/v1/needs-you` still lists them (PROVEN) |
| Dispatch (binding_api.py:240, 261) | creates, then starts at once | 3 jobs to one member = 3 in progress (PROVEN) |
| Junk sweep (cardtruth.py:104) | card of no team, 7 days untouched -> canceled | Not announced to anyone (READ: no `_announce`) |
| Unlinked tidy (coverage.py:353) | hub-made review card -> canceled | fine |
| Parent roll-up (derive.py:115) | parent follows children; hand moves refused | fine |
| Home "Needs you" answer (needs_card.py:375) | owner_resume -> in progress | the **only** answer path that unblocks |
| ask_owner answer (ask_owner.py) | nothing: `owner_asks` has no card id | PROVEN |

**"The same transitions the API allows"** says the comment over the console table. It never was: the page offers in progress -> backlog and complete -> review, and the hub has refused both since the day both were written (24 Nov, bddb83a5 and b934430e). The refusal is written into docs/80-agent-teams-api.md §4 and pinned by test_pipeline.py:87. **"Park" exists, but only** as an owner button, only on cards already listed as stale for 24 h, never for blocked ones. If the card has a branch, git **moves a parked card back to in progress** at the next pass, every 10 minutes (PROVEN with derive on).

## 2. Who looks after each stage

| Stage | Who should | Hub enforces | Hub only reminds | Nothing covers |
|---|---|---|---|---|
| Backlog | lead orders it, holder pulls | only the assignee may claim | lead: one list a week, and when a card passes 7 days (forgotten.py:267) | Holder's session start does not name their own backlog card (PROVEN). No answer expected to the weekly list. No limit on in progress: `max_tasks_in_flight` only records a violation |
| In progress | holder | git moves it | lead: 3 h idle, or 24 h untouched while busy (forgotten.py) | teams with no lead |
| **Blocked** | **nobody named** | cannot be completed; one open blocker; 3 per hour per target | **one message at the moment of blocking**; retries stop after an hour. Home shows Ayman his, with age | **Any later look, by anyone.** 31 days old, all sweeps run: 0 messages (PROVEN; control: the same card in progress does get told). Not in the session start of holder, lead or the agent waited for (PROVEN) |
| Review | named reviewer, else lead | not the author; git completes only after APPROVE | lead after 24 h; reviewer once after deploy | reviewer or author who has expired |
| Complete | nobody | - | - | retirement, reopening by hand |
| Stopped team | - | cards leave the cross-team list after 7 days | one briefing line | Home "Needs you" still shows them, the board does not (PROVEN) |

"Blocked" is **half typed**: `on_kind` is agent, team or owner, `on_id` is who, and the reason is free text up to 500 characters. There is no card, question, date or decision. `on_kind:"card"` gives 422 (PROVEN).

## 3. Scenarios (all run)

| Scenario | Result on main |
|---|---|
| Blocked, in progress or review -> backlog | 409 |
| Blocked -> complete, even by Ayman | 409 (two steps: unblock, then complete; or cancel through update_task, which the console has no button for) |
| `input_required` on a team card | Shows "In progress". move_task(in_progress) answers 200 and does nothing; review and complete give 409. Dead end unless you know update_task(working) or block it |
| Review card that needs a sign-in to verify | Cannot be blocked: 409 |
| The card it waited for completes, or is canceled | Stays blocked, nobody told |
| Ayman answers: Home card | Unblocked, correct |
| Ayman answers: ask_owner question, DM, or a reply in the card's thread | Stays blocked. The holder gets his words but must also remember to unblock |
| The agent waited for is revoked, or the team archived | Stays blocked on something that no longer exists, nobody told |
| Reviewer = holder | Refused (422 when naming, 403 for the verdict). Reassigning to the reviewer withdraws the request, and the lead is told after 24 h: works |
| Assignees per card | Exactly one (one column). Split work = parent and child cards, one level |
| Agent outside the team (cloud, persona) | Cannot hold a card: 422. It can be *blocked on* |
| Card whose repository is on the MacBook or in the cloud | Accepted, then never moved by git: "in a repository the hub does not watch" |
| `post_task` into a team's room | Not on that team's board, cannot be blocked (404), **canceled after 7 quiet days** |
| 1,000 newer finished cards in a team | An old blocked card **vanishes** from the team board (`LIMIT 1000` newest-first over all stages, pipeline.py:131) |
| 500 newer finished cards | `GET /v1/tasks?stage=blocked` returns **[]** (pipeline.py:179 limits before it filters) |

So **d feeds a**: with no age-out, finished cards eventually push out the oldest open ones, which are the forgotten ones. At the 338 finished cards in the log this has probably not happened yet (INFERRED).

**Age-out today:** none. Team board and API show the last 20 (all on request); MCP 10; the Tasks page counts up to 2,000, lists 100, draws 3; the old board 15. A card finished 8 days ago is still in all of them (PROVEN). The phone gets the same server pages. Failed and canceled count as "Complete", so 338 is probably not 338 finished pieces of work (INFERRED).

## 4. Variant matrix

| Variant | Result | Why |
|---|---|---|
| Mini | affected | all of the above |
| MacBook, new machine, cloud checkout | **worse** | also no git following: derive reads only folders on the hub's machine (truth.py `repos`) |
| Tailscale, public endpoint | same | same functions behind both. `move_task` and `block_task` are **private only**; `update_task` is public. A public connector can therefore only set `input_required`, the dead end above (READ) |
| Offline, sleeping | affected | idle reminder goes to the lead; blocked cards get none |
| Hub restart | safe | all state and clocks are in the database |
| DM, thread reply, @mention, voice or phone chat as an answer | affected | no link to the card |
| Home button | safe | owner_resume |
| ask_owner | affected | no card id |
| Doorbell kind | not relevant | it changes when an agent wakes, not what the card says. A target that missed the one "blocked on you" message has nothing later to find it by |
| Rate limited, second account, expired sign-in | affected | the holder is idle: told for in progress, silent for blocked. The hub identity is the token, so the account itself does not matter |
| Lead, engineer | affected | the lead has no view of its blocked cards at session start |
| Persona, Duet, Gemini, ChatGPT, Perplexity | affected | cannot hold team cards unless a member; no session-start block |
| sdk_worker, scheduled runs | affected | mostly tasks of no team: 7 quiet days = silent cancel |
| Expiring session agents | affected | reaper leaves the blocker open |
| Send-only, voice, bridge | safe as targets | refused as a blocker (`SERVICE_KINDS`). Jarvis-mini gets the spoken line, see findings A |
| Librarian (no team) | affected | cards of no team only |

## 5. Effects

- Ayman sees cards "blocked on you" that no longer matter, and learns to ignore the list. The three old cards in the log fit this; I cannot read them from here.
- Real blockers sit in the same list with no age-based follow-up.
- Leads cancel, or complete and reopen, to park work, so "finished", time-to-finish and wait figures are wrong. Reassigning and notes reset `updated_at`, which is also the only age the timers use.
- Agents with three cards "in progress" trigger false "forgotten card" lines (item 12).

## 6. The root fix

One rule: **only `flow.py` changes a card, and an open card always has someone whose turn it is and a time it is looked at again.**

### 6.1 One table (new `hub/teams/flow.py`)
`MOVES[(from, to)] = who may, what it needs`, and one `apply(...)` that does the update, blocker, audit, message and roll-up. All 14 writers call it. `TRANSITIONS`, `STATE_OF`, the console's `MOVES` and loose.py's `STAGE_OF` are generated from it. A test fails if any other file contains `UPDATE tasks SET state`, and one test runs every state x target through every path. The hub already does this for the new board (`hub/items/store.py:49`, "the ONE table of state changes").

New moves (all with a note, all audited):

| Move | Who |
|---|---|
| in progress, blocked, review -> backlog = **parked** | holder, lead, owner |
| blocked -> complete | lead or owner (evidence gate still applies to agents) |
| blocked, any -> canceled, as a visible button and `move_task` option | poster, lead, owner |
| review -> blocked, returning to review when it clears | holder, reviewer, lead, owner |
| complete -> in progress (reopen by hand) | lead, owner |
| input_required without a blocker | shown as blocked, and turned into a blocker on the poster |

### 6.2 A parking place
`tasks.parked_at`, `parked_until` (new columns, nullable). Still state `submitted`, still "Backlog", with a "parked until" chip. Git does not restart a parked card for old commits, only for one newer than `parked_at` (the rule `_reopened` already uses). Dispatch to a member who is at their limit puts the card in their backlog instead of starting it, and their session start names the next one.

### 6.3 Blockers that clear themselves
Keep `on_kind/on_id` = who. **Add** `until_kind`, `until_id`: `card`, `ask`, `date`, or empty (a person must say). `block_task(on="card:<id>")` fills in that card's holder. The minute sweep re-reads every open blocker against the facts, so a missed event or a restart heals itself; the write path does the same at once.

| What it waited for | The hub does |
|---|---|
| Card completed | unblock, tell the holder |
| Card canceled or failed; agent revoked or expired; team archived | stays blocked, turn passes to the lead, who is told |
| ask_owner answered (ask gets an optional card id) | unblock with his words, as his |
| ask_owner default applied | unblock, marked "default, Ayman did not answer" |
| Date reached | unblock, tell the holder |
| Ayman writes to the holder or in the card's thread | **never guessed**: the holder is asked once "does this answer it?" |

### 6.4 One clock per stage
One table replaces the separate timers in forgotten.py. Each line has whose turn, after how long, and who is next. All cards for one person go in **one** message a day. "Still true" with a reason counts as a look.

| Stage | First | Then |
|---|---|---|
| Backlog | lead, weekly list (exists) | - |
| Parked | lead, on its date (default 14 days) | - |
| In progress | as now | - |
| Blocked on an agent or team | that agent, 24 h | lead, 3 days |
| Blocked on Ayman | **lead** at 3 days, then weekly: still needed? ask again, park, cancel or do it another way | Ayman only as one line in his brief: how many, how old |
| Review | as now | - |

Also list blocked, waiting-on-me and backlog cards in the session-start block. The clock must skip cards whose test is held in the queue (item 12).

### 6.5 Clean-up
- Ended cards leave the board, counts, API default and MCP after 7 days by one shared `DONE_DAYS`. They are hidden, not deleted: "Older" and `include_complete=all` still show them. Stats and case cards are not touched.
- Open and ended cards are read by separate queries, open ones without a cap.
- Archiving a team closes its open cards with a note. A revoked agent is handled like an expired one: working -> backlog, blocked and review keep their stage and go to the lead.
- `post_task` into a team's room makes a team card. A card of no team is announced two days before it is canceled.

### 6.6 Migration and compatibility
One add-only migration: the columns above, and a trigger that closes the open blocker whenever a card leaves `input_required`, by any path.

I tried the trigger, the wider table and Park in a throwaway copy (since deleted): the relevant suites ran 507 tests. Of tests that exist today, **two** broke because of it, each one assertion that pins the old refusal: test_pipeline.py:87 and delivery/test_tasks.py:44. (Two more failures are on the known Linux list; the rest are my own not-yet-fixed repros.) If parking goes only through `move_task`, only the first breaks. The trigger alone fixed the reaper case. PROVEN.

Existing data: old blockers get empty `until_*` and simply enter the clock, spread out so leads do not get everything on day one.

**Order:** (1) table, trigger, park, console from the table; (2) queries, 7 days, archive and revoke; (3) typed blockers and session-start lists; (4) the clock, first counting only. (1) and (2) stand alone.

**Not in this fix:** git following for repositories on other machines. It needs cards bound to the remote address, not a folder path, and the hub fetching it. Until then those cards move by hand and the clock catches them.

### 6.7 Tests
The 34 failing tests below become the acceptance tests. Add: the state x target x path run against one table; no second writer; a restart between a blocker clearing and its sweep; day-one flood limit; held tests not flagged.

### 6.8 Ayman's choices (my suggestion first)
1. A card blocked on you that the lead never re-confirms: **park it after 21 days, with a line in your brief** / leave it / cancel it.
2. Completed after 7 days: **hide, keep for ever** / delete.
3. Who may park: **holder and lead, with a reason** / lead only.
4. More work than a member can start: **waits in backlog** / starts anyway, as now.
5. Archiving a team: **its open cards are canceled with a note** / moved to another team.
6. Blocked straight to complete by a lead: **yes, with a note** / only you.

Owner's step otherwise: none, no sign-in or setting.

## 7. Shared causes

- **State kept as messages, not as facts with a life cycle.** "Blocked on you", an ask and a chat answer are separate messages with no shared subject. Same shape as items 10 to 12.
- **The hub sees an event only through the one door someone coded for it** (Home button yes, chat no). Same as items 1 and 2: read versus shown versus answered.
- **Dead identities.** The reaper skips *revoked* agents, so their unread messages are not forwarded either (READ), which touches items 1 and 4.
- **Two copies of one rule** (console and API) drifting unnoticed.

## 8. Reproduction

In `/home/user/inv-F/tests/teams/`, uncommitted. Assertions say what should hold, so a failure is the bug; `test_ok_*` hold today.

```
$ uv run pytest -q tests/teams/test_repro_F_pipeline.py tests/teams/test_repro_F_more.py tests/teams/test_repro_F_matrix.py
34 failed, 6 passed in 22.76s

$ uv run pytest -q -s tests/teams/test_repro_F_matrix.py      # the table in 1.1 (excerpt: move_task)
  working   backlog: no (409) | in_progress: no (200) | blocked: no (422) | review: OK review (200) | complete: OK completed (200)
  blocked   backlog: no (409) | in_progress: OK working (200) | blocked: no (422) | review: no (409) | complete: no (409)
```
Real messages: `cannot move a task from blocked to backlog`, `cannot move a task from in_progress to backlog`, `cannot block from review; send it back to in_progress first`, `on_kind must be agent, team or owner`, `{'state': 'submitted', 'open_blocker': True, 'stage': 'backlog', 'next_holder_can_hand_in': 409}`, `its newest branch is in a repository the hub does not watch`.

**Not reproducible from here:** the three 29 to 31 day old cards, the 338 count and which switches are on live. The rooms I may read hold nothing about cards.

## 9. Needed from the Mini (read-only, counts only)
1. `HUB_PIPELINE_TRUTH`, `_DERIVE`, `HUB_EVIDENCE_GATES`, `HUB_ASK_OWNER`: on or off.
2. Cards per team and state, split completed / failed / canceled, and how many ended over 7 days ago.
3. Open blockers by `on_kind` with age; how many point at a revoked agent or archived team; how many sit on a card that is not `input_required`.
4. Open cards held by a revoked agent; open cards in archived teams; `input_required` cards with no blocker.
