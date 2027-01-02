"""THE KEEPER: what launchd cannot see. launchd starts again what EXITS; a service that is frozen, or that was switched off and
forgotten, stays so until somebody looks. One run a minute, at most one step in it, then it ends.

`decide` is the whole judgement and touches nothing: table, memory of the last runs, what the services answered and what is going
on -> the new memory and at most one step. All limits are in it:
- root first: a service whose need does not answer is left alone;
- one repair at a time on the whole Mini: TERM, then KILL if the same process is still there;
- 2 repairs an hour and 4 a day for one service and one kind of fault (loading: 3 an hour), and 2 that did not hold are enough: then it gives up, says so
  once, and tries again quietly every 6 hours. 30 healthy minutes = the repair held;
- nothing during a deploy, a pause, the first 10 minutes after a boot, or right after the keeper itself did not run (sleep): each of
  these starts the counting again;
- a loop that ended and that two restarts did not bring back (a bridge with a bad sign-in) is told, then left: the service works;
- on an overloaded Mini slow is not silent, for at most 15 minutes;
- PRACTICE for every service that HUB_KEEPER_ON does not name: one line "would ..." per fault, nothing else.

Standard library only, and no syntax newer than Python 3.9."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any

HOUR = 3600
DAY = 24 * HOUR
BOOT_GRACE_S = 600
GAP_S = 180  # no run for this long: the Mac slept, or the keeper was off
SLOW_S = 900
LOAD_PER_CORE = 3.0
UNLOADED_LOOKS = 2
HELD_S = 1800
RESTARTS = (2, 4)  # an hour, a day
LOADS = (3, 4)
NOT_HELD = {"term": 2, "load": 3}  # so many that did not help: give up
AGAIN_S = 6 * HOUR
BORN, BORN_S = (
    5,
    1800,
)  # so many new processes nobody asked for within half an hour: it does not stay up


@dataclass(frozen=True)
class Answer:
    """What one look at a service found."""

    ok: bool = False
    fault: str = "silent"  # or "loop": it answers, and says that one of its loops has ended
    loaded: bool | None = True  # None = launchctl could not say
    installed: bool = True  # its plist is there
    pid: int = 0  # of the job's top process
    what: str = ""  # for the list of incidents, when "it has not answered" is not the words
    late: tuple = ()  # the parts it calls late that a restart would cure, ended loops too
    tell: str = ""  # something else is in its way: no restart, and this is what to say


@dataclass(frozen=True)
class World:
    now: float
    boot_age: float = DAY
    load: float = 0.0  # per core
    danger: bool = False  # the resource manager's highest level
    deploying: bool = False
    paused: bool = False
    off: frozenset = frozenset()  # services that somebody switched off on purpose
    on: frozenset = frozenset()  # services that may really be repaired
    mending: bool = False  # the .venv gets its try in this run (ops/venv_repair.py)


@dataclass(frozen=True)
class Step:
    service: str
    do: str  # term | kill | load
    pid: int = 0


@dataclass
class Decision:
    state: dict
    step: Step | None = None
    notes: list = field(
        default_factory=list
    )  # for the list of incidents: {service, what, did, held}
    say: list = field(default_factory=list)  # (service, sentence for Ayman)


def fresh() -> dict:
    return {
        "phase": "ok",  # ok | would | repairing | watching | given_up | off
        "bad": 0,
        "unloaded": 0,
        "since": 0.0,  # when this phase, or the last step in it, began
        "step": "",
        "fault": "",  # what the last repair was for: silent | loop | unloaded
        "dead": False,  # the last look got no answer: whoever needs it is not judged meanwhile
        "part": "",  # the late part the looks are counting: five looks must name the same one
        "blocked": False,  # something else is in its way, and that has been said
        "pid": 0,
        "down": 0.0,  # the first look that went wrong
        "slow": 0.0,
        "restarts": [],  # for silence
        "loops": [],  # restarts for an ended loop: they must not use up what a frozen service may need an hour later
        "loads": [],
        "seen": 0,  # the process of the last look
        "born": [],  # when a new one was seen that the keeper had not asked for (`counted` services)
        "flapping": False,  # said that it does not stay up; so until no new one for BORN_S
        "not_held": 0,
        "told": False,
    }


def _memory(got: Any, now: float) -> dict:
    """What was kept of one service; anything that does not fit is forgotten, also times from a clock that was set back."""
    new = fresh()
    if not isinstance(got, dict):
        return new
    for key, value in new.items():
        kept = got.get(key, value)
        if isinstance(value, bool):
            new[key] = kept is True
        elif isinstance(value, list):
            if isinstance(kept, list):
                new[key] = [t for t in kept if _number(t) and 0 <= now - t < DAY]
        elif isinstance(value, str):
            new[key] = kept if isinstance(kept, str) else value
        elif _number(kept) and kept >= 0:
            new[key] = min(kept, now) if isinstance(value, float) else int(kept)
    if new["phase"] not in ("ok", "would", "repairing", "watching", "given_up", "off"):
        return fresh()
    return new


def _number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < 1e12


def quiet_because(world: World, last: Any) -> str:
    """Why nothing is judged in this run; "" = it is."""
    if world.mending:
        return "the Python folder is being mended"
    if world.deploying:
        return "a deploy is at work"
    if world.paused:
        return "paused"
    if world.boot_age < BOOT_GRACE_S:
        return "the Mini has just started"
    if not _number(last) or not 0 <= world.now - last < GAP_S:
        return "the keeper itself did not run for a while"
    return ""


def decide(table: tuple, state: Any, answers: dict, world: World) -> Decision:
    before = state if isinstance(state, dict) else {}
    kept = before.get("services")
    kept = copy.deepcopy(kept) if isinstance(kept, dict) else {}
    mem = {s.name: _memory(kept.get(s.name), world.now) for s in table}
    quiet = quiet_because(world, before.get("at"))
    out = Decision({"at": world.now, "quiet": quiet, "services": mem})
    if quiet:
        for m in mem.values():
            _count_again(m)
            m["seen"] = 0  # whoever starts it now (a deploy, the Mac) is not it failing to stay up
        return out
    for s in table:
        a = answers.get(s.name)
        if a is not None and a.loaded is not None:
            _look(s, mem, a, world, out)
    for s in table:  # a repair under way is finished before anything else is touched
        if mem[s.name]["phase"] == "repairing":
            a = answers.get(s.name)
            if a is not None and a.loaded is not None:
                _go_on(s, mem[s.name], a, world, out)
            return out
    for s in table:
        a = answers.get(s.name)
        if a is not None and a.loaded is not None and _due(s, mem[s.name], a):
            _begin(s, mem[s.name], a, world, out)
            if out.step:
                break
    return out


def _count_again(m: dict) -> None:
    m.update(bad=0, unloaded=0, slow=0.0)
    if m["phase"] == "repairing":
        m["phase"] = "given_up" if m["told"] else "ok"


def _well(m: dict) -> bool:
    return m["phase"] != "off" and not m["dead"]


def _look(s, mem: dict, a: Answer, world: World, out: Decision) -> None:
    """Count what this look found. Never a step."""
    m = mem[s.name]
    if s.name in world.off:
        m.update(fresh(), phase="off", restarts=m["restarts"], loops=m["loops"], loads=m["loads"])
        return
    if m["phase"] == "off":
        m["phase"] = "ok"
    m["dead"] = not a.loaded or (not a.ok and a.fault != "loop")
    if not a.loaded:
        m.update(bad=0, slow=0.0)
        m["unloaded"] += 1
        m["down"] = m["down"] or world.now
        if m["phase"] == "repairing" and m["step"] != "load":
            m["phase"] = "given_up" if m["told"] else "ok"
        return
    m["unloaded"] = 0
    if a.pid and a.pid != m["seen"]:  # a new process: its silence counts from its own start
        needs_well = all(
            _well(mem[n]) for n in s.needs if n in mem
        )  # else it may well end for that
        if s.counted and m["seen"] and m["phase"] != "repairing" and needs_well:
            m["born"].append(world.now)
        m.update(bad=0, seen=a.pid)
    tell = a.tell
    m["born"] = [t for t in m["born"] if world.now - t < BORN_S]
    # once said it stays said while it still starts anew: else one that dies every few minutes is said again and again
    m["flapping"] = bool(m["born"]) and (m["flapping"] or len(m["born"]) >= BORN)
    if not tell and not m["told"] and m["flapping"]:
        # a new process looks well every time, so no silence would ever be counted
        tell = f"{s.called} keeps restarting: {len(m['born'])} new starts in 30 minutes that nobody asked for. One more restart would not help, so I leave it."
    if tell:  # neither well nor to be repaired: said once, and nothing counts meanwhile
        _count_again(m)
        if not all(_well(mem[n]) for n in s.needs if n in mem):
            return  # what it needs is the fault: that one is named, not this one
        if not m["blocked"]:
            m["blocked"] = True
            on = s.name in world.on
            out.notes.append(_note(s, tell, "said so" if on else "would say so", None))
            if on:
                out.say.append((s.name, tell))
        return
    m["blocked"] = False
    if a.late and m["part"] not in a.late:  # other parts than last time: the count starts again
        m.update(bad=0, part=a.late[0])
    if a.ok:
        _healthy(s, m, world, out)
        return
    m["down"] = m["down"] or world.now
    if not all(_well(mem[n]) for n in s.needs if n in mem):
        _count_again(m)  # its time only counts from when its needs are well
        return
    if (a.fault == "silent" or a.what) and (world.danger or world.load > LOAD_PER_CORE):
        m["slow"] = m["slow"] or world.now
        if world.now - m["slow"] < SLOW_S:
            return
    else:
        m["slow"] = 0.0
    m["bad"] += 1
    if m["phase"] == "watching" and _due(s, m, a):
        m["not_held"] += 1
        m["phase"] = "given_up" if m["told"] else "ok"
        out.notes.append(_note(s, "it broke again soon after a repair", "", False))


def _healthy(s, m: dict, world: World, out: Decision) -> None:
    m.update(bad=0, slow=0.0, down=0.0, part="")
    if m["phase"] in ("repairing", "given_up"):
        did = m["step"] if m["phase"] == "repairing" else ""
        m.update(phase="watching", since=world.now)
        out.notes.append(_note(s, "it answers again", did, None))
    elif m["phase"] == "watching" and world.now - m["since"] >= HELD_S:
        m.update(phase="ok", not_held=0, told=False)
        out.notes.append(_note(s, "healthy for 30 minutes", "", True))
    elif m["phase"] == "would":
        m["phase"] = "ok"


def _due(s, m: dict, a: Answer) -> bool:
    if not a.loaded:
        return s.loads and a.installed and m["unloaded"] >= UNLOADED_LOOKS
    return not a.ok and m["bad"] >= (s.loop_after if a.fault == "loop" else s.silent_after)


def _go_on(s, m: dict, a: Answer, world: World, out: Decision) -> None:
    """The step is done and the service is not well yet: wait, KILL, or call it a repair that did not help."""
    waited = world.now - m["since"]
    if s.name not in world.on:  # switched back to practice in the middle
        _count_again(m)
        return
    if m["step"] == "term" and a.pid and a.pid == m["pid"]:  # TERM did nothing (yet)
        if waited >= s.kill_after:
            m.update(step="kill", since=world.now)
            out.step = Step(s.name, "kill", a.pid)
            out.notes.append(_note(s, "it did not stop when asked", "kill", None))
        return
    if waited < s.start:
        return
    m["not_held"] += 1
    m["phase"] = "given_up" if m["told"] else "ok"
    out.notes.append(_note(s, "the repair did not help", m["step"], False))


def _begin(s, m: dict, a: Answer, world: World, out: Decision) -> None:
    do = "term" if a.loaded else "load"
    if not a.loaded:
        why = "it is installed, but not loaded, and nobody noted why"
    elif a.fault == "loop":
        why = a.what or "one of its background loops has ended"
    else:
        why = a.what or f"it has not answered for {m['bad']} looks"
    if s.name not in world.on:
        if m["phase"] != "would":
            m.update(phase="would", since=world.now)
            out.notes.append(
                _note(s, why, "would " + ("load it" if do == "load" else "restart it"), None)
            )
        return
    fault = a.fault if a.loaded else "unloaded"
    if fault != m["fault"]:  # another fault than the one that was given up
        m.update(
            fault=fault,
            not_held=0,
            told=m["told"] and m["fault"] != "loop",
            phase="ok" if m["phase"] == "given_up" else m["phase"],
        )
    tried = m[{"unloaded": "loads", "loop": "loops"}.get(fault, "restarts")]
    if m["phase"] == "given_up":
        if fault == "loop" or world.now - max([m["since"], *tried]) < AGAIN_S:
            return
    else:
        an_hour, a_day = LOADS if do == "load" else RESTARTS
        last_hour = sum(world.now - t < HOUR for t in tried)
        if m["not_held"] >= NOT_HELD[do] or last_hour >= an_hour or len(tried) >= a_day:
            m.update(phase="given_up", since=world.now)
            out.notes.append(_note(s, why, "gave up", False))
            if not m["told"]:
                m["told"] = True
                out.say.append((s.name, _sentence(s, m)))
            return
    tried.append(world.now)
    m.update(phase="repairing", step=do, since=world.now, pid=a.pid)
    out.step = Step(s.name, do, a.pid)
    out.notes.append(_note(s, why, do, None))


def _note(s, what: str, did: str, held: bool | None) -> dict:
    return {"service": s.name, "what": what, "did": did, "held": held}


def _sentence(s, m: dict) -> str:
    since = time.strftime("%H:%M", time.localtime(m["down"] or m["since"]))
    if m["fault"] == "loop":
        return (
            f"{s.called} works, but one of its background tasks has stopped since {since}, and "
            "restarting it did not help. I leave it running."
        )
    fault = (
        "is switched off and does not start"
        if m["fault"] == "unloaded"
        else "does not answer, and restarting it did not help"
    )
    return f"{s.called} {fault}. Since {since}. I try again every 6 hours."
