"""THE KEEPER ON ORDINARY DAYS: every service of the copy runs, the keeper may repair all of them, and something ordinary happens.
It must restart NOTHING and say nothing. Then one service is really frozen: it must be repaired, and only that one. Also the
trial rows that were missing: the local model, the librarian's watcher, the resource manager, hub and supervisor gone at once."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable

from scripts.breakit import copy, guard, rows_brain, rows_deploy, rows_neo4j, rows_node, team
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, keeper_lines, row, said_since

STAND_INS = {
    "ollama": "sh.brew.ollama",
    "librarian": "com.agent-infra.librarian",
    "resources": "com.agent-infra.resources",
}
ALL = (*copy.KEPT, *STAND_INS)
# chains of launchd's job, ops/supervise.py and the service: the service is the third. The others are the job's own process
WRAPPED = ("hub", "brain-mcp", "brain-indexer")
STEP = re.compile(r"^[\w-]+: (term|kill|load|would |gave up|said so|started it again)")
SETTLE_S = 130.0  # two runs of the keeper: what an event leaves behind is judged
FROZEN_LIMIT_S = 1500.0  # the longest sign of life (12 minutes), three looks and the repair
AWAY_S = 3600.0  # how long Google is away


def restarts(lines: list[str]) -> list[str]:
    """What the keeper did, would have done, or told Ayman: not its notes that something is well again."""
    return [x for x in lines if STEP.match(x) and "(it answers again)" not in x]


def _short(lines: list[str]) -> str:
    return "; ".join(lines)[:300] or "nothing"


def stand_in(c: copy.Copy, name: str) -> None:
    if c.loaded(name):
        return
    argv, env = [sys.executable, "-m", "scripts.breakit.sign", name], c.env()
    if name == "ollama":
        (c.root / "state" / "ollama_standin").write_text("")  # the drill's launchctl knows its job
    live = STAND_INS[name]
    spec = plistlib.loads(c.job_file(name, argv, env).read_bytes())
    (c.agents / f"{live}.plist").write_bytes(plistlib.dumps({**spec, "Label": live}))  # "installed"
    c.start_job(name, argv, env)
    c.note_family(name)


def keeper_on_all(c: copy.Copy) -> None:
    c.stop_job("keeper")
    (c.data / "run" / "keeper.json").write_text(json.dumps({"at": time.time(), "services": {}}))
    c.start_keeper(on=",".join(ALL))


def brain(c: copy.Copy) -> None:
    """The Brain at work: without it the heartbeat tells Ayman of a Brain that fails, whatever a row does."""
    rows_neo4j.ensure(c)
    # the real ping of the drill's Neo4j: without it brain-mcp answers 503
    rows_brain.ensure(c, "brain-mcp", DRILL_REAL_PING="1")


def whole(c: copy.Copy) -> None:
    """Every service the keeper looks after runs, and the keeper may repair each one."""
    brain(c)
    rows_brain.ensure(c, "brain-indexer")
    rows_node.ensure(c)
    team.ensure(c)
    for name in STAND_INS:
        stand_in(c, name)
    keeper_on_all(c)


def service_of(c: copy.Copy, name: str) -> int:
    family = c.family(name)
    if name in WRAPPED:
        if len(family) < 3:
            raise RuntimeError(f"the copy's {name} has no process under its wrapper")
        return family[2]
    if not family:
        raise RuntimeError(f"the copy's {name} has no process")
    return family[-1] if name == "neo4j" else family[0]


def freeze(c: copy.Copy, name: str) -> tuple[bool, str]:
    """A real freeze (SIGSTOP). (repaired, and nothing else touched; what to write down)."""
    old = service_of(c, name)
    before, t0 = len(keeper_lines(c)), time.time()
    os.kill(old, signal.SIGSTOP)
    try:
        took = copy.wait_for(
            lambda: any(
                x.startswith(f"{name}: ") and "(it answers again)" in x
                for x in keeper_lines(c)[before:]
            ),
            FROZEN_LIMIT_S,
            5,
        )
        gone = copy.ledger.started_at(old) is None
    finally:
        if copy.ledger.started_at(old) is not None:
            os.kill(old, signal.SIGCONT)
    c.note_family(name)
    others = [x for x in restarts(keeper_lines(c)[before:]) if not x.startswith(f"{name}: ")]
    back = took is not None and gone
    text = f"{name} frozen: " + (
        f"repaired in {time.time() - t0:.0f} s" if back else "NOT repaired"
    )
    text += "; nothing else touched" if not others else f"; ALSO: {_short(others)}"
    return back and not others, text


def healthy(c: copy.Copy) -> None:
    """The heartbeat sees nothing wrong before the event: else what Ayman is told afterwards says nothing about the event."""

    def fine() -> bool:
        try:
            return (c.data / "heartbeat" / "fails").read_text().strip() == "0"
        except OSError:
            return False

    if copy.wait_for(fine, 180, 5) is None:
        raise RuntimeError("the copy's heartbeat finds a fault before the event")


def day(c: copy.Copy, r: Result, event: Callable[[copy.Copy], str], frozen: str) -> None:
    """`event` does the ordinary thing and returns what shows that it happened; it raises when it did not."""
    healthy(c)
    mark, t0 = len(keeper_lines(c)), time.time()
    happened = event(c)
    time.sleep(SETTLE_S)
    wrote, said = keeper_lines(c)[mark:], said_since(c, t0)
    bad = restarts(wrote)
    ok, text = freeze(c, frozen)
    r.detected = f"{happened}; the keeper restarted " + ("NOTHING" if not bad else _short(bad))
    r.recovered = text
    r.says = said
    r.note = f"the keeper wrote: {_short(wrote)}"
    r.colour = GREEN if not bad and ok else RED


def _day(c: copy.Copy, r: Result, event: Callable[[copy.Copy], str], frozen: str) -> None:
    try:
        whole(c)
        time.sleep(SETTLE_S)
        day(c, r, event, frozen)
    finally:
        c.stop_job("keeper")
        c.start_keeper()


# ---------------------------------------------------------------------------------------------------------------- deploys


def slow_release(d: rows_deploy.Deploys, seconds: int) -> str:
    """A commit whose hub takes that long to start, as a long migration does."""
    head = "def main(argv: list[str] | None = None) -> int:\n"
    text = d.git("show", f"{d.a}:hub/serve.py") + "\n"
    if head not in text:
        raise RuntimeError("hub/serve.py has no main() to make slow")
    slow = f"    import time\n\n    time.sleep({seconds})  # a long start\n"
    (d.src / "hub" / "serve.py").write_text(text.replace(head, head + slow))
    return d.commit(f"a release whose hub takes {seconds} s to start")


def _release_goes_through(c: copy.Copy) -> str:
    d = rows_deploy.deploys(c)
    sha, t0 = slow_release(d, 240), time.time()
    done = d.run(sha, LAUNCHD_HEALTHY_S="420")
    if done.returncode or d.deployed() != sha:
        raise RuntimeError(f"the deploy did not go through: {(done.stdout + done.stderr)[-300:]}")
    return f"a deploy of {time.time() - t0:.0f} s (the new hub took 240 s to start)"


def _release_rolled_back(c: copy.Copy) -> str:
    d = rows_deploy.deploys(c)
    t0 = time.time()
    done = d.run(d.bad, soak=60)
    if not done.returncode or d.deployed() != d.a:
        raise RuntimeError(f"the release was not rolled back: {done.stdout[-300:]}")
    return f"a deploy rolled back after {time.time() - t0:.0f} s"


def _deploy_day(c: copy.Copy, r: Result, event: Callable[[copy.Copy], str], frozen: str) -> None:
    d = rows_deploy.deploys(c)
    try:
        whole(c)
        d.start_at(d.a)
        time.sleep(SETTLE_S)
        day(c, r, event, frozen)
    finally:
        d.end()
        c.stop_job("keeper")
        c.start_keeper()


@row("day-deploy", "ordinary day", "a whole deploy, the new hub 4 minutes in starting")
def day_deploy(c: copy.Copy, r: Result) -> None:
    _deploy_day(c, r, _release_goes_through, "hub")


@row("day-deploy-rollback", "ordinary day", "a release that is rolled back")
def day_rollback(c: copy.Copy, r: Result) -> None:
    _deploy_day(c, r, _release_rolled_back, "brain-mcp")


def keeper_without_quiet(c: copy.Copy) -> None:
    """The keeper of the copy with its quiet rule for a deploy cut out, where scripts/keeper.sh takes it from first."""
    good = c.data / "run" / "keeper.good"
    good.mkdir(parents=True, exist_ok=True)
    files = re.search(r'^FILES="([^"]+)"$', (c.repo / "scripts" / "keeper.sh").read_text(), re.M)
    if not files:
        raise RuntimeError("scripts/keeper.sh names no FILES")
    for name in files.group(1).split():
        shutil.copy(c.repo / "ops" / name, good / name)
    run = good / "keeper_run.py"
    rule = "deploying=hold.deploying(data, DEPLOY_MIN) or restarting(data, now, table),"
    if rule not in run.read_text():
        raise RuntimeError("the quiet rule is not where it was: nothing to switch off")
    run.write_text(run.read_text().replace(rule, "deploying=False,  # planted"))


@row(
    "planted-no-quiet",
    "planted check",
    "the same long deploy with the keeper's quiet rule for a deploy switched off: must turn red",
)
def planted_no_quiet(c: copy.Copy, r: Result) -> None:
    d = rows_deploy.deploys(c)
    try:
        whole(c)
        d.start_at(d.a)
        keeper_without_quiet(c)
        time.sleep(SETTLE_S)
        mark, t0 = len(keeper_lines(c)), time.time()
        try:
            happened = _release_goes_through(c)
        except RuntimeError as e:
            happened = f"the deploy failed ({str(e)[:80]})"
        wrote = keeper_lines(c)[mark:]
        bad = restarts(wrote)
        r.detected = f"{happened}; the keeper restarted " + (_short(bad) if bad else "NOTHING")
        r.recovered = "not tried"
        r.says = said_since(c, t0)
        r.note = f"the keeper wrote: {_short(wrote)}"
        r.colour = RED if bad else GREEN
    finally:
        shutil.rmtree(c.data / "run" / "keeper.good", ignore_errors=True)
        d.end()
        c.stop_job("keeper")
        c.start_keeper()


# ------------------------------------------------------------------------------------------------------------ the nights


def _backups(c: copy.Copy) -> str:
    """The real backup, back to back for 6 minutes, of a database made 150 MB big."""
    for folder in (c.data, c.data / "backups", c.data / "backups" / "hub"):
        folder.mkdir(exist_ok=True)
        folder.chmod(0o700)
    con = sqlite3.connect(c.db, timeout=60)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS drill_ballast(b BLOB)")
            for _ in range(150):
                con.execute("INSERT INTO drill_ballast VALUES (randomblob(1048576))")
    finally:
        con.close()
    runs, end = 0, time.monotonic() + 360
    while time.monotonic() < end:
        done = subprocess.run(
            [sys.executable, "-m", "ops", "backup"], cwd=c.repo, env=c.env(), capture_output=True, text=True, timeout=300, check=False
        )  # fmt: skip
        if done.returncode:
            raise RuntimeError(f"the backup failed: {(done.stdout + done.stderr)[-300:]}")
        runs += 1
        time.sleep(5)
    size = max(p.stat().st_size for p in (c.data / "backups" / "hub").glob("hub-*.db"))
    return f"{runs} backups of {size // 2**20} MB in 6 minutes"


@row("day-backup", "ordinary day", "the nightly backup running")
def day_backup(c: copy.Copy, r: Result) -> None:
    try:
        _day(c, r, _backups, "brain-indexer")
    finally:
        shutil.rmtree(c.data / "backups" / "hub", ignore_errors=True)
        con = sqlite3.connect(c.db, timeout=60)
        with con:
            con.execute("DROP TABLE IF EXISTS drill_ballast")
        con.close()


def _night_jobs(c: copy.Copy) -> str:
    """Self-test, sweep and brain-nightly stand-ins at once, each under the job noter as the live ones are."""
    names = ("selftest", "disk-sweep", "brain-nightly")
    t0 = time.time()
    for name in names:
        argv = [sys.executable, "-I", "-S", str(c.repo / "ops" / "job.py"), name, "--every", "26h", "--", sys.executable, "-m", "scripts.breakit.sign", "night", "300"]  # fmt: skip
        c.start_job(name, argv, c.env(), every=86400)  # runs once, now

    def good(name: str) -> bool:
        try:
            got = json.loads((c.data / "run" / "jobs" / f"{name}.json").read_text())
        except (OSError, ValueError):
            return False
        return (got.get("good") or 0) >= t0

    try:
        if copy.wait_for(lambda: all(good(n) for n in names), 480, 5) is None:
            raise RuntimeError("the night jobs did not come to a good end")
    finally:
        for name in names:
            c.stop_job(name)
    return f"three night jobs ran {time.time() - t0:.0f} s side by side and ended well"


@row("day-night-jobs", "ordinary day", "the nightly jobs (self-test, sweeps, brain-nightly)")
def day_night_jobs(c: copy.Copy, r: Result) -> None:
    _day(c, r, _night_jobs, "hub-node")


# ------------------------------------------------------------------------------------------------ a busy and a sleeping Mac


def _heavy_load(c: copy.Copy) -> str:
    """Swap nearly full, as the keeper learns it: the resource manager's level file says danger, and the services answer late
    (stopped 20 s, running 4 s). The Mac itself is not loaded."""
    level = c.root / "state" / "teams" / "resources.json"
    slowed = [service_of(c, n) for n in ("hub", "brain-mcp", "brain-indexer", "ollama")]
    seen: set[str] = set()

    def all_of(sig: int) -> None:
        for pid in slowed:
            if copy.ledger.started_at(pid) is not None:
                os.kill(pid, sig)

    def look() -> None:
        level.write_text(json.dumps({"level": {"name": "danger"}}))
        try:
            memory = json.loads((c.data / "run" / "keeper.json").read_text())
        except (OSError, ValueError):
            return
        seen.update(n for n, m in memory.get("services", {}).items() if m.get("slow"))

    level.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + 480
    try:
        while time.monotonic() < end:
            look()
            all_of(signal.SIGSTOP)
            time.sleep(20)
            look()
            all_of(signal.SIGCONT)
            time.sleep(4)
    finally:
        all_of(signal.SIGCONT)
        level.unlink(missing_ok=True)
    if not seen:
        raise RuntimeError("the keeper never found a service slow: the row shows nothing")
    return f"8 minutes at danger, the keeper found slow: {', '.join(sorted(seen))}"


@row(
    "day-heavy-load",
    "ordinary day",
    "8 minutes of heavy load: swap nearly full, services answer late",
)
def day_heavy_load(c: copy.Copy, r: Result) -> None:
    _day(c, r, _heavy_load, "team-supervisor")


# longer than a sign of life of either may be silent (3 and 5 minutes), and three looks on top
TEAM_SILENT_S = 600.0


def _team_silent(c: copy.Copy, danger: bool) -> str:
    """The supervisor and hub-node silent all along, longer than their signs of life may be. With the Mac at danger neither may be
    restarted. The planted half is the same silence with no danger said: the keeper restarts them, and the row turns red (unless
    the Mac's own load is above the keeper's line, which holds it back by itself)."""
    level = c.root / "state" / "teams" / "resources.json"
    names = ("team-supervisor", "hub-node")
    pids = [service_of(c, n) for n in names]
    seen: set[str] = set()
    level.parent.mkdir(parents=True, exist_ok=True)
    say = json.dumps({"level": {"name": "danger" if danger else "normal"}})
    end = time.monotonic() + TEAM_SILENT_S
    try:
        level.write_text(say)
        for pid in pids:
            os.kill(pid, signal.SIGSTOP)
        while time.monotonic() < end:
            time.sleep(20)
            level.write_text(say)
            try:
                memory = json.loads((c.data / "run" / "keeper.json").read_text())
            except (OSError, ValueError):
                continue
            seen.update(n for n, m in memory.get("services", {}).items() if m.get("slow"))
    finally:
        for pid in pids:
            if copy.ledger.started_at(pid) is not None:
                os.kill(pid, signal.SIGCONT)
        level.unlink(missing_ok=True)
    if danger and not set(names) <= seen:
        raise RuntimeError(
            f"the keeper found only these slow: {sorted(seen)}; the row shows nothing"
        )
    how = "at danger" if danger else "with no danger said"
    return (
        f"{TEAM_SILENT_S / 60:.0f} minutes {how} with the supervisor and hub-node silent all along"
    )


@row(
    "day-heavy-load-team",
    "ordinary day",
    "heavy load with the supervisor and hub-node themselves silent for 10 minutes",
)
def day_heavy_load_team(c: copy.Copy, r: Result) -> None:
    _day(c, r, lambda at: _team_silent(at, True), "brain-mcp")


@row(
    "planted-team-silent",
    "planted check",
    "the same silence of the supervisor and hub-node with no danger said: this row must turn red",
)
def planted_team_silent(c: copy.Copy, r: Result) -> None:
    _day(c, r, lambda at: _team_silent(at, False), "brain-mcp")


def _quiet(c: copy.Copy) -> str:
    try:
        return str(json.loads((c.data / "run" / "keeper.json").read_text()).get("quiet") or "")
    except (OSError, ValueError):
        return ""


def _mac_slept(c: copy.Copy) -> str:
    """Three hours asleep, as the keeper sees it: its own last run and the heartbeat's last run are that old, and the services
    are slow for a moment after waking. The Mac is not put to sleep."""
    c.stop_job("keeper")
    names = ("hub", "brain-mcp", "brain-indexer", "team-supervisor", "hub-node", *STAND_INS)
    pids = [service_of(c, n) for n in names]
    long_ago = time.time() - 3 * 3600
    try:
        for pid in pids:
            os.kill(pid, signal.SIGSTOP)
        time.sleep(30)
        memory = json.loads((c.data / "run" / "keeper.json").read_text())
        (c.data / "run" / "keeper.json").write_text(json.dumps({**memory, "at": long_ago}))
        beat = c.data / "heartbeat" / "beat"
        if beat.exists():
            os.utime(beat, (long_ago, long_ago))
        c.start_keeper(on=",".join(ALL))
        first = copy.wait_for(lambda: "did not run" in _quiet(c), 45, 1)
    finally:
        for pid in pids:
            if copy.ledger.started_at(pid) is not None:
                os.kill(pid, signal.SIGCONT)
    if first is None:
        raise RuntimeError(f"the keeper did not see that time had passed: {_quiet(c)!r}")
    return "the keeper's first run after waking: it did not run for a while"


@row("day-mac-slept", "ordinary day", "the Mac asleep for hours and awake again")
def day_mac_slept(c: copy.Copy, r: Result) -> None:
    _day(c, r, _mac_slept, "neo4j")


# --------------------------------------------------------------------------------------------------- starts and stops

# neo4j's own command, after the seconds written in $DRILL_SLOW
LATE = 'd=$(cat "$DRILL_SLOW" 2>/dev/null); rm -f "$DRILL_SLOW"; sleep "${d:-0}"; exec "$0" "$@"'


def _slow_start(c: copy.Copy) -> str:
    slow_neo4j, root = c.root / "state" / "slow_neo4j", c.root / "neo4j"
    slow_neo4j.write_text("180")
    (c.root / "state" / "slow").write_text("90")  # the drill's hub reads it at its start
    c.stop_job("hub")
    c.stop_job("neo4j")
    t0 = time.time()
    env = c.env(NEO4J_CONF=str(guard.inside(root / "conf", c.root)), DRILL_SLOW=str(slow_neo4j))
    c.start_job("neo4j", ["/bin/sh", "-c", LATE, rows_neo4j.NEO4J, "console"], env)
    c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"))
    hub = copy.wait_for(c.up, 300, 2)
    neo = copy.wait_for(rows_neo4j.answering, 400, 2)
    hub_s, neo_s = hub or 0.0, (time.time() - t0) if neo is not None else 0.0
    c.note_family("hub")
    c.note_family("neo4j")
    if hub is None or neo is None or hub_s < 85 or neo_s < 170:
        raise RuntimeError(f"not the slow start meant: hub {hub}, neo4j {neo}")
    return f"the hub took {hub_s:.0f} s to start, Neo4j {neo_s:.0f} s"


@row("day-slow-start", "ordinary day", "a slow start: the hub 90 s, Neo4j 3 minutes")
def day_slow_start(c: copy.Copy, r: Result) -> None:
    _day(c, r, _slow_start, "hub")


def _planned_stop(c: copy.Copy) -> str:
    """As `prod.sh stop hub` does it: the note first (ops/offnote.py), then out of launchd."""
    label = "com.agent-infra.hub"
    note = [sys.executable, "-I", "-S", str(c.repo / "ops" / "offnote.py")]
    subprocess.run([*note, "write", label, "--why", "planned", "--until", "open"], env=c.env(), check=True, timeout=30)  # fmt: skip
    try:
        copy.launchctl("bootout", copy.job("hub"))
        time.sleep(480)
        stayed = not c.loaded("hub")
    finally:
        subprocess.run([*note, "clear", label], env=c.env(), check=True, timeout=30)
    if not c.loaded("hub"):
        c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"))
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError("the copy's hub did not come back")
    c.note_family("hub")
    return "the hub stopped on purpose for 8 minutes, " + (
        "and left stopped" if stayed else "and LOADED AGAIN"
    )


@row("day-planned-stop", "ordinary day", "a planned stop of the hub, with its note")
def day_planned_stop(c: copy.Copy, r: Result) -> None:
    _day(c, r, _planned_stop, "brain-mcp")


def _google_away(c: copy.Copy) -> str:
    flag = c.data / "google_away"
    flag.write_text("")
    red = looks = 0
    try:
        end = time.monotonic() + AWAY_S
        while time.monotonic() < end:
            time.sleep(60)
            looks += 1
            red += c.answer("/healthz", copy.INDEXER_PORT)[0] == 503
    finally:
        flag.unlink(missing_ok=True)
    if red < looks - 5:
        raise RuntimeError(f"the indexer was red in only {red} of {looks} looks")
    return f"Google away for an hour, the indexer red in {red} of {looks} looks"


@row("day-google-away", "ordinary day", "internet or Google away for an hour")
def day_google_away(c: copy.Copy, r: Result) -> None:
    _day(c, r, _google_away, "brain-indexer")


# ------------------------------------------------------------------------------------------------------ the missing trials


def _trial(c: copy.Copy, r: Result, name: str) -> None:
    try:
        brain(c)
        stand_in(c, name)
        keeper_on_all(c)
        time.sleep(SETTLE_S)
        healthy(c)
        t0 = time.time()
        ok, text = freeze(c, name)
        r.detected = "by the keeper"
        r.recovered = text
        r.says = said_since(c, t0)
        r.note = "a stand-in: the keeper's side only"
        r.colour = GREEN if ok else RED
    finally:
        c.stop_job("keeper")
        c.start_keeper()


@row("ollama-hang", "local model (11434)", "the local model frozen (a stand-in)")
def ollama_hang(c: copy.Copy, r: Result) -> None:
    _trial(c, r, "ollama")


@row("librarian-hang", "librarian", "the librarian's watcher frozen (a stand-in)")
def librarian_hang(c: copy.Copy, r: Result) -> None:
    _trial(c, r, "librarian")


@row("resources-hang", "resource manager", "the resource manager frozen (a stand-in)")
def resources_hang(c: copy.Copy, r: Result) -> None:
    _trial(c, r, "resources")


@row("hub-and-supervisor-gone", "hub and supervisor", "both unloaded at once and forgotten")
def both_gone(c: copy.Copy, r: Result) -> None:
    try:
        brain(c)
        team.ensure(c)
        keeper_on_all(c)
        time.sleep(SETTLE_S)
        healthy(c)
        before = len(keeper_lines(c))
        c.stop_job("team-supervisor", note=False)
        c.stop_job("hub", note=False)
        t0 = time.time()
        took = copy.wait_for(lambda: c.up() and c.loaded("team-supervisor"), 480, 5)
        time.sleep(SETTLE_S)
        c.note_family("hub")
        c.note_family("team-supervisor")
        steps = restarts(keeper_lines(c)[before:])
        r.detected = _short(steps) if steps else "not by the keeper"
        r.recovered = f"both back after {took:.0f} s" if took is not None else "not within 480 s"
        r.says = said_since(c, t0)
        only = all(x.startswith(("hub: load", "team-supervisor: load")) for x in steps)
        r.colour = GREEN if took is not None and only else RED
    finally:
        c.stop_job("keeper")
        c.start_keeper()
