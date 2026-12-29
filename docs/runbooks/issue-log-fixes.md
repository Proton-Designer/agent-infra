# Issue log fixes: review and release guide

Branch `sage/issue-log`, joined with `main` a1641a06 (TYPE-ONCE, JOBS-LEASE and PERSONA-NOTE are in). Shared root 14d4389b. "Item" = number in the Agent Hub Issue Log.

## Summary

**In:** items 1 to 7, 9, 10, 12, 18, 19, 21; parts of 8, 17, 20. **Not in:** 11, 13 to 16.

**Order to review:** as below; later parts use earlier ones. One part: `git diff <merge>^1 <merge>`; the merges in order: `git log --first-parent 14d4389b..sage/issue-log`.

**Off by default:** off-site alarm, projects without a note. **Only counting:** the clock for blocked cards. **The rest works from the first start.**

**First start on the live database**

| When | What happens |
|---|---|
| Migration 075 | Blockers left open on cards that do not wait are closed; two columns and a trigger are added |
| First minute | Cards blocked on somebody who is gone pass to their team's lead ("Your turn"). Cards of revoked agents become nobody's |
| First minutes | Agents are rung for direct mail of the last 24 h that never rang. An open unread outage that Ayman was never told of is pushed once |
| First hour | One line for sign-ins that ran out over two days ago; a push for a last one that ran out since |
| First pass against git | Cards finished in the last 7 days get a mark if an unreviewed commit shipped |
| Boards and lists | Cards finished over 7 days ago are hidden, not removed (687 of 862 on the live hub): on Work, the task list has the tick box "Show finished tasks older than 7 days", and agents get them with `include_complete=all`. Nothing is deleted |

**Only Ayman decides:** `HUB_DEADMAN` (rings at night), `HUB_BLOCKED_CLOCK=on`, `HUB_BRAIN_GAPS`, the always-on machines, whether the indexer reports counts (librarian passes cost usage), reconnecting apps, refreshing their tool lists.

## RECEIVED (d01c63b5)

- **Items** 1, 2, 4, 6, 7, 12 (false count). **Cause:** each module had its own meaning of "received"; waiting rings lived in memory; an accepted ring counted as delivered.
- **Look first:** `hub/delivery/received.py`; `wake.py` (`KINDS`, `_ring_unrung`, `_try_later`); `inbox.py` (`mark_handed`, `peek_counts`); `unread.py` (`sweep`, `silent`).
- **Tests** (`tests/delivery` unless named): `test_received` every way to receive, every module that asks; `test_wake_kept` restarts, errors per wake type, other rooms; `test_one_count` pushes on their way, partial reads; `test_unread_alarm`, `test_unread_silent` thread replies, trial mode, dead sessions; `tests/messages/test_send_only_forward`; `tests/claude_code/test_for_you_once` real hook.
- **Changed tests:** `test_unread_alarm` (a lapsed doorbell, never pushed, no longer replaces the alarm); `test_wake`, `test_quiet_wakes` (waiting rings are in the database).
- **Live:** cloud agents ring at once for a DM, mention or thread reply. Failed rings are retried after 1, 5, 15, then every 30 minutes. `mentions_only` marks only what it returned. New pushes: unread thread replies, Ayman's own message joining an open outage, a session that died after it was shown a message.
- **Off or undo:** existing `HUB_UNREAD_ALARM`, `HUB_WAKE_LADDER`; no switch for the rest. Stays in `hub_state`: `handed:*`, `unread_silent`, `unread_held`; `wake_held` rows, readable by the old code.
- **Gaps:** a `routine` wake whose answer was lost is told, not repeated.

## ALERTS (f58fdbfc)

- **Items** 10, 18. **Cause:** an event was a text key and a 60-minute window; a laptop counted as a server.
- **Look first:** `hub/messages/attention.py` (`_event`, `_over`, `judge`); `hub/machines/service.py` (`ALWAYS_ON`, `away`); `vitals.py` (`gap`, `sweep`, `still_on`); `hub/messages/service.py` (`_tell_breaker`).
- **Tests:** `tests/messages/test_one_event` cards, prompts, silent agents, what ended overnight; `test_loop_notices`; `tests/machines/test_always_on` laptop, Mini, night, absence of the hub.
- **Changed tests:** `test_vitals` (5 minutes, Mini), `test_machines` (overload once, not hourly), `test_client_only` ("Asleep or away"), `test_system_posts` (new line).
- **Live:** a sleeping MacBook alerts nobody. The Mini's silence rings after 5 minutes (was 60), in quiet hours after 60. Of the fixed #ops lines only `SHARED_OUTAGE` may push.
- **Off or undo:** an empty `HUB_ALWAYS_ON_MACHINES` ends the silence alarms. Stays: `vitals_swept`.
- **Gaps:** lasting alarms repeat only in the digest: set `HUB_DIGEST_AT` (default: empty).

## OAUTH (5963b11c)

- **Item** 5. **Cause:** one reused token ended all sign-ins of the agent; one that ran out told nobody.
- **Look first:** `hub/oauth/families.py` (`end`, `connection_ended`, `sweep`), `hub/oauth/service.py`, `hub/console/agents.py`.
- **Tests:** `tests/public/test_oauth_families` replay, retried code, sign-out, expiry, "Finish move", personas, old database, panel.
- **Changed tests:** `test_agent_flags` ("Disconnected" instead of "no token"), `test_oauth_lost_response` (the page reads sign-ins, not the audit log), `test_lookalike_names` (code moved).
- **Live:** one push when an agent's last sign-in ends, unless Ayman revoked it; a line 5 days before it runs out. Agents hear nothing.
- **Off or undo:** no switch. Sign-ins it closed stay closed.
- **Gaps:** the panel cannot end a single sign-in; an app that refreshes but never calls is shown, not alerted.

## MCP (5463ed46, old tool lists b0d0496f)

- **Items** 9, part of 8. **Cause:** a cloud agent saw neither a file's name nor how to open it; refused calls left no trace; apps may keep their first tool list.
- **Look first:** `hub/mcp/tools.py` (`get_attachment`, `_open`, `_with_parts`), `hub/messages/attachments.py` (`form_of`), `hub/mcp/refused.py`, `core_tools.py`, `tool_lists.py`, `hub/rooms/service.py` (`get_room`).
- **Tests:** `tests/public/test_connector_files` file types per app; `test_refused_calls`; `test_wrong_address`; `test_old_connector`, `tests/mcp/test_old_tool_list` apps with old tools; `tests/mcp/test_reader_words`.
- **Changed tests:** `test_attachments` (a PDF gives a note, bytes only with `as_base64`; big text comes in pages, not a refusal), `test_voice` (a tool set for Claude apps), `test_directives_waiting` (names a way old tools have).
- **Live:** a wrong room name is answered with the caller's rooms. `path` goes only to agents on the hub's computer. `whoami` and `briefing` name new tools once; the agent card may say "old tool list". No pushes.
- **Off or undo:** no switch. Stays: `tools_list:*`, `tools_told:*`, audit rows.
- **Gaps:** no text from PDF or Office files. Why Duet's scheduled run stopped is not settled.

## CARDS (877d04be, reminders 0a34cf59, late events bbff1ac5)

- **Items** 12 (forgotten cards), 19. **Cause:** a card said whom it waits for, not what ends the wait; checks missed waits the hub knows; lists were cut before the filter; reminders went out of date.
- **Look first:** `hub/teams/blockers.py`, `waits.py`, `pipeline.py` (`MOVES`, `move_task`), `blocked_clock.py`, `late.py`, `hub/delivery/reminders.py`, migration `075_task_waits.sql`.
- **Tests** (`tests/teams`): `test_blockers` ends by card, date or Ayman's answer, agents that are gone, migration; `test_parking`; `test_waits`; `test_moves` every move, every role; `test_card_lists`; `test_blocked_clock`; `test_reminders`; `test_late_events`.
- **Changed tests:** `test_task_stacks` (7 days), `test_pipeline` (backlog without a reason: 422, was 409), `test_teams_ui` (order), `tests/board` (later migrations, clock loops kept out), `test_one_event` (argument `card`).
- **Live:** `move_task` parks (`until`, 14 days by default); `block_task` accepts `card:<id>` and `date:<ISO>`; `ask_owner(card=...)` ties question and wait. A holder hands in from the backlog, a lead cancels with a note. Every session start lists blocked cards, whatever the clock's setting. Out-of-date reminders ring nobody.
- **Off or undo:** clock `off`; no switch for the rest. Stays: migration 075, `shipped:*`, `blocked-clock:*`.
- **Gaps:** jobs queued on another machine are not seen (`waits.jobs` reads the hub's disk).

## ALIVE (478e0c6e)

- **Items** 21, part of 20. **Cause:** every watcher ran on the machine it watches; the indexer's posts go to rooms that refuse it.
- **Look first:** `hub/alive.py`, `hub/delivery/deadman.py`, `hub/brain/gaps.py`, `hub/delivery/brain_notices.py`; runbooks [off-site-alarm.md](off-site-alarm.md), [brain-hub.md](brain-hub.md).
- **Tests:** `tests/test_alive` every loop, locked database; `tests/delivery/test_deadman` dead hub, restarts, ntfy limits, pause; `test_brain_reports`; `tests/hub_brain/test_gaps`; `tests/items/test_quiet_push`.
- **Changed tests:** `tests/items/test_cases`, `test_titles` (as said under Live), `test_public` (`/readyz` is private), `test_heartbeat` (reads `/readyz`).
- **Live:** `/readyz` and log lines. The Board's quiet push no longer depends on a Google sign-in.
- **Off or undo:** `HUB_DEADMAN=off` and a restart take the held message back. Stays: `alive_probe`, `deadman`.
- **Gaps:** **the Brain's half is missing.** Nothing under `brain/` changed, so the librarian's trigger and the indexer's two alarms stay dead until it calls `/v1/brain/changes` and `/v1/brain/notices`.

## EVIDENCE (b021c213, plugin 0.2.19)

- **Item** 3. **Cause:** results left the machine's file before the hub had them; "not recorded" read as "not run".
- **Look first:** the plugin's `hub_hook.py` (`Outbox`), `hub/gates/recorder.py`, `shell.py`, `evidence.py` (`rerun`), `hub_teams/jobs.py`, `hub_teams/assets/hub_card.py`.
- **Tests:** `tests/gates/test_evidence_outbox` outages, killed hooks, refusals, older plugins; `test_recorder`; `test_shell`; `tests/hub_teams/test_jobs`; `tests/teams/test_binding` commit spool.
- **Changed test:** `test_evidence` (one box per agent).
- **Live** (with `HUB_EVIDENCE_GATES=1`): a lead hears once per case that a member's recorder lost results, keeps failing or went silent. The `review_rerun` gate no longer refuses a run that nobody could record. No pushes.
- **Off or undo:** `HUB_EVIDENCE_GATES=0` or a gate's mode. Stays: `recorder:*`; on each machine `evidence/` in the plugin's state folder.
- **Gaps:** cloud agents have no recorder; the check says so.

## LINUX-TESTS (02ad0312)

- **Item** 17, first half. **Cause:** scripts and tests assumed macOS tools.
- **Look first:** `integrations/launchd/lib.sh`, `tests/platform_rules.py`, `tests/allowed_skips.txt`; [tests-on-linux.md](tests-on-linux.md).
- **Tests:** `test_portable_tools` (on macOS each helper runs the old command), `test_platform_rules`. **Changed tests:** four marked `macos`; others lost assumptions about the machine.
- **Live:** no change, except that `tailscale-expose.sh` no longer stops at an unset `SSH_CONNECTION`.
- **Gap:** a Linux run does not count as a pass on the hub.

## READ-THEN-ACT (4e6d3f85 to 3011442f)

- **Items:** none by number; the same cause sits under 1, 5, 10, 12 and 19. **Cause:** a function read, decided, and wrote in a later transaction: two callers at once both acted, or neither.
- **Look first:** `hub/delivery/wake.py` (caps), `hub/oauth/service.py`, `hub/teams/pipeline.py`, `service.py`; `tests/db/test_reads_before_writes.py`, the list of every function that still reads first, with why that is safe.
- **Tests:** `tests/at_once.py` and the `*_at_once` files, `tests/db/test_read_then_act`: 70 cases of two callers at once, 64 fail on the old code.
- **Live:** no new behaviour for one caller. A sign-in code used twice at the same moment ends that sign-in, as a later second use did.
- **Undo:** conflicts with later parts: the whole way back.
- **Rule from now on:** a new function that reads, then writes, must decide inside `db.write()` or be added to the list, else the test fails.

## Second review (01558431 and fe0923c9)

Another agent tried to break the late parts, EVIDENCE and LINUX-TESTS, and started the new hub on a made-up copy of a live-like database. What it found and fixed:

| Where | What |
|---|---|
| MCP | The cap on one answer holds for what is sent, quotes and other alphabets included (it could grow to 80,000 characters); the rest is the next page and stays unread |
| CARDS, late events | Ayman's own CHANGES on a finished card reaches the lead as his message; the same words about a card finished again are told again |
| RECEIVED | The first start no longer repeats, at night, an alert he was told of |
| Board against git | One pass read the audit log once per finished card (10 s for 650 cards); now once |
| EVIDENCE hook | One time budget under the 5 s limit; a slow git or a clock that was ahead no longer jams a session; a damaged rules copy no longer opens the gate |
| EVIDENCE shell | A check inside a comment, heredoc, trap, `set -n`, `make -i` or `--help` proves nothing; passwords in a piped login are masked |
| Recorder notices | At most one message an hour to a lead, in the hub's own words |
| `stale-code.sh` | Without its helpers it says it cannot tell |

## After the review of 41cbf206

| Finding | Fix |
|---|---|
| CARDS: CHANGES on a card whose holder is gone left it in progress with nobody | It goes to the backlog, the lead is told, the reviewer reads it in the answer. The daily list to the lead now names every open card without a holder outside the backlog |
| MCP: `get_history` sent every body whole | Whole only what is for the reader (DM, @mention, Ayman's words) with its small text files; the start of the rest, as before. An app with the first tool list opens the rest with `query="id:ID"` |
| EVIDENCE: "no report since the hand-in" was taken for a broken recorder | Only proof counts: an agent whose kind has no hooks, results the recorder lost or could not write, or a commit or agent-job over 15 minutes old that it never reported. Else a run that is not on record is refused, and the text says how to send what still waits |
| The OAuth tests reached the live Brain on the Mini | A stand-in Brain that checks each token with the hub's own introspection. In every test the ports of this project's services on this machine are closed (`tests/no_live/sitecustomize.py`), also to a Python that a test starts with that folder on its path, and `test_isolation` fails when a new service is missing there |
| First start: a push about `team-provisioner` | A machine's supervisor (scope `hub:provision`, no wake, has never read; what counts as reading was corrected afterwards, see "After the first round") is nobody's reader: no alarm, and whoever writes to it is told so. If it still shows, `hub agent inbox <id> --send-only` says it for good |
| JOBS-LEASE: Ayman's 2 h line used up the day's budget | It neither uses up a push nor waits for one; his quiet hours still hold it |
| A wait that ended by date or card rang members of a stopped team | It ends when the team runs again |
| Two switch-ons of a team rule at once: 409 for the second | Both succeed |
| A comment ending in a backslash hid the next line | Read as a shell reads it |

Not changed: `read_inbox(mentions_only=true)` after a scoped wait passes over older posts of rooms heard in full. A plain read still has them; without that limit a page of old posts could hide the new ones.

## JOBS-LEASE, as joined (0a5b155d, a28dd028)

Yours, with three changes for review:

- `hub/machines/service.py`: the queue notice is decided and written in the transaction that stores the report, so two reports at once tell once and a failed notice is tried again.
- Ayman's line at 2 hours is no hub outage: at night it waits for the end of quiet hours, and is dropped if the wait has ended by then (`attention._over`, `queue-wait`).
- `hub/teams/waits.py` reads 2 MB of `waits.jsonl` (was 200 KB): with a line a minute per waiting job, a day no longer fitted.

## JOIN commits

| Commit | What |
|---|---|
| 7d4ad754 | A refused look is no proof of reading; a stalled read is retried at once |
| a0e06e15 | One rule for "its machine is asleep" (`machines.service.away`) |
| bb07e788 | `/readyz` no longer keeps a stopped hub in memory |
| bef2e4d0, a4b89bd2, 55bce693, e6e18cb7 | Tests only |

## After the first round: reviews of a card

Branches `sage/lead-ship`, on `main` c46b12c0, and `sage/second-reviewer`, on top of it. Rules: docs/20-messaging-hub.md, "Reviewed by shipping" and "A second reviewer".

**Reviewed by shipping** (follow-up of item 19). **Cause:** the lead reads the last commit in chat and ships it, and no verdict on that commit is recorded, so the card stays in review after its deploy. **Look first:** `hub/teams/reviews.py` (`shipped`, `_went_in`, `_not_others`), `foundry/ship/run.py` (`_reviewed`). **Tests:** `tests/teams/test_shipped`, `tests/test_foundry` (ship).
**Live:** the ship tool changed, so it is refused until a lead or Ayman runs `foundry approve ship` once. The hub now keeps who made each commit (`commit_agents`, before only for commits on `main`). Commits made before that, or where no hook ran, have no known maker: a card with one still needs a spoken verdict. No push, no setting. **Order:** any; old tool or old hub: ships as before, without the record.

**Second reviewer.** **Look first:** migration `076_second_reviewer.sql`; `reviews.py` (`_seated`, `request`, `verdict`), `approval.py` (`asked`, `review`). **Tests:** `tests/teams/test_second_reviewer`.
**Live:** nothing until somebody names one. New argument `second_reviewer` of `move_task`: apps that keep their first tool list see it after a refresh. The card and the board now show the reviewers, also for one. Changed for one reviewer too: a reviewer who was replaced no longer counts for the new one once the commit is on `main`; the lead is told after a day when somebody who asked for changes is silent on the next hand-in, and when a reviewer left the team; whoever claims a card stops being its reviewer, as after `reassign`.
**Nobody working on a card takes a verdict away:** `reviews._keeps_both` (naming), `not_by_a_reviewer` (claiming), `not_before_both` (completing by hand); only with two reviewers, so a card with one behaves as before.
**Undo:** the second one reverts alone, the first after it; migration 076 stays. The old code then needs the first reviewer only: a card that waited for its second one completes at the next pass.

**Whose change it is** (`hub/teams/authorship.py`). A commit that carries the lead's own code is the lead's work, whoever committed it and whatever card the lead's commit was for: the same change (patch-id), or 5 lines in a row that the lead's commit added first. So a cherry-pick, a squash, a part of it, a touched-up or moved copy does not count as reviewed by shipping. Who was first goes by git's commit time and by when the hub was told; when they disagree it counts as the lead's. Not seen: code of the lead's that was in no commit told to the hub, and a changed copy of fewer than 5 lines.

**Who reads an address** (correction of UNREAD-ALARM). **Cause:** "has never read" was asked of the read cursor, and joining a room sets one, so on a used hub it was false for every agent. **Now:** an agent has read once it has asked for its messages (`read_inbox`, `/v1/inbox`, the stream, a room's history; written once per agent as `opened-inbox:<id>` in `hub_state`), once its cursor went forward, or when its cursor stands on a message from after it joined (readers from before this). A doorbell that only counts, and any other call, is not reading. The agent behind a bridge that runs (Slack, e-mail) counts as reading: it reads there and never asks the hub. This also corrects "nobody reads this address" for an identity without a wake that somebody put in a room. **Look first:** `hub/messages/forward.py` (`HAS_READ`, `opened`). **Tests:** `test_send_only_forward`, `test_unread_alarm`, `test_peek_setting`. **Live:** the two `--send-only` settings can stay.
**A recorder's silence:** a job that no Claude Code session ran says nothing about a session's recorder, so it no longer excuses a run that is not on record (`waits.jsonl` now says `session`). Left: a commit made outside the session on purpose, then 15 minutes of waiting; it is audited.

## After the first round: the console

Branch `sage/console-clean`, on top of `sage/second-reviewer`.

**The first dashboard is gone.** `/dashboard/classic` leads to Home, `#oauth-section` to Security. What only it could do moved: asking an idle agent to take a waiting task, and the link to a result, are in the task's drawer. A guard test allows a live stream only in the one shared helper. **Tests:** `tests/console`, `tests/dashboard`.
**One time zone.** Every time Ayman reads is in his zone (`hub/console/timefmt.py`), with a guard test over templates and texts. **A date without a time is that day where Ayman is**, the same for a directive, a task, `until` and `ask_owner`: due at its end, parked until its start. Before, it was midnight UTC, the evening before for him. A time with its zone means what it did; one without a zone is still UTC.
**Live:** agents still get times in UTC. "Late" and "on time" of cards with a bare date can move by a day. The texts of four tools changed (due date, `until`), so apps may show them as new. A directive that got a bare date before this keeps the day before. Tabs of the old page left open keep their stream until they are closed.
**Not proven here:** no browser; please run `make console-qa`, and once the hop from `/dashboard/classic#oauth-section`, and the select in a waiting task's drawer.
**Undo:** alone; stored dates stay readable.

## New settings

| Setting | Default | Values |
|---|---|---|
| `HUB_ALWAYS_ON_MACHINES` | `mini` | machine names, comma-separated |
| `HUB_BLOCKED_CLOCK` | `shadow` | off, shadow, on; `hub_state` `blocked_clock_mode` overrides |
| `HUB_DEADMAN` | `off` | off, on |
| `HUB_BRAIN_GAPS` | `off` | off, on |

## Before the merge, on the Mini

1. Bring in what `main` got after a1641a06.
2. `uv run pytest -m macos` (4 tests), `uv run pytest tests/scripts`, `make console-qa`.
3. `HUB_TESTS_STRICT=1 make check`, with a browser and Docker: strict fails on a skip for want of one.
4. Migrate a copy of the newest backup: `uv run python -m hub.db.migrate <copy>`.
5. Gates (console, Rules): the commits name no card, so `card_merge` or `card_deploy` on `enforce` refuses.
6. Merge without squashing: the merges are how the parts are read and traced later.

## Deploy

**Hub first, plugin second.** `scripts/prod.sh deploy --dry-run`, then `deploy`. It backs up, restarts the hub (which migrates), then the team supervisor, which copies the new hook, `agent-job` and `hub-card` into every team: members use them at their next hook. Personal sessions, on the MacBook too, keep the old plugin until it is updated and reloaded: do it soon.

| | Plugin 0.2.18 | Plugin 0.2.19 |
|---|---|---|
| Old hub | today | Works; the idle doorbell also rings for posts to others in rooms heard in full |
| New hub | Works, without health report; the idle doorbell can pass over a pushed message that never appeared | target |

**After the deploy**

| Part | Look at |
|---|---|
| All | `curl -s 127.0.0.1:8700/readyz`: `ready`, also after an hour |
| RECEIVED | Agent page, wake log: a good ring after a failed one |
| ALERTS | Machines page: MacBook "Asleep or away since" |
| OAUTH | Security, Connections: "live sign-in" per connector |
| MCP | `audit_log`: `mcp.*` rows with "arguments refused"; `hub_state` `tools_list:*` |
| CARDS | `schema_migrations` has 75 (76 with the second reviewer); Done column says "last 7 days" |
| EVIDENCE | `GET /v1/gates` (admin): `recorders` with version 0.2.19, `lost` 0; supervisor log `bin_refreshed` |

Tested here on Linux as an ordinary user with 4 workers, while stand-ins that answer 401 listened on the ports of the live services (as on the Mini): 45efc2e6 gave 7,537 passed, 32 skipped, 1 expected failure, 0 failed; serial 41 passed, 33 skipped (no browser). Five tests of `prod.sh status` and the done check still asked those stand-ins for /healthz: closed in the next commit, after which `tests/scripts`, `tests/public` and `test_isolation` (866 passed) reached none. ruff, format and pyright clean.

Not proven here: the macOS tests, the browser tests, bash 3.2 and a copy of the live database.

## Seen on the way, yours to decide

- `hub/db/migrate.py`: two starters at once can both apply a migration.
- `hub_teams/guard.py`: a fixed path for `lsof`.
- `agent-job`'s record of a pass stores no platform, so a Linux pass cannot be told from one on the Mini.
- `waits.jsonl` only grows; nothing trims it.
- How often is the Mini's supervisor silent for over 5 minutes by day? Each one rings.
- An idle member without a channel is no longer woken by room chatter; `needs_me` gave way to the hub's own `nudge=true`; the settle time is 10 s.

## The way back

**Whole:** if the off-site alarm is on, first set `HUB_DEADMAN=off` and restart, or ntfy rings falsely. Then `scripts/prod.sh deploy <last sha before the merge>`. Teams get the old hook back by themselves; take the user plugin back too. Migration 075 stays and the old code runs on it (checked with its own `tests/teams` and `tests/delivery`). Parked cards show as backlog, cards blocked in review as review; waits for a card or date need a person. Results still in `evidence/` are not sent. Restore the backup only if the database is damaged: newer messages are lost.

**One part:** tried with `git revert -m 1 <merge>` on the final branch. The review of the late parts (01558431) reverts cleanly alone, and that brings its faults back. The review of EVIDENCE (fe0923c9) conflicts in one test file. Every other part conflicts with a later one, because the parts share files. So for one part use its setting, or a fix on top; without either, the whole way back.
