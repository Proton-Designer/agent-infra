"""Memory holds the test queue: is the right owner named? The evening of 1 Jan, 17:47-18:06, at a third of its size: a drill
whose database runs outside the drill's own process tree, an ordinary test beside it, and a third job that cannot start because
memory says "warn". The real `agent-job` on a job folder of its own, with a made-up pressure level; nothing is switched on, so it
only writes what it would do, and nothing is sent."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from hub_teams import jobs
from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, row

DRILLER, TESTER, WAITER = "agent-hub-2-engineer-2", "tenure-company-brain-engineer-2", "agent-hub-eng1"  # fmt: skip
HOLD_S, LOOK_S = 5, 180
DATABASE_MB, TEST_MB = 220, 150  # the drill's own tree is small: its database is what weighs


def _hog(mb: int) -> list[str]:
    return [sys.executable, "-c", f"import time; x = bytearray({mb} << 20); time.sleep(600)"]


def _replay(c: copy.Copy, r: Result, count_outside: bool) -> None:
    root = c.root / f"memory-{r.key}"
    drill_copy = root / "drill-copy"
    (root / "state" / "teams").mkdir(parents=True)
    members = [{"agent_id": a, "parent": None if a == DRILLER else DRILLER} for a in (DRILLER, TESTER, WAITER)]  # fmt: skip
    (root / "state" / "teams" / "replay.json").write_text(
        json.dumps({"spec": {"members": members}})
    )
    pressure, free = root / "pressure", root / "free"
    pressure.write_text("1")
    free.write_text("80")
    gone = (jobs.HELD, jobs.WORKERS, jobs.URGENT, jobs.SESSION, jobs.RESULT_SESSION, "HUB_TOKEN", "HUB_TOKEN_FILE")  # fmt: skip
    env = {k: v for k, v in os.environ.items() if k not in gone} | {
        "AGENT_JOBS_DIR": str(root / "jobs"),
        "TEAMS_STATE_DIR": str(root / "state"),
        "AGENT_JOBS_PRESSURE_FILE": str(pressure),
        "AGENT_JOBS_FREE_FILE": str(free),
        "AGENT_JOBS_TEST_SLOTS": "2",
        "AGENT_JOBS_MEMORY_HOLD_S": str(HOLD_S),
        "AGENT_JOBS_DRILL_BASE": str(drill_copy if count_outside else root / "not-counted"),
    }
    started: list[subprocess.Popen] = []

    def start(who: str, argv: list[str], what: str) -> None:
        p = subprocess.Popen(argv, env=env | {"AGENT_TEAM_AGENT": who}, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip
        started.append(p)
        c.ledger.process(p.pid, what)

    def job(who: str, lane: str, what: str, command: list[str]) -> None:
        start(who, [sys.executable, jobs.__file__, lane, "--what", what, "--", *command], f"memory replay {lane}")  # fmt: skip

    try:
        job(DRILLER, "drill", "the drill with its own database", _hog(1))
        job(TESTER, "test", "an ordinary test", _hog(TEST_MB))
        # the database: started aside, as launchd starts it, and known only by the drill's folder in its command line
        start(DRILLER, [*_hog(DATABASE_MB), str(drill_copy / "neo4j" / "conf")], "memory replay database")  # fmt: skip
        holders = [root / "jobs" / f for f in ("drill.holder", "heavy.holder")]
        if copy.wait_for(lambda: all(h.exists() for h in holders), 60, 0.5) is None:
            raise RuntimeError("the two running jobs did not start")
        time.sleep(3)  # both hold their memory
        pressure.write_text("2")
        t0 = time.time()
        job(WAITER, "test", "the test that waits", ["/usr/bin/true"])

        def would() -> str:
            try:
                lines = (root / "jobs" / "door.jsonl").read_text().splitlines()
            except OSError:
                return ""
            return next((d["would_say"] for x in lines if "would_say" in (d := json.loads(x))), "")

        took = copy.wait_for(lambda: bool(would()), LOOK_S, 2)
        said = would()
        r.detected = said or f"nothing within {LOOK_S} s"
        r.recovered = f"said after {time.time() - t0:.0f} s; nothing stopped" if took is not None else ""  # fmt: skip
        alive = all(p.poll() is None for p in started)
        r.says = "nothing sent (off); every job still running" if alive else "a job ended"
        r.colour = GREEN if said.startswith(f"would ask {DRILLER} because its drill") and alive else RED  # fmt: skip
    finally:
        for p in reversed(started):
            if p.poll() is None:
                p.terminate()  # agent-job passes it on to its job
        for p in started:
            try:
                p.wait(30)
            except subprocess.TimeoutExpired:
                p.kill()


@row("memory-names-drill", "memory / swap", "1 Jan 17:47-18:06: memory holds the queue; the drill with its own database must be named")  # fmt: skip
def names_drill(c: copy.Copy, r: Result) -> None:
    _replay(c, r, True)


@row("memory-planted", "planted check", "the same evening with the drill's database not counted: this row must turn red")  # fmt: skip
def planted(c: copy.Copy, r: Result) -> None:
    _replay(c, r, False)
