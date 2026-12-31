# Running tests in a Claude cloud session

`scripts/cloud_run.py` starts a Claude cloud session from this machine, lets it run one command on one pushed commit, and reads the
report back. The session has a machine of its own (4 processors, 16 GB), so a long check does not wait for the Mini or slow it down.
Tried on 31 Dec 2026 with Claude Code 2.1.358: started in 3 seconds, a small run was reported within 2 minutes.

```bash
scripts/cloud_run.py start <commit> <topic>                       # make check
scripts/cloud_run.py start <commit> <topic> --cmd "uv run pytest -q tests/teams" --minutes 20
scripts/cloud_run.py start <commit> <topic> --split 3              # the full check over 3 machines at once; one result
scripts/cloud_run.py list
scripts/cloud_run.py result <topic>                                # exit 0 passed, 1 failed, 3 no report yet
scripts/cloud_run.py ring <topic> "one more message"
```

- **What it needs:** a Claude account that is signed in here and may use cloud sessions, the GitHub access that account already has, and
  a folder Claude Code already knows (run it there). No saved task and no token.
- **What it costs:** plan usage of that account, little, because the session only starts a script and waits. The machine is free.
- **Limits:** 6 machines at once, 20 starts an hour, for everybody on this Mac together (`MAX_RUNNING`, `MAX_STARTS_PER_HOUR`); a split
  check counts with all its parts. A run without a report after 2 hours is "silent".
- **The report** is one file on the branch `claude/run-<topic>`, written by the script from the log. The branch is as public as the
  repository: never put a secret or a private name in a command. Delete old ones with `git push origin --delete claude/run-<topic>`.
- **It is not proof.** Gates and releases count runs on the Mini only: Linux skips the macOS tests, a cloud machine has no
  browser (a split check leaves those files out), and a report comes from a machine
  nobody here controls. Read [tests-on-linux.md](tests-on-linux.md) for what a green Linux run does and does not say.
- `claude --cloud` needs a terminal, so the script gives it one; `claude -p "..." --cloud <session>` reaches a running session.

## Red there, green on the Mini (31 Dec 2026)

A cloud run of `main` is not all green. These are known; anything else in a report is worth a look:

- `tests/scripts/test_setup_account.py`, 5 tests: there is no zsh.
- `tests/sources/test_messages_reader_install.py`, 6 tests: Linux links in another order.
- Now and then, when the machine is busy: two compaction tests of `tests/hub_teams/test_engine.py`, and
  `tests/teams/test_waits.py::test_a_job_held_in_the_real_queue_is_seen_and_the_queue_is_left_as_it_was`. Run them alone before you
  believe them.

Every other red test of the first full cloud run was a real fault: seven of them, in cards that had passed on their own.
