# Findings D: items 3, 13, 17

Code: main at 788d60bd. Worktree: /home/user/inv-D. Marks: PROVEN = I ran it or saw it; READ = from the code only; INFERRED = my conclusion.
Repro tests (uncommitted): `tests/test_repro_D_evidence.py`, `tests/test_repro_D_typing.py`. Each test states what should hold, so FAILED = a variant main does not cover. Passing ones named "control" show what does work.

## In short

| Item | The log says | Status now | Root cause |
|---|---|---|---|
| 3 | fixed | The 64 KB fault is fixed. The class is not: at least 9 other ways still lose a finished run, most without a log line, and nothing would notice a new silence. | Reporting is best effort and "no record" is read as "did not run". Nobody checks that recording works. |
| 13 | being built | Done for adopted teams at their next launch. **Not done for teams made from the console.** The typed fallback stays and can still merge with his typing. Several supervisor and librarian messages are typed without looking at the box at all. | Messages are delivered as keystrokes into an input line a person also uses, and that line has no owner. The safety check is optional for each caller. |
| 17 | open | No CI configuration exists. 66 failures sorted into 12 exact causes; 59 of the 66 pass on Linux once tools, user and temp folder are right. | A test result only counts on the machine and in the session that made it, and tests never say which platform they need. |

Shared cause of 3 and 17: **proof of a test run is a by-product of one Claude session on one Mac**. One run record, made by whatever runs the tests and tied to the git tree, fixes both.

---

## Item 3. Review check says tests weren't rerun when they were

### Cause chain
- Trigger (INFERRED): one machine-wide file, `evidence-spool.jsonl`, holds rows the hub did not take. Rows leave only when the *same token* reports again (`hub_hook.py:1494-1507`, `who` = hash of the token). Rows of a retired agent or a rotated token stay for ever. Up to 200 rows of about 1 KB pass 64 KB. What filled it on 2 Dec can only be seen on the Mini.
- Mechanism (PROVEN on the old hook, 61f504ee): `read_private` cuts at 65,536 characters without saying so; the cut last line raises; the handler logs one line and returns before writing. The file never changes, so every later call of every session on that machine fails the same way.
- Root cause (READ + PROVEN by the tests): three missing rules.
  1. A reader that hits its limit returns a shorter answer instead of an error. `read_private` still does; the fix only passes a larger limit in three places.
  2. A row may be destroyed before the hub has accepted it.
  3. The hub cannot tell "not run" from "not recorded", and never looks for a recorder that stopped.
- Why nobody noticed for 25 days: the only trace was `evidence: JSONDecodeError` in `hook.log`, which nothing reads. The gate only observes, so it gave warnings and blocked nothing. The warning blames the reviewer: "a re-run it names is not in the reviewer's ledger". Nothing in `hub/` asks when an agent last sent a row, and the plugin version is not reported to the hub (grep: no hits). #ops has no post about the ledger.

### Does the fix hold? Yes, for its own case
`test_the_2_dec_fault_on_the_old_version_and_the_fix_on_main` passes: old hook sends nothing five times running and leaves the file as it was; main sends. The file is bounded (200 rows, 4 MB read limit). But a session still on 0.2.16 is silenced by the over-64 KB file the *new* version keeps on purpose (PROVEN).

### Ways a finished run is still lost (all PROVEN by a failing test)

| Variant | What happens | Trace left |
|---|---|---|
| Hub away for more than 50 commands of one agent | 21 of 70 lost: only the last 50 are sent and kept | none |
| Several agents report at once while the hub is away | read, change, write back with no lock: 5 to 6 of 12 lost, three runs out of three | none |
| Hub answers 401, 403, 413, 422 or 429 | row dropped (only 0 and 5xx are kept) | none |
| One 404, from any session on the machine | recording off for **all** agents on that machine for an hour, nothing spooled | none |
| Hook killed at its 5 s limit after taking the jobs file | the background exit code is gone; the file is deleted before sending | none |
| One odd line in the jobs file | all good lines beside it lost | one log line |
| `/clear` (managed "rotate" compaction) while a job runs | the result is filed under the old session id, never read | none |
| Reviewer's clock behind the hub's | run is dated before the hand-in, so it is not found (a fast clock is handled) | none |
| Old plugin beside a new one | silenced, see above | one log line |

### Commands that really ran the check and do not count
`evidence.ran()` guesses from shell text. 23 of 30 true forms fail (PROVEN). Those that matter: `agent-job test --urgent -- ...` (our own tool's documented flag), `uv run --directory/--project/--with`, `bash -euo pipefail -c`, `sh -ec`, `(...)`, `{ ...; }`, `timeout -k 5 60`, `caffeinate -i`, `ssh mini '...'`, `docker compose run`, same arguments in another order, `./tests/x`. Safe: plain, `sh -c`, `bash -lc`, `uv run --frozen`, `cd x && ...`, `agent-job --what`, `pipefail ... | tail`.
Opposite fault, also PROVEN: `pytest -q tests/x -k one_test`, `--lf`, `--deselect` and `PYTEST_ADDOPTS=--collect-only pytest -q tests/x` all count as having run `pytest -q tests/x`. `agent-job pass record` refuses PYTEST_ADDOPTS; the ledger does not. This matters before the gate is ever set to enforce.

### Who is recorded at all

| Runner | Status | Why |
|---|---|---|
| Team member on the Mini, foreground | safe | member-evidence hook; the supervisor refreshes its copy at every deploy (READ) |
| Same, through agent-job or in the background | mostly safe | true exit kept; lost on kill, `/clear`, odd line |
| Plugin session, Mini or MacBook | at risk | runs its old plugin until reloaded; the hub cannot see the version |
| Subagent of a session | safe, INFERRED | same session id; not tried on a real Claude |
| `make check` inside `foundry ship` | safe | the session is passed on by name (READ) |
| His own terminal, ssh, cron, scheduled run without the plugin | not recorded | no session, no hook |
| Duet, Malachi, Alfred, Perplexity, me, any cloud agent | **not recorded, ever** | no plugin. The hub's words are identical to those for a made-up result (PROVEN) |
| Session with an expired sign-in or rate limit | not affected | hooks use the hub token, not the Claude account |
| Asleep or off the network | at risk | spooled, then the 50-row loss |
| Compaction | safe for the same session id | `/clear` is not |

### Same silent cut in other readers
- **Rules gate (PROVEN):** `rules_cache` and its two siblings use the same 64 KB default. A 79 KB cache reads as empty and a rule that should block "no subagents" stops blocking. Needs about 60 or more long custom rules, so unlikely today, but it fails open. The hub allows 500 characters a rule and the hook takes 100 rules, stored twice.
- Hub answer for rules: cut at 200,000 bytes, then fails to parse; old rules stay, logged. Safe.
- `hub_teams/identity.py:159,185` (256 KB and 1 MB tails) and `blocked.py` (400 KB): a single larger transcript line hides the state being looked for. Low effect (READ).
- `policies.py` tail: grows until it finds a reply. Safe, and the pattern to copy.
- `pipeline-spool.jsonl` (`hub_card.py:119-160`): no size cut, but the same unlocked rewrite and the same drop of refused rows (READ). `waits.jsonl` is never trimmed (READ).

### Fix at the root
1. **Outbox instead of spool** (`hub_hook.py`, `jobs.py`, `hub_card.py`): one file per agent, append only, under a lock. A row leaves only after the hub accepted it. A refused row is set aside and counted, never dropped. A 404 pauses sending, not recording. Jobs are filed by agent, not by session.
2. **No silent cut**: `read_private` raises when a file is larger than its limit. Callers choose; the rules gate must then keep the last good copy.
3. **Recorder health on the hub**: each report carries plugin version, a running number and how many rows were set aside. The hub alerts when an agent is working (turns, beacons) but has sent no row for 2 hours, or numbers are missing. Same alarm path as unread messages. This alone would have found 2 Dec the same day.
4. **Honest wording**: "not recorded: this agent has no recorder", "recorder silent since ...", and "ran, with another result" are three different answers.
5. **Structured runs**: agent-job and `make check` record the exact command, exit, tree and platform themselves (see item 17). Guessing from shell text stays only as fallback, and refuses narrowed runs.
Tests: every row of the tables above exists as a test already. His step: none, except reloading the plugin on the MacBook.

---

## Item 13. Hub messages typed into the terminal

### Cause chain
- Trigger: a message for an idle member whose session has no channel, or whose channel did not prove it showed the message. The hub's ladder asks for a typed doorbell (`ladder.py`, rung 3).
- Mechanism: `Tmux.type` sends the text, waits **0.8 s**, then sends Enter (`tmuxio.py:91-95`). The box is checked before, not after. hub-node looks once and then runs two commands (`hub_node/actions.py:283-284`).
- Root cause: keystrokes are used as a message channel. The input line is shared with a person, and there is no way to say "insert only if empty". The one judgement of whether typing is safe (`screen.blocker`) is called by some callers and skipped by others; `Tmux.type` itself does not require it.

### Which launches get in-chat delivery now

| Launch | In chat? | Mark |
|---|---|---|
| Adopted member (this hub's lead, eng1, eng2), launched after 04f589cd, machine allows the channel | yes | PROVEN by running the script |
| Same, still running from before | no, until its next launch | READ |
| Supervisor restart | changes nothing: running members are left alone; the channel comes only with a relaunch, resume or crash restart | READ |
| **Team made from the console (new team)** | **no**: launched with `--strict-mcp-config` and `--setting-sources project,local`, which load no plugin; no `--channels` | PROVEN, `test_a_new_teams_member_is_launched_with_the_channel` |
| Tenure, ULM, iMessage GTM | probably no: their names have the console-team form | INFERRED |
| Any launch with the development-channel setting | yes, but off, because it shows a security prompt each start | READ |
| MacBook, `scripts/claude-hub` | yes if the managed settings file is installed there, else falls back with a message | READ |
| Plain `claude` with the plugin | no. The Stop hook tells it (no keys) for 30 minutes; after that hub-node types if it is in tmux | READ |
| Librarian | yes where the file allows it | READ |
| jarvis-orch | unknown: its launcher is not in this repo | |
| Team provisioner | does not apply: a Python program with no chat | READ |
| Duet, Malachi, Alfred and other cloud agents | does not apply: no terminal | |

So the log's "makes it default for new teams" is **not what was shipped**. The commit says "adopted team members" only.

### Can it still merge with his typing? Yes (all PROVEN on real tmux)

| Case | Result |
|---|---|
| He typed before the look | safe (control passes) |
| He starts typing during the doorbell | sent as one line: `Check your hub inbox: read_inbox with mentions_only=true firstno wait, dont` |
| Same, hub-node | same merge; its gap is only some milliseconds, so rare |
| Usage pause lifted (`resume_team`, also `pause_hosted`) | no look at all: `half a line from Ayman Resume: re-read ...` is sent |
| Compaction of a console-made team | no look: `half a line from Ayman Checkpoint: ...` is sent |
| `/clear` or `/compact` step of the same | `half a line from Ayman /clear` is sent as a prompt, and the clear never happens |
| Librarian compaction (`librarian_compact.py:122-144`) | no look: merged and sent |
| Pause lifted while the agent shows him a question | text and Enter go to the dialog; Enter picks the highlighted answer **in his place** (the call is PROVEN with a fake screen; the effect on a real Claude dialog is READ) |
| `send-to-agent.sh` (lead to engineer) | no look at the box (READ); refuses the lead's own window |
| Adopted teams' compaction | looks twice first; only the 0.8 s gap remains |

`stop_team`, `pause_team` and `_end_member` type into members that are *busy*, where a permission prompt can open inside the 0.8 s (READ).

### Effects
A half-written sentence of his is sent as his own word, so it carries his authority. An agent's question can be answered by a robot. The doorbell counts as "rung" though the line was spoiled.

### Fix at the root
1. **One way to type**: `Tmux.type` becomes private. The single public function requires `screen.blocker` to say empty, types, reads the box again and presses Enter only if it holds exactly our text; otherwise it presses nothing and reports `skipped:merged`. Every caller in the supervisor, hub-node, the librarian and send-to-agent.sh go through it. A test fails if anything else calls send-keys.
2. **Do not type where he is**: if a terminal is attached to that window and had a key within the last minute, wait. A check alone can never close the last milliseconds; this makes them harmless in practice.
3. **Channel for console-made teams**: needs a launch that keeps the member's own identity and still loads the one plugin. Prove it on a throwaway session first, since strict mode loads no plugin servers.
4. **Show it**: the hub already keeps channel reports; list "running without a channel" for sessions that never asked for one too. Today `channel_state.problems` skips those (`if not s.get("wanted")`), so exactly the console-made teams are invisible.
5. Compaction by Claude's own setting instead of a typed `/compact` where possible.
His step: allow the channel on each machine once (`sudo bash integrations/claude-code/install-managed-settings.sh`), if not done on the MacBook.

---

## Item 17. Hub tests run only on the Mini

### Cause chain
- Trigger: the test queue holds heavy jobs under memory pressure (item 15).
- Root cause: (a) there is no CI configuration (no `.github`, nothing else); (b) "this tree passed" is a file in `~/.local/state/agent-jobs/green` on one machine, without platform or skipped tests (`jobs.py record_pass`); the ledger takes rows only from a Claude hook; (c) the suite never ran elsewhere, so macOS assumptions were never marked.

### The 66 failures by exact cause (PROVEN)
Method: read every trace, then re-ran the 66 in a private view of this machine with stand-ins for the BSD tools, as an ordinary user, with temp files outside `/tmp`. **59 passed, 7 stayed** (6 once uv was on the path). The stand-ins were for diagnosis only and are not a proposal.

| Cause | Tests | Kind | Honest way to green |
|---|---|---|---|
| `plutil` missing | 30 | macOS tool | One helper in `lib.sh`: use plutil where it exists, else Python's `plistlib` reads the file for real |
| `stat -f %Lp` (`prod.sh:50`), then plutil | 18 | BSD flag | Portable helper |
| `date -j` (`librarian.sh:101`) | 3 | BSD flag | Portable helper (Python) |
| `ps` cut to 80 columns: `launcher.list_processes` uses `ps -axo` without `-ww` | 3 | **Real defect on Linux**: a member that will not stop is not found and the stop is called clean | Add `-ww`; also `standdown.py:74`, `disk_sweep.py:422`, `dod_check.py:976`. `identity.py` and `guard.py` already have it |
| Run as root, which ignores read-only folders | 3 | Runner set-up | Run as an ordinary user |
| `/usr/sbin/lsof` fixed path (`foundry/ship/worktrees.py:66`) | 2 | Path | Look it up. Until then ship keeps every worktree on Linux |
| pytest's temp folder is under `/tmp`, which the hub ignores | 2 | Runner set-up | `--basetemp` elsewhere |
| `SSH_CONNECTION: unbound variable` (`tailscale-expose.sh:125`) | 1 | **Real defect with bash 5**; it stops before changing anything | `${SSH_CONNECTION:-}` |
| No zsh, uv not on the login path; then plutil | 1 | Runner set-up | Install both |
| `ps -E` shows no environment on Linux | 1 | macOS behaviour | Mac only: the test proves a macOS-specific rule |
| `libproc.dylib` | 1 | macOS library | Mac only, or read `/proc/<pid>/exe` |
| A folder takes 4 KB on ext4, 0 on APFS | 1 | Test assumes a file system | Size the test from what the disk reports |

Two tests counted under plutil need one more thing: a real `/usr/bin/tmux` leaks into `test_install_hub_node.py`. That is a test isolation gap; the test should say where to look.

Must stay Mac only: loading real launchd jobs, Keychain, libproc, `ps -E`, the curtain and microphone parts, real Tailscale. Mark them `@pytest.mark.macos` (a new marker, not `skipif`), and fail a run in which a test skipped without being on the declared list. Today skips are silent: without Docker, Neo4j, jq or tmux the suite still exits 0 (READ).

### Flakes
- Time at import: only `test_selftest_weekly.py` (the lead's engineer has it) is sensitive. I moved `NOW` back 2, 30 and 180 minutes in the other files that have it: `test_reruns.py` and `test_disk_sweep.py` are safe. `tests/trust` seemed to fail, but with a real 65 s wait all 28 pass; the shift had caused it.
- Load: 6 files with time limits, one core shared with 6 busy loops: 272 passed, 7 times slower. No flake reproduced. The tight limits carry the `serial` mark.
- `tests/hub_teams` uses real tmux and fixed waits; not stress tested.
- Not run: the full suite (by your rule), so I give no number of skipped tests.

### What makes a cloud run trustworthy
A cloud agent saying "tests passed" is only its word. The record must come from the runner, not the agent:
1. Record: commit, **tree hash**, platform, runner image, exact command, exit, counts and names of skipped tests, start and end, link to the log.
2. Source: either GitHub Actions, where the hub itself reads the result for that commit from GitHub, so no agent can write it; or a runner with its own hub identity that only it holds. The first is simpler and also covers Duet, Malachi and me.
3. Gate: the review check accepts "this tree passed on Linux" from the record, whoever asked. `ship` needs Linux full pass **and** the short Mac-only part on the Mini. `pass check` must include the platform, or a Linux pass would skip the Mac tests.
4. A run that skipped anything outside the declared list is not a pass.

| Runner | Usable today? |
|---|---|
| Mini | yes, the only one that counts |
| MacBook | tests would run; its passes are not seen by the Mini |
| Duet, Malachi, me | can run; 66 fail; result cannot be recorded |
| GitHub Actions, Linux | nothing set up. Needs his yes: private repo minutes may cost |
| GitHub Actions, macOS | not needed if the Mac-only part stays small |

---

## Tried to disprove
- 3: "the fix is enough". Holds for the cut file; failed for the nine variants.
- 13: "the two looks before typing are enough". Failed: the gap comes after the second look.
- 13: "new teams get it through the machine's setting". Ran the script with the setting allowed: they do not.
- 17: "these are all just macOS tests". False: two are real defects in product code.
- 17: my own suspicion of `tests/trust` was wrong, see above.

## Not reproducible from here
What filled the spool on 2 Dec; whether bash 3.2 on the Mini accepts the unset variable (its test passes there, so INFERRED yes); a real Claude dialog or real channel; the running members' actual command lines.

## Needed from the Mini (read only)
1. `ls -l ~/.local/state/agent-hub/sessions/evidence-spool.jsonl`, the number of rows per `who`, and `grep -c "evidence:" hook.log hook.log.1`.
2. Rows per agent per day in the `evidence` table since 27 Dec: has recording really resumed for everyone?
3. For each running member, does its command line contain `--channels`? Which teams are adopted, which console-made? How is jarvis-orch started?
4. Does the managed settings file exist, on the Mini and on the MacBook? Plugin version on each.
5. `ps -axo command= </dev/null 2>/dev/null | awk '{print length}' | sort -n | tail -1` run from a launchd job: if it is about 80, the missing `-ww` also affects the Mini.
6. Supervisor log: how many `doorbell ... rung` a day since 28 Dec.

## Commands and real output
```
uv run pytest -q tests/test_repro_D_evidence.py            38 failed, 8 passed
uv run pytest -q tests/test_repro_D_typing.py              7 failed, 2 passed  (+ the open-question test, run alone: 1 failed)
  submitted: 'Check your hub inbox: read_inbox with mentions_only=true firstno wait, dont'
  submitted: 'half a line from Ayman /clear'
  21 runs dropped, hook.log says ''
  lost 5 of 12 / 6 of 12 / 6 of 12; hook.log: ''
  cache of 79112 bytes read as empty
uv run pytest -q <the 66>                                  66 failed
  ... with BSD stand-ins, ordinary user, other temp folder  7 failed, 59 passed
uv run pytest -q tests/gates/test_evidence.py tests/gates/test_reruns.py   40 passed
```
