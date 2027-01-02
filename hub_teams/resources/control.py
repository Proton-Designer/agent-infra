"""RM-7: the manager's Pause, and the switches that fall back to practice after an update. Local files only, so both work with
the hub down and survive a restart of the machine.

    python -m hub_teams.resources.control status | pause | resume | on KIND | off KIND | join KIND | leave KIND

PAUSE (`pause.json` in the supervisor's folder) stops every action of the manager; the watching goes on. Every action asks
`paused` right before it acts, not only when its pass starts. No file: not paused. A file that cannot be read or understood:
PAUSED. The button on the console is the same switch: the supervisor writes the order into the file (`apply_order`).
AYMAN'S PAUSE (the button, or the command in a terminal that is no agent's) is lifted by Ayman only, the same two ways: an
agent may always pause and may lift a pause an agent made, never his, and nothing an agent does outdates his button. Not a
security line, a rule that holds against a mistake.

SWITCHES (`switches.json`): an action is real only while BOTH Agent Hub leads have switched its kind on for the code that is
running. "Its code" is a fingerprint of the files in FILES below; any change to one of them is another fingerprint, and the
kind is in practice again until both have switched it on anew. Who switched it on, when and at which fingerprint is kept
(`switches.jsonl` keeps the history). A switches file that cannot be read: nothing is on. The installed clean job's own
settings can still hold a kind back (`installed_holds`): then it is not said to be on, and `switch` says how to lift that.
TEAMS: a kind that touches a team's members (`refresh`) acts only for a team whose own lead has joined it (`join`, kept in the
same file). That yes is about the team and outlives an update; the two leads' yes is about the code and does not."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAUSE, SWITCHES, HISTORY = "pause.json", "switches.json", "switches.jsonl"
ROOT = Path(__file__).resolve().parents[2]  # the checkout whose code is running
_ALL = ("hub_teams/resources/control.py", "scripts/resources_clean.py", "scripts/disk_sweep.py")
# kind of action -> the files it acts by (code and rules). A new kind of action is added here with its files
FILES = {
    "trim": _ALL,
    "folders": (*_ALL, "foundry/ship/worktrees.py"),
    "caches": (*_ALL, "foundry/ship/worktrees.py"),
    # what decides. The restart itself is the supervisor's queue, which a lead's own `member_restart` has used for longer
    "refresh": (
        "hub_teams/resources/control.py",
        "hub_teams/resources/refresh.py",
        "hub_teams/resources/renew.py",
    ),
}
BY_TEAM = ("refresh",)  # kinds that act for a team only when its own lead joined
TEAMS = "teams"  # the key beside the kinds in switches.json
# the installed clean job; $RESOURCES_CLEAN_PLIST names another (tests)
PLIST = "Library/LaunchAgents/com.agent-infra.resources-clean.plist"
APPROVERS = (
    "lead,agent-hub-2-lead-1"  # the two Agent Hub leads; $RESOURCES_SWITCH_APPROVERS says otherwise
)
RESUME_ORDER_S = 600  # onto a file that cannot be read, only a resume this recent counts


def approvers() -> tuple[str, ...]:
    said = os.environ.get("RESOURCES_SWITCH_APPROVERS", "").strip() or APPROVERS
    return tuple(x.strip() for x in said.split(",") if x.strip())


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _at(iso: Any) -> float:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@contextlib.contextmanager
def _locked(folder: Path, name: str) -> Iterator[None]:
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"{name}.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _write(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_suffix(f".{os.getpid()}")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------- pause
def agent() -> str:
    """Who of the agents is asking; "" in a terminal that is no agent's (Ayman's own)."""
    return os.environ.get("AGENT_TEAM_AGENT") or (
        "an agent session" if os.environ.get("CLAUDECODE") else ""
    )


def pause_state(folder: Path) -> dict[str, Any]:
    """{"paused", "at", "by", "owner", "owner_at"}: what the file says now. `at` is when it was last changed, None when never or
    not known; `owner`: the pause in force is Ayman's; `owner_at`: when he last paused or resumed."""
    try:
        d = json.loads((folder / PAUSE).read_text())
        if isinstance(d, dict) and isinstance(d.get("paused"), bool):
            return {"paused": d["paused"], "at": str(d.get("at") or "") or None, "by": str(d.get("by") or "")[:70],
                    "owner": d["paused"] and d.get("owner") is not False, "owner_at": str(d.get("owner_at") or "") or None}  # fmt: skip
    except FileNotFoundError:
        return {"paused": False, "at": None, "by": "", "owner": False, "owner_at": None}
    except (OSError, ValueError):
        pass
    # it may have been his
    return {
        "paused": True,
        "at": None,
        "by": "an unreadable pause file",
        "owner": True,
        "owner_at": None,
    }


def paused(folder: Path) -> bool:
    return bool(pause_state(folder)["paused"])


def set_pause(
    folder: Path, on: bool, by: str, at: float | None = None, by_agent: bool = False
) -> bool:
    """Pause or resume. False, and nothing written: an agent asked to lift Ayman's pause."""
    with _locked(folder, PAUSE):
        have = pause_state(folder)
        if by_agent:
            if not on and have["owner"]:
                return False
            if on == have["paused"]:
                return True  # nothing to change: his pause stays his, and no later time outdates his button
        stamp = _iso(time.time() if at is None else at)
        doc = {"paused": on, "at": stamp, "by": by[:70], "owner": not by_agent,
               "owner_at": have["owner_at"] if by_agent else stamp}  # fmt: skip
        _write(folder / PAUSE, doc)
    return True


def apply_order(folder: Path, order: Any, now: float) -> bool:
    """The console's order (Ayman's) into the file. A pause: when newer than his own last word, whatever an agent did since.
    A resume: when newer than what the file holds. An unreadable file takes a resume only while the order is fresh: an old one
    must not wake the manager."""
    if not isinstance(order, dict) or not isinstance(order.get("paused"), bool):
        return False
    at = _at(order.get("at"))
    have = pause_state(folder)
    if not at or at <= _at(have["owner_at"]) or (not order["paused"] and at <= _at(have["at"])):
        return False
    unreadable = have["paused"] and have["at"] is None
    if unreadable and not order["paused"] and now - at > RESUME_ORDER_S:
        return False
    set_pause(folder, order["paused"], str(order.get("by") or "the console"), at)
    return True


# ---------------------------------------------------------------------------------------------- switches
def fingerprint(kind: str, root: Path = ROOT) -> str:
    """ "" when a file of the kind cannot be read: that never counts as switched on."""
    h = hashlib.sha256()
    try:
        for name in FILES[kind]:
            data = (root / name).read_bytes()
            h.update(f"{name}\0{len(data)}\0".encode() + data)
    except (OSError, KeyError):
        return ""
    return h.hexdigest()[:16]


def _switches(folder: Path) -> dict[str, Any]:
    try:
        d = json.loads((folder / SWITCHES).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def switched_on(folder: Path, kind: str, root: Path = ROOT) -> bool:
    record = _switches(folder).get(kind)
    now = fingerprint(kind, root)
    if not now or not isinstance(record, dict) or record.get("fingerprint") != now:
        return False
    by = record.get("by")
    need = approvers()
    return bool(need) and isinstance(by, dict) and all(who in by for who in need)


def joined(folder: Path, kind: str) -> dict[str, str]:
    """team -> the lead who joined it to this kind."""
    teams = _switches(folder).get(TEAMS)
    got = teams.get(kind) if isinstance(teams, dict) else None
    return {str(t): str(by) for t, by in got.items()} if isinstance(got, dict) else {}


def on_for(folder: Path, kind: str, team: str, lead: str, root: Path = ROOT) -> bool:
    """On for the members of this team: both Agent Hub leads for the running code, and the team's lead of today."""
    return switched_on(folder, kind, root) and joined(folder, kind).get(team) == lead


def join(
    folder: Path, kind: str, team: str, lead: str, who: str, on: bool, root: Path = ROOT
) -> tuple[bool, str]:
    """A team's lead lets this kind touch the team's members, or ends that. An Agent Hub lead may end it too."""
    if kind not in BY_TEAM:
        return False, f"no kind a team joins; one of: {', '.join(BY_TEAM)}"
    if not team or (who != lead and (on or who not in approvers())):
        return False, "only the team's own lead joins it"
    with _locked(folder, SWITCHES):
        all_ = _switches(folder)
        teams = all_.get(TEAMS)
        teams = dict(teams) if isinstance(teams, dict) else {}
        mine = teams.get(kind)
        mine = dict(mine) if isinstance(mine, dict) else {}
        mine.pop(team, None)
        if on:
            mine[team] = who
        _write(folder / SWITCHES, {**all_, TEAMS: {**teams, kind: mine}})
        _history(folder, f"{'join' if on else 'leave'} {team}", kind, who, fingerprint(kind, root))
    if not on:
        return True, f"{kind}: {team} has left, its members are not touched"
    now = "it acts" if switched_on(folder, kind, root) else "still in practice: the two Agent Hub leads have not switched it on for this code"  # fmt: skip
    return True, f"{kind}: {team} has joined; {now}"


def _history(folder: Path, what: str, kind: str, who: str, mark: str) -> None:
    with (folder / HISTORY).open("a") as f:
        f.write(json.dumps({"at": _iso(time.time()), "what": what, "kind": kind, "by": who, "fingerprint": mark}) + "\n")  # fmt: skip


def installed_holds() -> dict[str, str]:
    """Per kind, what the installed clean job's environment holds it at ("off", "practice"); a kind it leaves alone is not
    named. No installed job, or one that cannot be read: nothing is held by it."""
    path = Path(os.environ.get("RESOURCES_CLEAN_PLIST") or Path.home() / PLIST)
    try:
        env = dict(plistlib.loads(path.read_bytes())["EnvironmentVariables"])
    except Exception:  # noqa: BLE001  missing, cut short or not a plist
        return {}
    said = {k: str(env.get(f"RESOURCES_CLEAN_{k.upper()}", "")).strip().lower() for k in FILES}
    return {k: v for k, v in said.items() if v not in ("", "on")}


def switch(folder: Path, kind: str, who: str, on: bool, root: Path = ROOT) -> tuple[bool, str]:
    """One lead's switch. (done, what to say)."""
    if kind not in FILES:
        return False, f"no such kind of action; one of: {', '.join(FILES)}"
    if who not in approvers():
        return False, f"only {' and '.join(approvers())} switch an action"
    mark = fingerprint(kind, root)
    if on and not mark:
        return False, f"the files of {kind} cannot be read: nothing changed"
    with _locked(folder, SWITCHES):
        all_ = _switches(folder)
        record = all_.get(kind)
        if not isinstance(record, dict):
            record = {}
        if not on:
            all_.pop(kind, None)
        else:
            by = record.get("by") if record.get("fingerprint") == mark else None
            by = dict(by) if isinstance(by, dict) else {}
            by.setdefault(who, _iso(time.time()))
            all_[kind] = {"fingerprint": mark, "by": by, "root": str(root)}
        _write(folder / SWITCHES, all_)
        _history(folder, "on" if on else "off", kind, who, mark)
    if not on:
        return True, f"{kind}: off, in practice"
    if switched_on(folder, kind, root):
        if held := installed_holds().get(kind):
            return True, (
                f"{kind}: switched on for fingerprint {mark}, but the installed clean job holds it ({held}): it does not act "
                "until integrations/launchd/install-resources.sh --load is run from the deployed checkout"
            )
        teams = f" It acts for: {', '.join(sorted(joined(folder, kind))) or 'no team yet (a lead joins its own)'}." if kind in BY_TEAM else ""  # fmt: skip
        return True, f"{kind}: ON for fingerprint {mark}.{teams} Tell Ayman."
    waiting = [x for x in approvers() if x not in _switches(folder)[kind]["by"]]
    return (
        True,
        f"{kind}: noted for fingerprint {mark}; still in practice until {' and '.join(waiting)} switches it on too",
    )


def switches(folder: Path, root: Path = ROOT) -> dict[str, dict[str, Any]]:
    """Per kind: is it on for the running code (and not held by the installed job), and what is on record."""
    all_, holds = _switches(folder), installed_holds()
    return {
        kind: {
            "on": switched_on(folder, kind, root) and kind not in holds,
            "held": holds.get(kind, ""),
            "fingerprint": fingerprint(kind, root),
            "record": all_.get(kind),
            **({"teams": joined(folder, kind)} if kind in BY_TEAM else {}),
        }
        for kind in FILES
    }


def main(argv: list[str]) -> int:
    from hub_teams import registry  # here: the module itself needs nothing of the supervisor

    folder = registry.state_dir()
    who = os.environ.get("AGENT_TEAM_AGENT") or "local command"
    match argv:
        case ["status"]:
            print(json.dumps({"pause": pause_state(folder), "switches": switches(folder), "code": str(ROOT)}, indent=1))  # fmt: skip
            return 0
        case ["pause" | "resume" as word]:
            if not set_pause(folder, word == "pause", agent() or who, by_agent=bool(agent())):
                have = pause_state(folder)
                print(f"not resumed: Ayman paused it ({have['by']}, {have['at'] or 'time not known'}). Only Ayman resumes: on the console, or in a terminal of their own.")  # fmt: skip
                return 2
            print("paused: no action runs, the watching goes on" if word == "pause" else "resumed")
            return 0
        case ["on" | "off" as word, kind]:
            done, said = switch(folder, kind, who, word == "on")
            print(said)
            return 0 if done else 2
        case ["join" | "leave" as word, kind, *team] if len(team) < 2:
            reg = registry.Registry(folder)
            leads = {t: got[0].lead.agent_id for t in reg.slugs() if (got := reg.load(t))}
            mine = team[0] if team else next((t for t, lead in leads.items() if lead == who), "")
            done, said = join(folder, kind, mine, leads.get(mine, ""), who, word == "join")
            print(said)
            return 0 if done else 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
