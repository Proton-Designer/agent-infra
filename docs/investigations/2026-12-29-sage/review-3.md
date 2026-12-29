# Review 3: items 3, 13, 14, 15, 16, 17, 18

Code 788d60bd. The authors' repro tests fail for the reasons they state (D 46 failed / 10 passed, E 19 failed / 22 passed). My tests, uncommitted: `inv-D/tests/test_review_3_{typing,ps}.py`, `inv-E/tests/test_review_3_{jobs,curtain}.py`. Some fail on purpose, to show a gap in a proposed fix.

## Corrections that change the plan

1. **13:** "type, re-read, Enter only if exact" does not close the merge. I tested a design that does.
2. **15:** the reused-pid block is real but unlikely; a smaller fix covers more.
3. **15:** a reduced job under "warn" is not shown to be safe. Visibility first.
4. **17:** the `ps` "real defect on Linux" is wrong; pytest causes it.
5. **14:** `canLift()` as written uncovers the Mini on short tap losses that heal today.
6. **18:** the machine is the MacBook (all 58 rows).

## Item 13, typing. Status and cause: STANDS. Fix: STANDS WITH CORRECTION

**Author's design, run on real tmux with a real attached client**
- He types between the re-read and Enter: sent merged (`...firstno wait`).
- He types before the re-read: nothing is sent, but our text stays in his box. Every later ring returns `input_not_empty`, and his own Enter sends both. The findings miss this.

**A design that closes it.** tmux stamps `#{session_activity}` at every key from a client, before the pane sees it, and runs one command list without serving clients in between:
1. Note the time, then read the box; it must be empty (`screen.blocker`).
2. ONE tmux command: `if-shell -F "session_activity older than step 1 minus 2 s"`, then `paste-buffer -p` and `send-keys Enter`; else do nothing.

The screen catches old text, the stamp catches new keys even before they are drawn, and nothing of ours is left behind.

| Test | Result |
|---|---|
| 40 s of random typing against constant rings | 563 rung, 0 merged, 0 of his 18 lines harmed |
| Key pressed after the look | refused, his letter kept |
| Real Claude Code 2.1.358 (offline, dummy key): doorbell, `/clear`, `/compact keep: ...`, 50-line text | each submitted at once; the 0.8 s pause is not needed |

Limits: a dialog that opens by itself between look and paste is not covered (some 10 ms instead of 0.8 s), so do not type into busy members (`stop_team`, `pause_team`, `_end_member`). `send-keys` from elsewhere is not stamped. Check once on the Mini's tmux. 2 s after his last key is enough; a minute is not needed.

**Console-made teams without the channel: STANDS, but deliberate, not forgotten.** `docs/runbooks/agent-teams-host.md:29` says "No channel by default" (the development flag shows a security prompt no agent may approve). `launcher.py:9-11` says members run without user settings because the plugin would give them another identity. 87b85240 names adopted members only. The log's "default for new teams" is still open work.
- Missed variant: members added from the console to an **adopted** team take the same branch (`spec.observed` is false), so they have no channel either.
- Missed: `send-to-agent.sh:101` presses Enter again up to three times while its text is still in the box, so it sends his added words too.
- The channel cannot replace typed `/clear` and `/compact`, so the typing fix ships first.

## Item 15, queue

**Unbounded hold: STANDS.** The hold at "warn" is deliberate (80e76818; `test_jobs.py:167` pins it; the docstring says "Nothing starts while the OS reports memory pressure"). No commit or document considers a time limit, so the missing limit is an oversight. "Only closing apps ends it" is too strong: macOS can also swap out. That "warn" lasted all 9 h needs `waits.jsonl`.

**Reused pid: STANDS WITH CORRECTION.**
- Real: `_alive` accepts any process with that number.
- "Exactly when this can happen" is wrong for the planned reboot: TERM, HUP and INT all remove the ticket (tested). Only a kill -9, crash or power loss leaves one.
- The first look by any job or `status` deletes a leftover ticket unless its pid is in use at that moment. "For ever" then means as long as that other program lives.
- Pid + start time + boot id still misses a stopped waiter (SIGSTOP), which blocks the lane (tested).
- Smaller fix: each waiter holds an **flock on its own ticket**, as slots already do. The OS frees it on death and reboot. Create the file under a temporary name, lock, rename; keep the pid in the name for older copies. A stopped waiter keeps its lock, so also let others pass a head ticket that has not refreshed its time for 60 s.

**Reduced run under "warn" after 20 min: NOT PROVABLE HERE.** Reasons not to ship it blind:
- 72340de9 records that one busy `make check` pushed the Mini to "warn" by itself.
- The log has 11.8 GB of swap in use. Hub, Neo4j, supervisor and agents share those 16 GB.
- The simulation cannot show safety. It assumes 0.4 GB for a job, never produces "critical", and has no slowdown.
- Fewer workers and `nice` do not limit memory, and the suite's time limits may fail falsely under swap.

Order:
- (a) Record the wait when it starts, `status` says "on hold", the lead is told at 30 min. No risk.
- (b) Record peak memory per job for some days.
- (c) Then allow one job under "warn", alone, only if its measured peak fits, stopped at "critical", behind a setting that is off by default.
- (d) Lasting answer: a runner off the Mini.

## Item 17, Linux failures. STANDS WITH CORRECTION

All 66 fail again. My sample:

| Cause | My check |
|---|---|
| plutil; `stat -f`; `date` | traces agree |
| Root ignores read-only folders | 3 of 3 pass without that privilege |
| Temp folder under /tmp | 2 of 2 pass elsewhere |
| lsof path, libproc, uv not found | traces agree |
| `SSH_CONNECTION` unset | **real defect**, confirmed with bash 5.2 |
| `ps` cut to 80 | **wrong cause**, see next |

`ps -axo` through a pipe is not cut on Linux (344 of 344 characters). pytest imports `readline`, which puts `COLUMNS=80` into the process environment behind Python's back; `os.environ` does not show it. `launcher.list_processes` run without pytest sees whole lines. So no false clean stop there. `-ww` is still right: it fixes the 3 tests (3 pass) and guards against an inherited COLUMNS. Whether macOS cuts under launchd is open; D's question 5 answers it.

No CI, passes tied to one machine: STANDS. Ship first: `-ww`, `${SSH_CONNECTION:-}`, the portable helpers, the `macos` marker.

## Item 3, evidence ledger. STANDS WITH CORRECTION

The cut spool and its fix hold. The loss variants are real in the hook, but not equal:
- Matter: 50-row limit, unlocked rewrite (lost again in my run), kill before send, old plugin beside new, `/clear`.
- Hook behaviour shown, but not that the hub ever answers so: 401, 403, 413, 422, 429. The odd jobs line is synthetic, since only agent-job writes there.
- "Fail open" was chosen (75e05ded). Failing **silently** was not.

Fix: "no row for 2 hours while working" gives false alarms for agents that only read or use hub tools. Better: the hook counts what it saw and reports that count beside the rows; the hub alerts on a difference. Ship first: lock, no 50-row loss, log every drop, count. Shell-text guessing can wait: verdicts are filled from the ledger (48083c91).

## Item 14, curtain. STANDS WITH CORRECTION

- The gaps are real. The `continueOnError` claim matches the Hammerspoon docs. `doEvery` has no such parameter, so use `hs.timer.new(s, fn, true):start()`.
- "A new silent state (uncovered)" is a **documented choice**: README line 27. Only the missing notice is a gap.
- **`canLift` must not lift on a tap that is only switched off.** macOS disables a slow tap; the 5 s watchdog revives it. Checking every 3 s uncovered the screen in 8 of 15 disable moments (fake Hammerspoon); with "restart the tap, then look again", none.
- `tap:isEnabled()` may stay true after Accessibility is revoked (unverified). Also check `hs.accessibilityState()`, and test once with SSH open.
- Matching by physical key needs a fixed US key table with Shift. `hs.keycodes.map` follows the layout.
- Outside watchdog: require two stale readings, or a wake from sleep restarts Hammerspoon needlessly. `curtain off` should poll some seconds, not fail after one.

Ship first: tap restart plus lift, safe timers, honest exit codes.

## Item 16. STANDS
Read at becbb6c: three plain `docker run -d`, no restart policy or volume, refusal while they exist (start.sh:38, 73, 103, 113). With memory short I prefer `--resume` over `unless-stopped`; ULM decides.

## Item 18. STANDS WITH CORRECTION
- Host proven: MacBook, never the Mini. Asleep rather than offline still needs `pmset -g log`.
- "The hub has no notion of a sleeping machine" is too broad: `teams/service.py:753`, `teams/status.py:23` and `teams/delivery.py:46` treat sleep as normal. **Only `vitals.py` does not**, so the cause is narrower and the fix smaller.
- Ship first: one constant for always-on hosts (`mini`). Others change state silently: no push, no #ops line. The host name goes into the line. The migration can follow. Always-on after 5 min: agree.

## Shared cause
"A state only an outside event can end has no deadline, owner or observer" fits 15, 16 and the missing Mini alarm. It does **not** fit 18: there the observer works and misjudges.
