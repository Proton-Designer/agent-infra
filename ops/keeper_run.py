"""THE KEEPER, one run: look (keeper_look), judge (keeper.decide), remember, then at most one step (keeper_hands). scripts/keeper.sh
starts it once a minute with whatever Python works. Standard library only, and no syntax newer than Python 3.9.

  keeper_run.py                   one run
  keeper_run.py report            what it may do, how each service is, what it did last
  keeper_run.py check             can it work at all? One judgement without a step, nothing written (the deploy asks this)
  keeper_run.py pause 2h "why"    no repairs for that long (30m, 2h, at most 24h); looking goes on, and it ends by itself
  keeper_run.py resume

HUB_KEEPER_ON (environment or prod.env, read at every run) names the services it may really repair, by comma; empty = none: for every
other one it writes one line "would ...". Files in <data>/run: keeper.lock, keeper.json (its memory), keeper.pause, beats/keeper.json
(its sign of life), incidents.jsonl (shared with ops/supervise.py), say/keeper-<service>.txt (scripts/heartbeat.sh sends it), boot.json and
boots.jsonl (what came back after a restart of the Mac: ops/keeper_boot.py)."""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import re
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import door  # noqa: E402
import hold  # noqa: E402
import incidents  # noqa: E402
import keeper_boot  # noqa: E402
import keeper_hands as hands  # noqa: E402
import keeper_look as eyes  # noqa: E402
import offnote  # noqa: E402
import supervise  # noqa: E402
import venv_repair  # noqa: E402
from keeper import BOOT_GRACE_S, World, decide  # noqa: E402
from keeper_table import TABLE  # noqa: E402

RUN_S = 45  # a run that takes longer is ended by its own alarm
RESTART_MIN = 60  # the mark of `prod.sh restart`: older than this = left behind, whoever it names
DEPLOY_MIN = 120  # a deploy that hangs must not silence the keeper for ever
PAUSE_MAX_S = 24 * 3600
HEARTBEAT = "com.agent-infra.heartbeat"
HEARTBEAT_S = 300  # scripts/heartbeat.sh runs every minute and leaves a file at its end
TAIL = 40


def data_dir() -> str:
    return os.environ.get("AGENT_INFRA_DATA") or os.path.expanduser(
        "~/Library/Application Support/agent-infra"
    )


def agents_dir() -> str:
    return os.environ.get("AGENTS_DIR") or os.path.expanduser("~/Library/LaunchAgents")


def setting(name: str, data: str) -> str:
    """The environment wins, else the last NAME= line of prod.env, which is read and never run."""
    if name in os.environ:
        return os.environ[name]
    found = ""
    try:
        with open(os.path.join(data, "prod.env")) as f:
            for line in f:
                if line.startswith(name + "="):
                    found = line.split("=", 1)[1].strip().strip("\"'")
    except (OSError, UnicodeDecodeError):
        pass
    return found


def may_repair(data: str) -> frozenset:
    named = {n.strip() for n in setting("HUB_KEEPER_ON", data).split(",")}
    return frozenset(s.name for s in TABLE if s.name in named)


def read(path: str) -> dict:
    try:
        with open(path) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def write(path: str, doc: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


def pause_until(data: str, now: float) -> float:
    until = read(os.path.join(data, "run", "keeper.pause")).get("until")
    if isinstance(until, (int, float)) and now < until <= now + PAUSE_MAX_S:
        return float(until)
    return 0.0


def restarting(data: str, now: float, table: dict) -> bool:
    """`prod.sh restart` is at work. Its mark names it: one that was killed leaves the mark behind, and the service it had just
    switched off. A process that got the same number later started after the mark was made."""
    path = os.path.join(data, "restart.lock")
    try:
        at = os.stat(path).st_mtime
        with open(path) as f:
            pid = f.read(32).strip()
    except (OSError, UnicodeDecodeError):
        return False
    if now - at >= RESTART_MIN * 60:
        return False
    if not pid.isdigit() or not table:  # an older prod.sh names nobody; or nobody can be looked up
        return True
    return int(pid) in table and table[int(pid)][1] <= at + 1


def world(data: str, now: float) -> World:
    table, boot = supervise.processes(), supervise.boot_session()
    off = (s.name for s in TABLE if offnote.counts(offnote.read(s.label), now, table, boot))
    return World(
        now=now,
        boot_age=eyes.boot_age(now),
        load=eyes.load_per_core(),
        danger=eyes.danger(now),
        deploying=hold.deploying(data, DEPLOY_MIN) or restarting(data, now, table),
        paused=pause_until(data, now) > 0,
        off=frozenset(off),
        on=may_repair(data),
    )


def incident(run: str, note: dict) -> None:
    line = incidents.add(
        run, note["service"] + ":keeper", note["what"], note["did"], note["held"], "keeper"
    )
    print("keeper: {at} {key} {what}; {did}".format(**line), file=sys.stderr, flush=True)


def say(run: str, service: str, text: str) -> None:
    """A sentence for Ayman, sent once by scripts/heartbeat.sh; "" takes it back."""
    path = os.path.join(run, "say", f"keeper-{service}.txt")
    if text:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = os.path.join(os.path.dirname(path), f".keeper-{service}.{os.getpid()}")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(text + "\n")
        os.replace(tmp, path)
    elif os.path.exists(path):
        os.unlink(path)


def act(step, run: str) -> str:
    s = next(s for s in TABLE if s.name == step.service)
    if step.do == "term":  # loaded, but without a process: there is nothing to stop, only to start
        return hands.term(s.label) if step.pid else hands.start(s.label)
    if step.do == "kill":
        if eyes.job(s.label) != (True, step.pid):  # the look is some seconds old
            return "it has another process by now"
        return hands.kill(step.pid, os.path.join(run, f"{s.name}.json"))
    return hands.load(s.label, os.path.join(agents_dir(), s.label + ".plist"))


def heartbeat_late(data: str, now: float) -> bool:
    """Its file is old. No file: it never ran here, or it is of an older release."""
    try:
        return now - os.stat(os.path.join(data, "heartbeat", "beat")).st_mtime > HEARTBEAT_S
    except OSError:
        return False


def start_heartbeat(run: str) -> None:
    """It hangs (launchd starts no second run beside it) or is not started: ended and started. It is a job that runs every minute
    anyway and keeps nothing open, so this is not practice."""
    loaded, pid = eyes.job(HEARTBEAT)
    if not loaded:
        return  # taken out on purpose, or launchctl cannot say
    if pid:
        hands.kill(pid, os.path.join(run, "heartbeat.json"))
    failed = hands.start(HEARTBEAT)
    incident(
        run, {"service": "heartbeat", "what": failed or "it had not come to its end for 5 minutes", "did": "started it again", "held": not failed}
    )  # fmt: skip


def beat(run: str, now: float) -> None:
    write(
        os.path.join(run, "beats", "keeper.json"),
        {"at": now, "boot": supervise.boot_session(), "pid": os.getpid(), "parts": {"run": now}},
    )


def one_run(data: str) -> int:
    run = os.path.join(data, "run")
    os.makedirs(run, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(run, "keeper.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("keeper: another run is at work", file=sys.stderr)
            return 0
        _look_judge_act(data, run)
    finally:
        os.close(fd)
    return 0


def _look_judge_act(data: str, run: str) -> None:
    memory = os.path.join(run, "keeper.json")
    answers = eyes.look_at_all(TABLE, agents_dir())
    now = time.time()
    before = read(memory)
    around = world(data, now)
    mending = venv_is_due(data, run, answers, around)
    if (
        mending
    ):  # nothing else is judged meanwhile: restarts cure nothing while the folder is broken
        around = dataclasses.replace(around, mending=True)
    found = decide(TABLE, before, answers, around)
    # remembered BEFORE the step: a run that dies in the middle must not do the same again without knowing it. And without a
    # memory (a full disk) the limits could not be kept: no step then.
    late = not found.state["quiet"] and heartbeat_late(data, now)
    last = before.get("heartbeat")
    again = not isinstance(last, (int, float)) or not 0 <= now - last < HEARTBEAT_S
    found.state["heartbeat"] = now if late and again else last if late else None
    write(memory, found.state)
    for note in found.notes:
        incident(run, note)
    told = {s for s, m in found.state["services"].items() if m["told"] or m["blocked"]}
    for s in TABLE:
        if s.name not in told:
            say(run, s.name, "")
    for service, sentence in found.say:
        say(run, service, sentence)
    if found.step is not None:
        supervise.mark_repair(run, found.step.service)
        failed = act(found.step, run)
        if failed:
            incident(
                run, {"service": found.step.service, "what": failed, "did": f"{found.step.do} did not work", "held": False}
            )  # fmt: skip
    if mending:  # after what is remembered: the worker takes the deploy lock
        venv_repair.start(data)
    if late and again:
        start_heartbeat(run)
    beat(run, now)
    try:  # after the sign of life: a launchctl that hangs here must not make the keeper look dead
        after_a_restart(run, answers, around)
    except Exception as e:  # noqa: BLE001  a list is never a reason to miss a run
        print(f"keeper: the list after a restart: {type(e).__name__}", file=sys.stderr)
    # last: it may take a while, and nothing above depends on it
    look_at_the_door(data, run, now, found.state["quiet"], free=found.step is None)


def venv_is_due(data: str, run: str, answers: dict, around: World) -> bool:
    """A broken .venv of the deploy folder gets its one try now (ops/venv_repair.py); never while a deploy, a pause or a start of
    the Mac is at work. Whatever goes wrong here, the run goes on."""
    if around.deploying or around.paused or around.boot_age < BOOT_GRACE_S:
        return False
    ok = {name: a.ok for name, a in answers.items() if a.installed}
    try:
        mode = setting("HUB_VENV_REPAIR", data) or "practice"
        return venv_repair.plan(mode, data, run, ok, around.off, around.now) == "run"
    except Exception as e:  # noqa: BLE001  the services are looked after whatever the folder check does
        print(f"keeper: the look at the Python folder: {type(e).__name__}", file=sys.stderr)
        return False


def after_a_restart(run: str, answers: dict, around: World) -> None:
    """What came back by itself after a restart of the Mac (ops/keeper_boot.py)."""
    path, boot = os.path.join(run, "boot.json"), supervise.boot_session()
    before = read(path)
    wanted = {s.name: s.called for s in TABLE if s.name in answers and answers[s.name].installed and s.name not in around.off}  # fmt: skip
    unloaded: list = []
    if before.get("boot") != boot or not before.get("done") or before.get("missing"):
        table = supervise.processes()
        unloaded = keeper_boot.jobs(
            agents_dir(),
            {s.label for s in TABLE},
            lambda label: eyes.job(label)[0],
            lambda label: offnote.counts(offnote.read(label), around.now, table, boot),
        )
    well = [name for name, a in answers.items() if a.ok]
    state = keeper_boot.look(before, boot, around.boot_age, around.now, wanted, well, unloaded)
    if state == before:
        return
    write(path, state)
    if state["done"] and not before.get("done") and not state["unseen"]:
        keeper_boot.keep(run, state)
    say(run, "restart", keeper_boot.sentence(state, wanted))


def look_at_the_door(data: str, run: str, now: float, quiet: str, free: bool) -> None:
    """The public address from outside (ops/door.py). One repair at a time: tailscaled is touched only in a run in which the
    keeper took no other step, and only when HUB_KEEPER_ON names it."""
    base = setting("HUB_PUBLIC_BASE_URL", data)
    if not base:
        return
    memory = os.path.join(run, "door.json")
    named = {n.strip() for n in setting("HUB_KEEPER_ON", data).split(",")}
    loaded, pid = eyes.job(door.LABEL)
    if not loaded:
        return  # taken out on purpose, or launchctl cannot say
    try:
        every = float(setting("DOOR_EVERY_S", data) or door.EVERY_S)  # the drill looks more often
    except ValueError:
        every = door.EVERY_S
    got = door.judge(
        read(memory),
        door.Look(base, pid, data),
        now,
        door.NAME in named,
        quiet,
        every,
        begin=lambda m: write(memory, m),
        busy=not free,
    )
    write(memory, got.memory)  # before the step, as for every step
    for note in got.notes:
        incident(run, note)
    if got.say is not None:
        say(run, "door", got.say)
    if got.step:
        failed = hands.term(door.LABEL) if got.step == "term" else ""
        if got.step == "kill" and eyes.job(door.LABEL) == (True, pid):
            # there is no wrapper record for tailscaled: with the file missing, only what runs below its pid is ended
            failed = hands.kill(pid, os.path.join(run, "tailscaled.json"))
        if failed:
            incident(run, {"service": "door", "what": failed, "did": f"{got.step} did not work", "held": False})  # fmt: skip


def check(data: str) -> int:
    """Nothing is written and no step is taken."""
    now = time.time()
    answers = eyes.look_at_all(TABLE, agents_dir())
    decide(TABLE, read(os.path.join(data, "run", "keeper.json")), answers, world(data, now))
    unknown = [s.name for s in TABLE if s.name not in answers]
    print("keeper: can work" + (f"; no look at {', '.join(unknown)}" if unknown else ""))
    return 0 if answers else 1


def _when(t: float) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(t))


def report(data: str) -> int:
    now = time.time()
    memory, on = read(os.path.join(data, "run", "keeper.json")), may_repair(data)
    services = memory.get("services")
    services = services if isinstance(services, dict) else {}
    last = memory.get("at")
    print("last run: " + (_when(last) if isinstance(last, (int, float)) else "never"))
    if memory.get("quiet"):
        print(f"not judging now: {memory['quiet']}")
    if until := pause_until(data, now):
        print(f"paused until {_when(until)}")
    for s in TABLE:
        m = services.get(s.name) or {}
        mode = "repairs" if s.name in on else "practice"
        print(f"  {s.name:14} {mode:9} {m.get('phase', 'not looked at yet')}")
    if line := keeper_boot.said(read(os.path.join(data, "run", "boot.json"))):
        print(line)
    try:
        with open(os.path.join(data, "run", "incidents.jsonl")) as f:
            lines = [x for x in f.read().splitlines() if '"by": "keeper"' in x][-TAIL:]
    except OSError:
        lines = []
    print("\n".join(lines) if lines else "nothing was found that needed a repair")
    return 0


def pause(data: str, args: list) -> int:
    got = re.fullmatch(r"(\d{1,4})([mh])", args[0]) if args else None
    why = " ".join(" ".join(args[1:]).split())[:200]
    length = int(got.group(1)) * (60 if got.group(2) == "m" else 3600) if got else 0
    if not 0 < length <= PAUSE_MAX_S or not why:
        print('usage: keeper.sh pause 30m|2h "why" (at most 24h)', file=sys.stderr)
        return 2
    until = time.time() + length
    write(os.path.join(data, "run", "keeper.pause"), {"until": until, "why": why})
    print(f"keeper: no repairs until {_when(until)}")
    return 0


def resume(data: str) -> int:
    path = os.path.join(data, "run", "keeper.pause")
    if os.path.exists(path):
        os.unlink(path)
    print("keeper: repairs go on")
    return 0


def main(args: list) -> int:
    signal.alarm(RUN_S)
    data = data_dir()
    if not args:
        return one_run(data)
    if args == ["report"]:
        return report(data)
    if args == ["check"]:
        return check(data)
    if args == ["resume"]:
        return resume(data)
    if args[0] == "pause":
        return pause(data, args[1:])
    print('usage: keeper.sh [report | check | pause 2h "why" | resume]', file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
