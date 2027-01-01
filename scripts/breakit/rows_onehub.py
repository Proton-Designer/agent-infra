"""Only one hub (phase 1): a wrapper killed alone, a second hub started by hand, a restart with a left-over hub, and each with
its repair switched off (planted), which must turn red or the row proves nothing."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from scripts.breakit import copy, guard, rows_brain, rows_node
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row, said_since, service_pid

WITHIN_S = 20.0
SECOND_PORT = 18701
# the second hub with its lock switched off, for the planted row only
NO_LOCK = "import sys; from hub.db import owner; owner.take = lambda *a, **k: None; from hub import serve; raise SystemExit(serve.main(sys.argv[1:]))"


def restart_hub(c: copy.Copy, takeover: str) -> None:
    c.stop_job("hub")
    c.start_hub(hub_argv(c), takeover=takeover, DRILL_FAULT=str(c.root / "state" / "fault"))
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError(f"the copy's hub is not ready: {c.answer()[1]}")
    c.note_family("hub")


def services(c: copy.Copy, module: str) -> list[int]:
    """The live processes that ARE the service (not the wrappers above it), of the copy only: by the module in their argv."""
    out = subprocess.run(
        ["/bin/ps", "-axwwo", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout
    found = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if command.startswith(f"{sys.executable} -m {module}"):
            found.append(int(pid))
    return found


def _kill_wrapper(c: copy.Copy, name: str) -> tuple[int, int]:
    """SIGKILL to ops/supervise.py alone; returns (the service's pid before, the wrapper's)."""
    family = c.family(name)
    if len(family) < 3:
        raise RuntimeError(f"the copy's {name} has no process under its wrapper")
    os.kill(family[1], signal.SIGKILL)
    return family[-1], family[1]


def _after_kill(c: copy.Copy, r: Result, name: str, module: str, old: int, answering) -> None:
    t0 = time.time()

    def well() -> bool:
        return copy.ledger.started_at(old) is None and len(services(c, module)) == 1 and answering()

    took = copy.wait_for(well, 90)
    c.note_family(name)
    left = services(c, module)
    r.detected = "by the next start: the record of the group it started"
    r.recovered = (
        f"{took:.0f} s, one process"
        if took is not None
        else f"not within 90 s; {len(left)} process(es), old one alive: {copy.ledger.started_at(old) is not None}"
    )
    r.says = f"{said_since(c, t0)}; {_incidents(c)}"
    r.colour = GREEN if took is not None and took <= WITHIN_S else RED


def _incidents(c: copy.Copy) -> str:
    try:
        lines = (c.data / "run" / "incidents.jsonl").read_text().splitlines()
    except OSError:
        return "no line in incidents.jsonl"
    return f"incidents.jsonl: {lines[-1][-150:]}" if lines else "no line in incidents.jsonl"


def _orphan_ends(c: copy.Copy, old: int) -> None:
    if copy.ledger.started_at(old) is not None:
        os.killpg(old, signal.SIGKILL)  # the drill's own: the rows after need the port


def _wrapper_row(c: copy.Copy, r: Result, takeover: str) -> None:
    restart_hub(c, takeover)
    (c.data / "run" / "incidents.jsonl").unlink(missing_ok=True)
    old = service_pid(c)
    _kill_wrapper(c, "hub")
    try:
        _after_kill(c, r, "hub", "scripts.breakit.faulty_hub", old, c.up)
    finally:
        _orphan_ends(c, old)


@row(
    "hub-wrapper-crash",
    "hub (8700)",
    "kill -9 of ops/supervise.py alone, between launchd's process and the hub (takeover on)",
)
def hub_wrapper_crash(c: copy.Copy, r: Result) -> None:
    _wrapper_row(c, r, "on")


@row(
    "planted-takeover-off",
    "planted check",
    "the wrapper killed alone with the takeover off: this row must turn red",
)
def planted_takeover_off(c: copy.Copy, r: Result) -> None:
    _wrapper_row(c, r, "off")


def _presence(c: copy.Copy) -> list[tuple]:
    import sqlite3

    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(
            "SELECT agent_id, connected, status FROM presence ORDER BY agent_id"
        ).fetchall()
    finally:
        con.close()


def _second(c: copy.Copy, r: Result, argv: list[str]) -> None:
    rows_node.ensure(c)  # somebody is connected, so a presence reset would show
    assert c.alarms
    before, t0 = _presence(c), time.time()
    log = c.logs / "second-hub.log"
    guard.port(SECOND_PORT, free=True)
    with log.open("w") as out:
        second = subprocess.Popen(
            argv,
            cwd=c.root,
            env=c.env(),
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    c.ledger.process(second.pid, "a second hub")
    try:
        seen: list[tuple] = before
        while time.time() - t0 < 60:
            if (now := _presence(c)) != before:
                seen = now
            time.sleep(0.5)
        ended = second.poll()
    finally:
        if second.poll() is None:
            os.killpg(second.pid, signal.SIGKILL)
            second.wait()
    said = [x for x in log.read_text().splitlines() if "another hub" in x]
    started = "Application startup complete" in log.read_text()
    r.detected = (
        "at its start, before anything else: " + said[0][-120:]
        if said
        else ("NOT: its start-up ran" if started else "?")
    )
    r.recovered = (
        f"it ended by itself with {ended}"
        if ended is not None
        else "it was still running after 60 s"
    )
    r.says = f"presence rows {'unchanged' if seen == before else 'CHANGED'}; alarm address: {said_since(c, t0)}"
    r.colour = GREEN if seen == before and not started and not c.alarms.since(t0) else RED


@row(
    "hub-second-start",
    "hub (8700)",
    "a second hub started by hand on the same database (another port), watched for 60 s",
)
def second_start(c: copy.Copy, r: Result) -> None:
    _second(c, r, [sys.executable, "-m", "hub.serve", "--port", str(SECOND_PORT)])


@row(
    "planted-lock-off",
    "planted check",
    "the same second hub with its lock switched off: this row must turn red",
)
def planted_lock_off(c: copy.Copy, r: Result) -> None:
    _second(c, r, [sys.executable, "-c", NO_LOCK, "--port", str(SECOND_PORT)])


@row(
    "restart-with-orphan",
    "hub (8700)",
    "the wrapper killed alone (takeover practice, as shipped), then the restart step of a deploy",
)
def restart_with_orphan(c: copy.Copy, r: Result) -> None:
    restart_hub(c, "practice")
    old = service_pid(c)
    _kill_wrapper(c, "hub")
    try:
        time.sleep(25)  # two starts fail meanwhile: neither may make the record forget the old hub
        plist = c.root / "jobs" / (guard.LABEL_PREFIX + "hub.plist")
        script = f'source "{c.repo}/integrations/launchd/lib.sh"; LAUNCHD_REAP=1 LAUNCHD_FREE_PORTS={copy.HUB_PORT} LAUNCHD_FREE_PORTS_S=30 launchd_reload "$1" "$2"'
        t0 = time.time()
        done = subprocess.run(["/bin/bash", "-c", script, "x", guard.label(guard.LABEL_PREFIX + "hub"), str(plist)], env=c.env(), capture_output=True, text=True, timeout=200, check=False)  # fmt: skip
        took = copy.wait_for(lambda: copy.ledger.started_at(old) is None and c.up(), 90)
        c.note_family("hub")
        r.detected = f"the restart step: exit {done.returncode}" + (
            ", left-over processes killed" if "left processes behind" in done.stderr else ""
        )
        r.recovered = (
            f"job loaded, a new hub answers {time.time() - t0:.0f} s after the step began"
            if took is not None and c.loaded("hub")
            else f"no: job loaded {c.loaded('hub')}, old alive {copy.ledger.started_at(old) is not None}"
        )
        r.says = (done.stderr.strip().splitlines() or ["nothing"])[-1][:200]
        r.colour = GREEN if done.returncode == 0 and took is not None and c.loaded("hub") else RED
    finally:
        _orphan_ends(c, old)


@row(
    "brain-mcp-wrapper-crash",
    "brain-mcp (8710)",
    "kill -9 of ops/supervise.py alone above brain-mcp (takeover on)",
)
def brain_wrapper_crash(c: copy.Copy, r: Result) -> None:
    if c.loaded("brain-mcp"):
        c.stop_job("brain-mcp")
    rows_brain.ensure(c, "brain-mcp", takeover="on")
    old = c.family("brain-mcp")[-1]
    _kill_wrapper(c, "brain-mcp")
    try:
        _after_kill(
            c,
            r,
            "brain-mcp",
            "scripts.breakit.brainrun mcp",
            old,
            lambda: rows_brain.answering(c, "brain-mcp"),
        )
    finally:
        _orphan_ends(c, old)


def _reload_step(c: copy.Copy, plist) -> subprocess.CompletedProcess[str]:
    """What `prod.sh restart` and a deploy run for the hub: launchd_reload of the NEW checkout with the same switches."""
    script = f'source "{c.repo}/integrations/launchd/lib.sh"; LAUNCHD_REAP=1 LAUNCHD_FREE_PORTS={copy.HUB_PORT} launchd_reload "$1" "$2" && launchd_wait_healthy "$1" http://127.0.0.1:{copy.HUB_PORT}/healthz'
    return subprocess.run(["/bin/bash", "-c", script, "x", guard.label(guard.LABEL_PREFIX + "hub"), str(plist)], env=c.env(), capture_output=True, text=True, timeout=300, check=False)  # fmt: skip


@row(
    "restart-deploy-rollback",
    "deploy",
    "the restart step of a deploy four times: same code, to the old code without the lock, forward again, restart",
)
def restart_deploy_rollback(c: copy.Copy, r: Result) -> None:
    old_repo = Path(os.environ.get("DRILL_OLD_REPO") or c.repo.parent / "h2-release3")
    if (
        not (old_repo / "ops" / "supervise.py").exists()
        or "--takeover" in (old_repo / "ops" / "supervise.py").read_text()
    ):
        raise RuntimeError(
            f"no checkout of the code without phase 1 at {old_repo} (set DRILL_OLD_REPO)"
        )
    restart_hub(c, "practice")
    serve = [sys.executable, "-m", "hub.serve", "--host", "127.0.0.1", "--port", str(copy.HUB_PORT)]
    new_job = (copy.chain(c.repo, serve, "hub", c.data, "practice"), c.env())
    old_job = (copy.chain(old_repo, serve), c.env(PYTHONPATH=str(old_repo)))
    said = []
    for what, (argv, env) in (
        ("restart", new_job),
        ("rollback to old code", old_job),
        ("deploy of the new", new_job),
        ("restart again", new_job),
    ):
        old = c.family("hub")[-1]
        t0 = time.time()
        done = _reload_step(c, c.job_file("hub", argv, env))
        ok = (
            done.returncode == 0
            and copy.ledger.started_at(old) is None
            and len(services(c, "hub.serve")) == 1
        )
        c.note_family("hub")
        said.append(f"{what}: {'up in' if ok else 'FAILED after'} {time.time() - t0:.0f} s")
        if not ok:
            said.append((done.stderr.strip().splitlines() or [""])[-1][:150])
            break
    r.detected = "the step waits for /healthz"
    r.recovered = "; ".join(said)
    r.says = "no message"
    r.colour = GREEN if not any("FAILED" in x for x in said) else RED
