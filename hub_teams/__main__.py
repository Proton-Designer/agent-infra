"""python -m hub_teams <command>

  supervise            the team-supervisor loop (launchd runs this): provision runs, restarts, compaction, usage, state reports
  run <run_id>         execute ONE provision run now (what the hub-node `team_launch` action does: the node learns only the run id)
  status               what this host's registry holds (teams, status)
  teardown <slug> [--delete --confirm]
                       archive a team on this host (stop, revoke its agents, delete their Keychain items, keep the charter as
                       .agent-team.archived-<date>/); --delete --confirm also removes the home dir if provisioning created it
Env: HUB_URL (http://127.0.0.1:8700), HUB_MACHINE (host name, default mini), TEAMS_STATE_DIR, TEAM_TICK_S (5), TEAM_RUN_POLL_S (1: how often the pause between ticks looks for a new run).
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path

from hub_teams import registry, runtime
from hub_teams.registry import Registry
from hub_teams.supervisor import PARTS, SERVICE
from ops import beats


def only_one(state: Path) -> int | None:
    """One supervisor on a state folder (two would both restart and type into the same members). None: another one has it; the
    lock goes with the process."""
    fd = os.open(state / "supervise.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "status":
        reg = Registry()
        print(json.dumps({s: reg.status(s) for s in reg.slugs()}))
        return 0
    if cmd == "supervise":
        lock = only_one(registry.state_dir())
        if lock is None:
            print("team-supervisor: another one runs on this state folder", file=sys.stderr)
            return 1
        beats.start(SERVICE, PARTS)  # first: what hangs in the build of the supervisor is seen too
        sup = runtime.build()
        sup.start_heartbeat()
        sup.start_machine_reports()
        sup.start_disk_watch()
        sup.start_memory_history()
        sup.start_guard_watch()
        sup.start_job_line()
        sup.start_away()
        sup.start_pause_watch()
        sup.start_signins()
        tick = float(os.environ.get("TEAM_TICK_S", "5"))
        poll = float(os.environ.get("TEAM_RUN_POLL_S", "1"))
        while True:
            began = time.monotonic()
            try:
                sup.tick()
            except Exception as e:  # noqa: BLE001  the supervisor itself never dies
                sup.log("tick_error", error=f"{type(e).__name__}: {str(e)[:120]}")
            if sup.watch_self(
                began
            ):  # SUPERVISOR-MEM: too much memory for too long: leave cleanly, launchd KeepAlive restarts us
                return 0
            sup.await_runs(tick, poll)
    if cmd == "teardown" and len(argv) >= 2 and set(argv[2:]) <= {"--delete", "--confirm"}:
        sup = runtime.build()
        out = sup.teardown.run(
            None, argv[1], None, delete="--delete" in argv, confirm="--confirm" in argv
        )
        print(json.dumps({"ok": out.ok, "failed_step": out.failed_step, "detail": out.detail}))
        return 0 if out.ok else 1
    if cmd == "run" and len(argv) == 2:
        sup = runtime.build()
        sup.api.claim_run(argv[1], "hub-node@" + sup.host)
        sup._execute(
            argv[1], str((sup.api.get_spec(argv[1]).get("run") or {}).get("action", "create"))
        )
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
