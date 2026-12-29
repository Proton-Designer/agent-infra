# Review 4: item 19 (a to e) and item 12b

Main 788d60bd. Re-run: F 34 failed / 6 passed, C forgotten 7 / 3, as reported. Merged design built and run in a scratch copy: `repro/review-4.tgz` (075, prototype patch, 23 tests). PROVEN = I ran it.

## Verdicts

| Claim | Verdict | Evidence |
|---|---|---|
| 19a nobody re-checks blocked cards | STANDS | F's test and its control |
| 19b a blocker does not say what clears it | STANDS | `block` takes agent, team, owner only |
| 19c moves refused | STANDS, **two gaps**, below | Matches the Mini facts |
| 19d no 7-day age-out exists | STANDS | Only stopped teams, junk and caps are handled. PROVEN |
| 19d the 1,000 / 500 cut hides open cards | STANDS WITH CORRECTION | Real in `list_pipeline` (:131) and `list_tasks` (:179). **Not on the Tasks page**: loose.py already reads open cards uncapped. The 500 is across ALL teams and counts canceled cards of archived teams (PROVEN): it can bite well before F expects |
| 19e 14 writers in 10 files, disagreeing | STANDS | Counted |
| 12b silence is read as neglect | STANDS | 6 of its 7 failures pass with **no** new table |
| C's stored `card_waits`, 13 kinds | REFUTED as design | It copies facts the hub already stores |
| F's park + trigger | STANDS WITH CORRECTION | Smaller version |

## Were the refusals on purpose?

| Refused move | Recorded reason |
|---|---|
| in progress, blocked, review -> backlog | **None.** The docs table does not list it (F says it does). One test line pins it, the commits say nothing. Park was added on 28 Nov, for the owner only |
| blocked -> complete | Yes: "cannot be completed while it has an open blocker" (docs/80 §4) |
| complete -> anything | Yes: terminal; "one card is one shippable piece" (derive.py) |
| backlog -> complete, review | Yes, same table |
| more cards than the limit | Yes: "The claim is not refused" (runbooks/rules.md) |
| post_task is not a team card | Yes: "unchanged (Unfiled work)" |

So allow parking; the others are Ayman's to change. F's test for an assignee outside the team contradicts a pinned test: drop it.

**Gaps in 19c**
1. `backlog -> complete` was refused live (29 Dec 01:16) and F's new moves omit it.
2. **A lead cannot cancel a card it did not post** (403; `move_task` 422; PROVEN), yet the weekly backlog list tells it to. For replaced work, cancel is the true move: complete inflates "finished". Add "close as replaced" (canceled, with a note) for the lead.

## The single design

**One rule: store only the waits nobody else records; read the rest where they already are.**

**Stored:** the existing `task_blockers` row. `on_kind/on_id` = whose turn, new `until_kind/until_id` = what ends it (`card`, `ask`, `date`, or empty = a person says so).
**Read, never stored** (`hub/teams/waits.py`, 36 lines): hub paused, team paused, usage hold, open question, child at work, job queued or running. The hub already reads agent-job's folder on its own machine; `jobs._queue/_running` name the agent there, so no ticket or supervisor change is needed for the Mini. The MacBook's queue still needs the machine report. Agent level is enough, and `scan_stale_active` still catches the card after 24 h.

### Migration 075 (add-only, no rebuild, no new table)
- `task_blockers` + `until_kind` (CHECK), + `until_id`; one partial index.
- Trigger: **any** change of `tasks.state` closes the open row. F's trigger ("leaves input_required") misses the park row.
- One UPDATE closing rows left open on cards that are not blocked.

Not needed: `parked_at`, `parked_until`, an ask column, `card_waits`. **Parked = `submitted` + an open row on the lead with a date.** Git leaves it alone because `derive._apply` skips open rows; a claim closes the row by trigger.

PROVEN: 075 alone breaks no existing test (tests/teams, rules, gates, db, delivery/test_tasks, console tasks and teams; only the 2 known Linux failures) and fixes the reaper case. With the code: 619 pass and exactly one pin breaks, test_pipeline.py:87. My 10 prototype tests pass.

### What it touches
| File | Functions |
|---|---|
| teams/pipeline.py | PIPELINE_SELECT, stage_of, _task_json, list_pipeline, list_tasks, move_task, block_task, unblock_task, sweep_notifications; new park_task, _until, clear_waits |
| teams/waits.py | new |
| teams/forgotten.py | scan, scan_reviews, scan_stale_active, scan_backlog (skip parked until due), new blocked scan |
| teams/ask_owner.py | create(card=) |
| teams/truth.py, console/teams_data.py | settle uses park_task; MOVES corrected |
| teams/derive.py | parent_refusal, rollup, run |
| teams/discipline.py | _has_open_task, brief |
| teams/waitmetrics.py | team_day |
| delivery/reaper.py, agents/service.py | _expire_one (blocked keeps its stage), revoke |
| delivery/digest.py | collect (:69: a parked row is not "blocked") |
| console/needs_card.py, home.py, loose.py | show a review card blocked on him; 7-day cut |
| teams/api.py, mcp/teams_tools.py | block, move, list |
| docs/80 §4-5, docs/20 §15, test_pipeline.py:87 | text, one pin |

## Checked against the rest

- **Evidence gates.** (1) `proof` accepts any note by `system` starting "merged " (PROVEN). Auto notes must start with the hub's own words, never a reason or title. (2) If a block from review changes the state, coming back **discards the reviewer's re-runs** (counted since the last move to review; PROVEN). So the card stays in `review` and only the row says blocked.
- **Derive.** A commit made after parking should end the park.
- **Parent roll-up.** A parent cannot be parked, even by Ayman's button, and stays "in progress" when all its children are parked (PROVEN); it would then be nagged. Missed by both. Roll-up needs "all unfinished children parked = parent parked".
- **Rings.** A waits for B, B for A, or a child for its parent: never clears. Missed by both. Refused by one recursive query (PROVEN).
- **Stats.** A parked card counts as 24 h a day of "waiting" for its holder (PROVEN): subtract it. Also, a card finished by `update_task` never stops counting (audited as `task.update`; PROVEN).
- **Tracking.** A member whose only card is parked passes as tracked (PROVEN): exclude parked.
- **Directives.** F's "archiving cancels open cards" turns 1 of 2 done into 1 of 1 (PROVEN), and contradicts CARD-TRUTH B (4 Dec): held cards are "derived, nothing marked in the database". Filter Needs-you and Home by team status instead.
- **7 days.** Filter only, on `updated_at` (git's own window is 7 days too). Reopened cards return. Deleting would break stats (8 weeks) and directive progress: not a real option.

## Can auto-unblock bypass Ayman?

Today a block on him is **a note, not a lock**: the holder may clear it alone, by two doors (PROVEN). Auto-unblock adds no power, but it can add **disguise**: the record would say "system", or his name, instead of the agent's. Rules:
1. A wait on Ayman ends by itself only through his own answer. A card or date is refused as its end.
2. The question and the wait are made together by `ask_owner(card=)`, and he sees the card's title. Linking an old question, or a permission prompt, would turn any "yes" into an approval. (The prototype checks only the asker, and ignores rather than refuses a card or date.)
3. F's "unblock with his words, as his": no. The agent wrote the option. The card says "Ayman answered ask X"; his message still goes to the asker.
4. A default is not his answer. F would unblock on it; I leave it blocked, and the holder may go on under its own name.
5. A plain unblock of a card on Ayman by the holder should show in his brief ("went on without you").

A real approval lock would be a separate feature.

## Order
1. **No migration:** split the two list queries, console MOVES, lead may cancel, 7-day filter, `waits.py` in the sweep. Ends the reported 12b case, and 19d.
2. **075**, park, `until`, block from review, reaper, roll-up, metrics.
3. Session-start lists, then the clock for blocked cards, counting only for a week. Its state fits `hub_state`.
4. One `apply()` for all 14 writers: later; the trigger already protects the invariant that breaks today.

## Ayman's choices (suggestion first)
1. Stale "blocked on you": **lead re-confirms at 3 days, parked at 21** / never moved.
2. Default applied on a question: **card stays blocked** / goes on.
3. Who may park: **holder and lead, with a reason** / lead only.
4. Lead may cancel any team card: **yes, with a note** / only its poster.
5. Blocked or backlog straight to complete: **no, use cancel or unblock first** / lead, with a note.
6. Work beyond a member's limit: **waits in backlog** / starts, as now.
7. Archived team: **cards hidden** / canceled.
8. A new commit on a parked card: **restarts it** / stays parked.

Not provable here: whether the 500 cut bites live (needs counts by state) and which switches are on.
