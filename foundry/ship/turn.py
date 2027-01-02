"""The turn to ship: one agent at a time moves a repository's main, the rest stand in line. Kept in files beside agent-job's own
state on this machine; no service and no loop.

    python foundry/ship/turn.py show
    python foundry/ship/turn.py hold --card ID --sha SHA --why TEXT [--minutes N]    keep main still before shipping (again: renew)
    python foundry/ship/turn.py give                                                 give up the hold, or the place in line
    python foundry/ship/turn.py wait                                                 ends when it is your turn (run it in the background)
    python foundry/ship/turn.py hold ... --take-over "why"                           take it from a hold or the line

`ship` takes and gives the turn by itself. A ship's turn lives as long as its process: it holds a lock that the OS frees when the
process dies. A hold and a place in line end with the session that made them; a hold also runs out (60 minutes at most, renewable).
A free turn is kept 15 minutes for the first in line, who is told once through the hub. Nothing can be stuck for good: take over
a hold or a place in line, with a reason, which is written to turn.log. A ship whose process is alive is never taken over (two
ships would merge and deploy into one main at once): it ends with its process, which the runner stops after 5400 s. A ship from
before this file knows nothing of the turn and goes ahead."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

if __name__ == "__main__":  # run by hand: the repository is not on the import path yet
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hub_teams import (
    jobs,
)  # its state folder, its locks and its ways to tell whether a process is still there

HOLD_S = 3600  # the longest a hold lasts without being renewed
KEPT_S = 900  # how long a free turn waits for the first in line
SESSION_PID = "AGENT_TURN_SESSION_PID"  # tests: stands in for the caller's session process
clock = time.time


class Busy(Exception):
    pass


def _key(repo: str) -> str:
    done = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    where = os.path.realpath(done.stdout.strip() if done.returncode == 0 else repo)
    return hashlib.sha256(where.encode()).hexdigest()[:12]


def _alive_lock(token: str) -> Path:
    return jobs.state_dir() / f"turn-{token}.lock"


def who_am_i() -> str:
    return os.environ.get("AGENT_TEAM_AGENT") or os.environ.get("USER") or "?"


def _session() -> list[float] | None:
    """(pid, start time) of the Claude Code process this runs under: a hold or a place in line ends with it. None when there is
    none to be found, and then only time ends them."""
    pid = int(os.environ.get(SESSION_PID) or 0)
    if not pid:
        at = os.getppid()
        for _ in range(12):
            if at <= 1:
                return None
            done = subprocess.run(
                ["ps", "-o", "ppid=,comm=", "-p", str(at)], capture_output=True, text=True, check=False
            )  # fmt: skip
            parent, _, command = done.stdout.strip().partition(" ")
            if Path(command.strip()).name == "claude":
                pid = at
                break
            if not parent.isdigit():
                return None
            at = int(parent)
    info = jobs.proc_info(pid) if pid else None
    return [pid, info[0]] if info else None


def _gone(session: list[float] | None) -> bool:
    if not session:
        return False
    pid = int(session[0])
    if not jobs._alive(pid):
        return True
    info = jobs.proc_info(pid)
    return info is not None and abs(info[0] - session[1]) > 2  # the number went to another process


def _note(repo: str, what: str, **more: Any) -> None:
    with contextlib.suppress(OSError), (jobs.state_dir() / "turn.log").open("a") as f:
        f.write(json.dumps({"at": int(clock()), "repo": _key(repo), "what": what, **more}) + "\n")


def _settle(repo: str, state: dict[str, Any], record: bool) -> None:
    """Take away what no longer counts."""
    now, holder = clock(), state["holder"]
    if holder:
        why = ""
        if holder["kind"] == "ship":
            why = "" if jobs._locked(_alive_lock(holder["token"])) else "the ship's process is gone"
        elif now >= holder["until"]:
            why = "the hold ran out"
        elif _gone(holder.get("session")):
            why = "the holder's session is gone"
        if why:
            state["holder"] = None
            if record:
                _alive_lock(holder["token"]).unlink(missing_ok=True)
                _note(repo, f"freed: {why}", who=holder["who"], card=holder["card"])
    line = [w for w in state["line"] if not _gone(w.get("session"))]
    while line and not state["holder"]:
        since = line[0].setdefault("free_since", now)
        if now - since < KEPT_S:
            break
        passed = line.pop(0)
        if record:
            _note(repo, "left the line: did not come when it was free", who=passed["who"])
    state["line"] = line


def _read(path: Path) -> dict[str, Any]:
    got = jobs._read(path)
    holder, line = got.get("holder"), got.get("line")
    return {
        "holder": holder if isinstance(holder, dict) else None,
        "line": line if isinstance(line, list) else [],
    }


@contextlib.contextmanager
def _state(repo: str) -> Iterator[dict[str, Any]]:
    """Read, settle and write back under one lock, so two callers never both get the turn."""
    path = jobs.state_dir() / f"turn-{_key(repo)}.json"
    fd = os.open(path.with_suffix(".guard"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        state = _read(path)
        _settle(repo, state, record=True)
        yield state
        tmp = path.with_suffix(f".{os.getpid()}")
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
    finally:
        os.close(fd)


def peek(repo: str) -> dict[str, Any]:
    """What it looks like now, changing nothing (for a dry run)."""
    state = _read(jobs.state_dir() / f"turn-{_key(repo)}.json")
    _settle(repo, state, record=False)
    return state


def _ago(since: float) -> str:
    return f"{max(0, int(clock() - since)) // 60} min"


def describe(state: dict[str, Any], who: str = "") -> str:
    holder, line = state["holder"], state["line"]
    out = "the turn to ship is free"
    if holder:
        what = "shipping" if holder["kind"] == "ship" else f"holding ({holder['why']})"
        out = f"{holder['who']} is {what}: card {holder['card']}, {holder['sha'][:12]}, for {_ago(holder['since'])}"
        if holder["kind"] == "hold":
            out += f", runs out in {max(0, int(holder['until'] - clock())) // 60} min"
    if line:
        out += "; in line: " + ", ".join(
            f"{i}. {w['who']}{' (small)' if w.get('small') else ''}{' (you)' if w['who'] == who else ''}"
            for i, w in enumerate(line, 1)
        )
    return out


def _send(to: str, text: str) -> None:
    from hubkit import Hub

    Hub().send(to, text)


def tell_first(repo: str, caller: str, send: Callable[[str, str], None] | None = None) -> None:
    """The turn is free and somebody waits: tell the first in line, once. A message that did not go is tried again next time."""
    with _state(repo) as state:
        line = state["line"]
        if state["holder"] or not line or line[0].get("told") or line[0]["who"] == caller:
            return
        first = line[0]
        first["told"] = True
    try:
        (send or _send)(
            first["who"],
            f"The turn to ship is free and kept for you for {KEPT_S // 60} minutes (card {first['card']}). Run your ship again.",
        )
    except Exception:  # noqa: BLE001  telling is a courtesy: it must never fail a ship
        with _state(repo) as state:
            for w in state["line"]:
                if w["who"] == first["who"]:
                    w.pop("told", None)


def take(
    repo: str,
    who: str,
    card: str,
    sha: str,
    kind: str,
    why: str = "",
    take_over: str = "",
    minutes: int = 60,
    small: bool = False,
) -> dict[str, Any]:
    """The turn, as a "ship" or a "hold"; Busy (with the place in line) when it is another's. The returned dict is what `done`
    takes: its "lock" is the open lock of a ship's turn. `small` (between.py): it goes before the big ones in line, which wait a
    few minutes for it, but never before one that was told that the turn is kept for it."""
    session = _session()
    fd, before = None, None
    with _state(repo) as state:
        holder, line = state["holder"], state["line"]
        mine = (
            bool(holder) and holder["who"] == who and holder["kind"] == "hold"
        )  # a hold turns into its own ship, or renews
        refused = ""
        if small and not take_over:
            line = [w for w in line if w["who"] != who or w.get("told")]
            if all(w["who"] != who for w in line):
                at = 0
                while at < len(line) and (line[at].get("small") or line[at].get("told")):
                    at += 1
                line.insert(at, {"who": who, "small": True})
            state["line"] = line
        if (
            take_over and holder and holder["kind"] == "ship"
        ):  # settled above, so its process is alive
            raise Busy(
                f"not taken over: {holder['who']}'s ship is running (pid {holder['pid']}, for {_ago(holder['since'])})."
                " It ends with its process; the runner stops it after 5400 s"
            )
        if take_over:
            _note(
                repo,
                "taken over",
                who=who,
                card=card,
                why=take_over[:300],
                was=holder and holder["who"],
            )
        elif (holder and not mine) or (not holder and line and line[0]["who"] != who):
            entry = next((w for w in line if w["who"] == who), None)
            if entry is None:
                entry = dict[str, Any](who=who)
                line.append(entry)
            entry.update(card=card, sha=sha, session=session)
            refused = (
                f"in line, place {line.index(entry) + 1}: {describe(state, who)}."
                " Nothing was changed; you are told when it is free"
            )
        if not refused:
            before = holder if mine else None
            state["line"] = [w for w in line if w["who"] != who]
            token = uuid.uuid4().hex
            new = {
                "who": who,
                "card": card,
                "sha": sha,
                "since": clock(),
                "token": token,
                "kind": kind,
            }
            if kind == "ship":
                new["pid"] = os.getpid()
                fd = jobs._try_lock(f"turn-{token}")
            else:
                new.update(
                    why=why,
                    until=clock() + 60 * max(1, min(minutes, HOLD_S // 60)),
                    session=session,
                )
            state["holder"] = new
    if refused:
        raise Busy(refused)
    _note(repo, f"taken ({kind})", who=who, card=card, sha=sha[:12])
    return {**new, "lock": fd, "before": before}


def done(repo: str, got: dict[str, Any], restore: bool = False) -> None:
    """A ship is over. `restore`: nothing was merged, so the hold it started from comes back. A turn taken over meanwhile is left
    to its new holder. The lock is let go also when the state cannot be written: the next caller then sees the ship is gone."""
    try:
        with _state(repo) as state:
            holder = state["holder"]
            if holder and holder["token"] == got["token"]:
                state["holder"] = got["before"] if restore else None
    finally:
        if got["lock"] is not None:
            os.close(got["lock"])
    _alive_lock(got["token"]).unlink(missing_ok=True)
    _note(repo, "given back", who=got["who"], card=got["card"])
    tell_first(repo, got["who"])


def give(repo: str, who: str) -> str:
    with _state(repo) as state:
        holder = state["holder"]
        state["line"] = [w for w in state["line"] if w["who"] != who]
        if holder and holder["who"] == who and holder["kind"] == "ship":
            return "your ship is running: its turn ends with it"
        if holder and holder["who"] == who:
            state["holder"] = None
            _note(repo, "given back", who=who, card=holder["card"])
    tell_first(repo, who)
    return describe(peek(repo), who)


def wait(repo: str, who: str, every: float = 5.0) -> str:
    while True:
        with _state(repo) as state:
            holder, line = state["holder"], state["line"]
            if not holder and (not line or line[0]["who"] == who):
                return "it is your turn: run your ship"
            if all(w["who"] != who for w in line) and not (holder and holder["who"] == who):
                return f"you are not in line: {describe(state, who)}"
        time.sleep(every)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="turn.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("do", choices=("show", "hold", "give", "wait"))
    p.add_argument("--repo", default=".")
    p.add_argument("--card", default="")
    p.add_argument("--sha", default="")
    p.add_argument("--why", default="")
    p.add_argument("--minutes", type=int, default=60)
    p.add_argument("--take-over", default="")
    a = p.parse_args(argv)
    who = who_am_i()
    if a.do == "hold":
        if not (a.card and a.sha and a.why.strip()):
            p.error("hold needs --card, --sha and --why")
        try:
            got = take(
                a.repo, who, a.card, a.sha, "hold", a.why.strip(), a.take_over.strip(), a.minutes
            )
        except Busy as e:
            print(e)
            return 1
        print(
            f"held for {int(got['until'] - clock() + 30) // 60} min: {describe(peek(a.repo), who)}"
        )
    elif a.do == "give":
        print(give(a.repo, who))
    elif a.do == "wait":
        print(wait(a.repo, who))
    else:
        with _state(a.repo) as state:
            print(describe(state, who))
        tell_first(a.repo, who)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
