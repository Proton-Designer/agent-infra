# Issue log fixes: review and release guide

Branch `sage/issue-log` (e6e18cb7), base 14d4389b. "Item" = number in the Agent Hub Issue Log.

## Summary

**In:** items 1 to 7, 9, 10, 12, 18, 19, 21; parts of 8, 17, 20. **Not in:** 11, 13 to 16.

**Order to review:** as below; later parts use earlier ones. One part: `git diff <merge>^1 <merge>`.

**Off by default:** off-site alarm, projects without a note. **Only counting:** the clock for blocked cards. **The rest works from the first start.**

**First start on the live database**

| When | What happens |
|---|---|
| Migration 075 | Blockers left open on cards that do not wait are closed; two columns and a trigger are added |
| First minute | Cards blocked on somebody who is gone pass to their team's lead ("Your turn"). Cards of revoked agents become nobody's |
| First minutes | Agents are rung for direct mail of the last 24 h that never rang. An open unread outage that Ayman was never told of is pushed once |
| First hour | One line for sign-ins that ran out over two days ago; a push for a last one that ran out since |
| First pass against git | Cards finished in the last 7 days get a mark if an unreviewed commit shipped |
| Boards and lists | Cards finished over 7 days ago disappear (shown on request) |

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

## JOIN commits

| Commit | What |
|---|---|
| 7d4ad754 | A refused look is no proof of reading; a stalled read is retried at once |
| a0e06e15 | One rule for "its machine is asleep" (`machines.service.away`) |
| bb07e788 | `/readyz` no longer keeps a stopped hub in memory |
| bef2e4d0, a4b89bd2, 55bce693, e6e18cb7 | Tests only |

## New settings

| Setting | Default | Values |
|---|---|---|
| `HUB_ALWAYS_ON_MACHINES` | `mini` | machine names, comma-separated |
| `HUB_BLOCKED_CLOCK` | `shadow` | off, shadow, on; `hub_state` `blocked_clock_mode` overrides |
| `HUB_DEADMAN` | `off` | off, on |
| `HUB_BRAIN_GAPS` | `off` | off, on |

## Before the merge, on the Mini

1. Bring in `main` (714b0909, TYPE-ONCE). No conflicts, but `test_no_script_calls_a_macos_form_past_the_helpers` then fails on `scripts/overnight/watchdog.sh`: use the helper or exempt it.
2. `uv run pytest -m macos` (4 tests), `uv run pytest tests/scripts`, `make console-qa`.
3. `HUB_TESTS_STRICT=1 make check`, with a browser and Docker: strict fails on a skip for want of one. Between 07:00 and 23:00 Dallas time `test_aymans_queued_push_is_dropped_when_the_card_needs_him_no_more` mostly fails: the test hub's own loop releases the queue by the real clock. Fix the test first.
4. Migrate a copy of the newest backup: `uv run python -m hub.db.migrate <copy>`.
5. Gates (console, Rules): the commits name no card, so `card_merge` or `card_deploy` on `enforce` refuses.
6. Merge without squashing, or no part can be reverted alone.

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
| CARDS | `schema_migrations` has 75; Done column says "last 7 days" |
| EVIDENCE | `GET /v1/gates` (admin): `recorders` with version 0.2.19, `lost` 0; supervisor log `bin_refreshed` |

## The way back

**Whole:** if the off-site alarm is on, first set `HUB_DEADMAN=off` and restart, or ntfy rings falsely. Then `scripts/prod.sh deploy <last sha before the merge>`. Teams get the old hook back by themselves; take the user plugin back too. Migration 075 stays and the old code runs on it (checked with its own `tests/teams` and `tests/delivery`). Parked cards show as backlog, cards blocked in review as review; waits for a card or date need a person. Results still in `evidence/` are not sent. Restore the backup only if the database is damaged: newer messages are lost.

**One part** (`git revert -m 1 <merge>`, tried on e6e18cb7):

| Part | Result |
|---|---|
| EVIDENCE, LINUX-TESTS, late events | Reverts cleanly alone |
| Old tool lists | Revert 55bce693 too; `block_task` then names `ask_owner` where it is not offered |
| Reminders | Only after late events: `late.py` imports `reminders.py` |
| RECEIVED, ALERTS, OAUTH, MCP, CARDS (first merge), ALIVE | Conflicts with later parts: use the settings or the whole way back |
