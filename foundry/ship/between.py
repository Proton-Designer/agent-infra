"""Small changes between two big releases (SHIP_BETWEEN=1, off unless set). What may go this way is decided by low_risk.py alone.

A small one (`check: after`) goes live after `make handin` and its own tests and gives the turn back at once. What is live without a
full check is written down here, in ship-between.json in the git folder: at most MOST small ones at a time. They are checked by
  * the full check of the next release, which tests a later tree with them in it; or
  * their own, when no release started within WAIT_S of the first one: in a worktree of its own, so main stays free; the ship of the
    newest one runs it.
A release whose own tree already passed a full check needs no second one because of small ones that went live under it: it goes
live after hand-in and their tests, as if they had been shipped right after it, and the full check of both together follows.
Red, or running for RUN_S without an answer: what was live before the first small one (or that release without them) is deployed
again, all their cards go back, and nothing more goes this way until a full check of a later tree is green. A check that never got
to run, still ran when the ship's own time was over, or was ended by somebody or by the job line says nothing about them: nothing
is taken back, they stay live, the lead is told."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

MOST = 3  # a red check has at most this many small causes
WAIT_S = float(os.environ.get("SHIP_BETWEEN_WAIT_S") or 600)
SHIP_S = 1800  # a release that runs when the wait is over gets this much longer to check them too
RUN_S = float(
    os.environ.get("SHIP_BETWEEN_RUN_S") or 2700
)  # how long their own check may run; the wait for a place is not counted
LAST_S = float(
    os.environ.get("SHIP_BETWEEN_LAST_S") or 4500
)  # the runner stops a ship after 5400 s: time is left to take them back


def on() -> bool:
    return os.environ.get("SHIP_BETWEEN") == "1"


class Unreadable(Exception):
    pass


class Book:
    """{"before": what to go back to, "small": [{card, head, tests, at: when it went live, by: who shipped it}], "heads": every commit that was live with them in it, the last
    one newest, "checker": pid of a check of their own, "red": bool, "red_at": when it was seen, "told": bool}

    "red" is written before anything is taken back, "told" only when the team was told how that ended: red and not told means the ship
    died in between, and the supervisor tells the lead (hub_teams/small_ones.py)."""

    def __init__(self, git_dir: Path) -> None:
        self.path = git_dir / "ship-between.json"

    def read(self) -> dict[str, Any] | None:
        try:
            got = json.loads(self.path.read_text())
            whole = (
                got["before"]
                and got["heads"][-1]
                and all(x["card"] and x["head"] for x in got["small"])
            )
            if not whole:
                raise ValueError
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            raise Unreadable(
                f"{self.path} is damaged, and no ship goes until it is gone. It said which small changes are live without a full"
                " check. What to do: 1. run `make check` on main. 2. Green: move the file away and ship again. Red: first deploy the"
                " last commit that passed a full check (`scripts/prod.sh deploy <commit>`), then move the file away and repair main"
                " with a revert commit."
            ) from None
        return got

    def write(self, got: dict[str, Any] | None) -> None:
        if got is None:
            self.path.unlink(missing_ok=True)
            return
        new = self.path.with_suffix(f".{os.getpid()}")
        new.write_text(json.dumps(got))
        new.replace(self.path)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Held by whoever changes what is live, from looking at the book to the end of the deploy: a red check and a release that
        is about to go out never pass each other."""
        fd = os.open(self.path.with_suffix(".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def refused(got: dict[str, Any] | None) -> str:
    """Why no small one may go now; "" when one may."""
    if got and got.get("red"):
        return f"the full check of {got['heads'][-1][:12]} failed: repair main (a revert commit) and ship that the usual way"
    if got and len(got["small"]) >= MOST:
        return f"{MOST} small ones are live without a full check: the next one goes after it"
    return ""


def cards(got: dict[str, Any]) -> list[str]:
    return [s["card"] for s in got["small"]]


def tests(got: dict[str, Any]) -> list[str]:
    return sorted({t for s in got["small"] for t in s["tests"]})


def since(got: dict[str, Any], otherwise: float) -> float:
    """When the first of them went live."""
    return float(got["small"][0].get("at") or otherwise) if got["small"] else otherwise


def checked(got: dict[str, Any], head: str) -> dict[str, Any] | None:
    """The book after a green full check of `head`: None when nothing newer is live. Small ones that came after it stay, and a red
    check of theirs goes back to `head`. With a release on top everything stays as it was: together they are not checked yet."""
    at = got["heads"].index(head) + 1 if head in got["heads"] else 0
    later = got["heads"][at:]
    if not later:
        return None
    rest = [s for s in got["small"] if s["head"] in later]
    if at == 0 or len(rest) < len(later):
        return got | {"checker": 0}
    return got | {"before": head, "small": rest, "heads": later, "checker": 0}
