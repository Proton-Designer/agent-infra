# ruff: noqa: F811
"""Small ones between two big releases (foundry/ship/between.py), in a throwaway repo whose full check is red while a file says BAD."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hub_teams import small_ones
from tests.foundry.test_turn import turn
from tests.test_foundry import LEAD, box, golden, hub, ship  # noqa: F401
from tests.test_ship_after import TEST, deploys, git, world  # noqa: F401

ONE, TWO, THREE, FOUR = (f"01ARZ3NDEKTSV4RRFFQ69G5F{x}" for x in ("A1", "A2", "A3", "A4"))

# what agent-job does for a ship: it runs the command, and it knows which trees passed
JOBS = """#!{python}
import json, os, subprocess, sys, time
if sys.argv[1] == "status":
    at = "{tmp}/slot"
    print(json.dumps({{"test": {{"slots": [json.load(open(at))] if os.path.exists(at) else []}}, "disk_hold": ""}}))
    sys.exit(0)
if sys.argv[1] == "pass":
    ok = os.path.exists("{tmp}/green/" + sys.argv[3])
    print('{{"who": "t", "where": "t"}}' if ok else "no")
    sys.exit(0 if ok else 1)
if sys.argv[3:] == ["make", "check"]:
    for stop, code in (("ended", 143), ("killed", 137), ("limit", 124)):  # stopped, killed, or over the line's time limit
        if os.path.exists("{tmp}/" + stop):
            sys.exit(code)
    while os.path.exists("{tmp}/full"):  # all places are taken: it waits in the line
        time.sleep(0.05)
    with open("{tmp}/slot.new", "w") as f:
        json.dump({{"pid": os.getpid(), "since": time.time()}}, f)
    os.replace("{tmp}/slot.new", "{tmp}/slot")
sys.exit(subprocess.run(sys.argv[3:]).returncode)
"""
CHECK = """check:
\t@echo "$$(git rev-parse HEAD) $$(pwd)" >> {tmp}/checks
\t@while [ -e {tmp}/slow ]; do sleep 0.05; done
\t@! grep -rqs BAD hub
\t@mkdir -p {tmp}/green && touch {tmp}/green/$$(git rev-parse HEAD^{{tree}})
handin:
\t@true
"""


@pytest.fixture
def line(world, hub, tmp_path, monkeypatch):
    """The repo of `check: after`, where small ones may go between; no check of their own within 30 s unless a test says so."""
    jobs = world / ".agent-team" / "bin" / "agent-job"
    jobs.parent.mkdir(parents=True)
    jobs.write_text(JOBS.format(python=sys.executable, tmp=tmp_path))
    jobs.chmod(0o755)
    (world / ".gitignore").write_text(".agent-team\n")
    (world / "Makefile").write_text(CHECK.format(tmp=tmp_path))
    git(world, "add", "-A")
    git(world, "commit", "-qm", "its check")
    git(tmp_path / "deploy", "checkout", "-q", "--detach", "main")
    monkeypatch.setenv("SHIP_BETWEEN", "1")
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "30")
    hub.api = dict(LEAD)
    hub.posts = {
        "/v1/rooms/team-kg/messages": (200, {}),
        "/v1/teams/kg/tasks": (201, {"id": "REPAIR"}),
    }

    def put(self) -> None:  # going live completed the card: the hub moves it nowhere
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(409)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    monkeypatch.setattr(hub, "do_PUT", put, raising=False)
    return world


def branch(repo: Path, name: str, files: dict[str, str]) -> str:
    git(repo, "switch", "-qc", name, "main")
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
        git(repo, "add", path)
    git(repo, "commit", "-qm", name)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    return sha


def checked(repo: Path, tmp_path: Path, sha: str) -> None:
    """`sha` by itself passed a full check before."""
    (tmp_path / "green").mkdir(exist_ok=True)
    (tmp_path / "green" / git(repo, "rev-parse", f"{sha}^{{tree}}")).touch()


def small_given(card: str) -> dict[str, Any]:
    return {"card": card, "check": "after", "tests": [f"tests/test_{card[-2:].lower()}.py"], "execute": True}  # fmt: skip


def small(repo: Path, hub: Any, card: str, text: str = "x = 1\n") -> tuple[str, dict[str, Any]]:
    """A small approved change, and what its ship is given."""
    name = card[-2:].lower()
    sha = branch(repo, name, {f"hub/console/{name}.py": text, f"tests/test_{name}.py": "x = 1\n"})
    rows = [{"sha": s, "reviewer": "eng", "verdict": "APPROVE", "by": "eng"} for s in ("", sha)]
    hub.api[f"/v1/tasks/{card}/reviews"] = {"reviews": rows}
    return sha, small_given(card)


class Ship(threading.Thread):
    """A ship that goes on while the test does: after a small one is live, its ship waits for the full check."""

    def __init__(self, repo: Path, sha: str, given: dict[str, Any]) -> None:
        super().__init__(daemon=True)
        self.repo, self.sha, self.given = repo, sha, given
        self.out: dict[str, Any] = {}
        self.start()

    def run(self) -> None:
        self.out = ship(self.repo, self.sha, **self.given)["output"]

    def end(self) -> dict[str, Any]:
        self.join(60)
        assert self.out, "the ship did not end"
        return self.out


def until(what: Callable[[], Any], seconds: float = 30) -> None:
    end = time.time() + seconds
    while not what():
        assert time.time() < end, "it did not come"
        time.sleep(0.05)


def live(tmp_path: Path) -> str:
    return git(tmp_path / "deploy", "rev-parse", "HEAD")


def goes_live(repo: Path, hub: Any, tmp_path: Path, card: str, text: str = "x = 1\n") -> Ship:
    n = len(deploys(tmp_path))
    at = Ship(repo, *small(repo, hub, card, text))
    until(lambda: len(deploys(tmp_path)) > n or at.out)
    until(lambda: turn.peek(str(repo))["holder"] is None)
    assert not at.out, at.out  # live, and it waits
    return at


def checks(tmp_path: Path) -> list[str]:
    path = tmp_path / "checks"
    return path.read_text().splitlines() if path.exists() else []


def book(repo: Path) -> Path:
    return repo / ".git" / "ship-between.json"


def test_two_small_ones_go_live_between_two_releases_and_one_full_check_covers_all(line, hub, tmp_path):  # fmt: skip
    first = branch(line, "big-a", {"hub/a.py": "a = 1\n"})
    second = branch(line, "big-b", {"hub/b.py": "b = 1\n"})
    assert ship(line, first, execute=True)["output"]["ok"]
    one = goes_live(line, hub, tmp_path, ONE)
    assert live(tmp_path) == git(line, "rev-parse", "HEAD") and len(checks(tmp_path)) == 1
    two = goes_live(line, hub, tmp_path, TWO)
    assert one.end()["steps"][-1].startswith("full check: comes with the one that went live after")
    assert len(checks(tmp_path)) == 1 and len(json.loads(book(line).read_text())["small"]) == 2
    got = ship(line, second, execute=True)["output"]
    assert got["ok"] and "check passed" in got["steps"], got
    assert two.end()["ok"] and two.out["steps"][-1].startswith("full check passed with a later")
    assert len(checks(tmp_path)) == 2 and not book(line).exists()


def test_a_red_small_one_takes_all_small_ones_back(line, hub, tmp_path, monkeypatch):
    before = live(tmp_path)
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "5")
    one = goes_live(line, hub, tmp_path, ONE, "x = 'BAD'\n")
    two = goes_live(line, hub, tmp_path, TWO)
    got = two.end()
    assert not got["ok"] and f"rolled back: {before[:12]} is live again" in got["line"], got
    assert live(tmp_path) == before and len(deploys(tmp_path)) == 3
    assert ONE in got["line"] and TWO in got["line"] and one.end()
    repairs = [x["title"][-26:] for p, x in hub.sent if p == "/v1/teams/kg/tasks"]
    assert repairs == [ONE, TWO] and "told the team room" in got["line"]
    assert json.loads(book(line).read_text())["red"]
    where = checks(tmp_path)[0].split()[1]
    assert "ship-check-" in where and not Path(where).exists()  # its own worktree, gone again
    sha, given = small(line, hub, THREE)
    held = ship(line, sha, **given)["output"]
    assert not held["ok"] and "repair main" in held["line"], held
    # a change of docs only does not carry the red one out again
    docs = branch(line, "docs-only", {"docs/x.md": "x\n"})
    got = ship(line, docs, execute=True)["output"]
    assert not got["ok"] and "check failed" in got["line"] and live(tmp_path) == before, got
    fix = branch(line, "repair", {"hub/console/a1.py": "x = 1\n"})
    assert ship(line, fix, execute=True)["output"]["ok"]
    assert not book(line).exists() and live(tmp_path) == git(line, "rev-parse", "HEAD")


def test_a_release_that_was_checked_before_needs_no_second_check(line, hub, tmp_path, monkeypatch):
    sha = branch(line, "big", {"hub/b.py": "b = 1\n"})
    checked(line, tmp_path, sha)
    one = goes_live(line, hub, tmp_path, ONE)
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    got = ship(line, sha, execute=True)["output"]
    assert got["ok"] and any("by itself passed" in s for s in got["steps"]), got
    # live first, and then the check of both together
    assert got["steps"].index("deploy passed") < got["steps"].index("check passed")
    assert len(checks(tmp_path)) == 1 and one.end()["ok"] and not book(line).exists()


def test_red_together_keeps_the_release_and_takes_the_small_one_back(line, hub, tmp_path, monkeypatch):  # fmt: skip
    sha = branch(line, "big", {"hub/b.py": "b = 1\n"})
    checked(line, tmp_path, sha)
    one = goes_live(line, hub, tmp_path, ONE, "x = 'BAD'\n")
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    got = ship(line, sha, execute=True)["output"]
    assert not got["ok"] and "FULL CHECK RED" in got["line"], got
    assert live(tmp_path) == sha and one.end()


def test_anything_else_under_a_checked_release_means_a_full_check(line, hub, tmp_path):
    sha = branch(line, "big", {"hub/b.py": "b = 1\n"})
    checked(line, tmp_path, sha)
    other = branch(line, "other", {"hub/auth/c.py": "c = 1\n"})
    assert ship(line, other, execute=True)["output"]["ok"]
    one = goes_live(line, hub, tmp_path, ONE)
    got = ship(line, sha, execute=True)["output"]
    assert got["ok"] and not any("by itself passed" in s for s in got["steps"]), got
    assert len(checks(tmp_path)) == 2 and one.end()["ok"]


def test_a_releases_own_red_does_not_take_good_small_ones_back(line, hub, tmp_path):
    one = goes_live(line, hub, tmp_path, ONE)
    now = live(tmp_path)
    got = ship(line, branch(line, "big", {"hub/b.py": "BAD\n"}), execute=True)["output"]
    assert not got["ok"] and "check failed" in got["line"] and "NOT deployed" in got["line"], got
    assert live(tmp_path) == now and not book(line).exists() and one.end()["ok"]
    assert len(checks(tmp_path)) == 2


def test_at_most_three_and_then_a_full_check_first(line, hub, tmp_path):
    waiting = [goes_live(line, hub, tmp_path, card) for card in (ONE, TWO, THREE)]
    sha, given = small(line, hub, FOUR)
    got = ship(line, sha, **given)["output"]
    assert not got["ok"] and "3 small ones are live" in got["line"] and len(deploys(tmp_path)) == 3
    assert ship(line, branch(line, "big", {"hub/b.py": "b = 1\n"}), execute=True)["output"]["ok"]
    assert all(w.end()["ok"] for w in waiting)
    assert ship(line, sha, **(given | {"execute": False}))["output"]["ok"]


def test_the_low_risk_list_is_the_same_and_switched_off_nothing_changes(line, hub, tmp_path, monkeypatch):  # fmt: skip
    sha, given = small(line, hub, ONE)
    bad = branch(line, "auth", {"hub/auth/a.py": "x = 1\n"})
    hub.api[f"/v1/tasks/{ONE}/reviews"]["reviews"] += [{"sha": bad, "reviewer": "eng", "verdict": "APPROVE"}]  # fmt: skip
    got = ship(line, bad, **given)["output"]
    assert not got["ok"] and "under hub/auth/" in got["line"] and not deploys(tmp_path), got
    monkeypatch.delenv("SHIP_BETWEEN")
    got = ship(line, sha, **given)["output"]
    assert got["ok"] and got["steps"][1:5] == ["handin passed", "tests passed", "deploy passed", "check passed"]  # fmt: skip
    assert checks(tmp_path)[0].split()[1] == str(line.resolve()) and not book(line).exists()


def test_a_small_one_goes_first_in_the_line_but_not_before_one_that_was_told(line, monkeypatch):
    told: list[str] = []
    monkeypatch.setattr(turn, "_send", lambda to, text: told.append(to))
    repo = str(line)
    a = turn.take(repo, "a", ONE, "a" * 40, "ship")
    for who, is_small in (("big", False), ("big2", False), ("s1", True), ("s2", True)):
        with pytest.raises(turn.Busy):
            turn.take(repo, who, TWO, "b" * 40, "ship", small=is_small)
    assert [w["who"] for w in turn.peek(repo)["line"]] == ["s1", "s2", "big", "big2"]
    turn.done(repo, a)
    turn.done(repo, turn.take(repo, "s1", ONE, "a" * 40, "ship", small=True))
    turn.done(repo, turn.take(repo, "s2", ONE, "a" * 40, "ship", small=True))
    assert told == ["s1", "s2", "big"]
    with pytest.raises(turn.Busy, match="place 2"):
        turn.take(repo, "s3", ONE, "a" * 40, "ship", small=True)
    turn.done(repo, turn.take(repo, "big", ONE, "a" * 40, "ship"))


def test_a_small_one_under_the_leads_own_hold_leaves_the_hold(line, hub, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TEAM_AGENT", "kg-lead")
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    turn.take(str(line), "kg-lead", TWO, "b" * 40, "hold", "full check")
    sha, given = small(line, hub, ONE)
    got = ship(line, sha, **given)["output"]
    assert got["ok"] and "check passed" in got["steps"], got
    holder = turn.peek(str(line))["holder"]
    assert holder["kind"] == "hold" and holder["card"] == TWO


def test_a_check_that_runs_without_an_answer_takes_it_back(line, hub, tmp_path, monkeypatch):
    before = live(tmp_path)
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    monkeypatch.setenv("SHIP_BETWEEN_RUN_S", "3")
    (tmp_path / "slow").touch()  # a check that hangs
    got = ship(line, small(line, hub, ONE)[0], **small_given(ONE))["output"]
    (tmp_path / "slow").unlink()
    assert not got["ok"] and "NO FULL CHECK" in got["line"] and live(tmp_path) == before, got
    assert "told the team room" in got["line"] and json.loads(book(line).read_text())["told"]


def test_the_wait_in_the_line_of_jobs_is_not_the_checks_time(line, hub, tmp_path, monkeypatch):
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    monkeypatch.setenv("SHIP_BETWEEN_RUN_S", "3")
    (tmp_path / "full").touch()
    one = goes_live(line, hub, tmp_path, ONE)
    now = live(tmp_path)
    until(lambda: json.loads(book(line).read_text()).get("checker"))
    time.sleep(5)  # longer than it may run
    assert not one.out
    (tmp_path / "full").unlink()
    assert one.end()["ok"] and "check passed" in one.out["steps"], one.out
    assert live(tmp_path) == now and not book(line).exists()


@pytest.mark.parametrize(
    ("stop", "why"),
    [
        ("full", "waited in the line"),
        ("slow", "still running when this ship's time was over"),
        ("ended", "ended from outside"),
        ("killed", "ended from outside"),
        ("limit", "time limit"),
    ],
)
def test_a_check_with_no_fair_try_takes_nothing_back_and_says_so(line, hub, tmp_path, monkeypatch, stop, why):  # fmt: skip
    """It never got a place, still ran when the ship itself had to end, or was stopped, killed or cut off by the job line."""
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    monkeypatch.setenv("SHIP_BETWEEN_LAST_S", "8")
    (tmp_path / stop).touch()
    got = ship(line, small(line, hub, ONE)[0], **small_given(ONE))["output"]
    (tmp_path / stop).unlink()
    assert not got["ok"] and "Nothing was taken back: they stay live, unchecked" in got["line"], got
    assert why in got["line"]
    assert live(tmp_path) == git(line, "rev-parse", "HEAD") and len(deploys(tmp_path)) == 1
    left = json.loads(book(line).read_text())
    assert not left.get("red") and not left["checker"]
    sent = [(p, x) for p, x in hub.sent if p != "/v1/messages"]
    assert [p for p, _ in sent if "messages" in p] == ["/v1/rooms/team-kg/messages"]
    assert not [p for p, _ in sent if p.endswith("/tasks")]  # no card goes back
    # the next release's check covers it
    assert ship(line, branch(line, "big", {"hub/b.py": "b = 1\n"}), execute=True)["output"]["ok"]
    assert not book(line).exists()


def test_a_ship_that_ends_while_it_takes_them_back_is_told_by_the_supervisor(line, hub, tmp_path, monkeypatch):  # fmt: skip
    """The note says "told" only when the team was told how it ended: until then the supervisor does not keep quiet."""
    prod, seen = line / "scripts" / "prod.sh", tmp_path / "at-deploy"
    prod.write_text(prod.read_text().replace("#!/bin/sh\n", f"#!/bin/sh\ncp {book(line)} {seen}\n", 1))  # fmt: skip
    git(line, "commit", "-qam", "its deploy keeps the note as it was")
    git(tmp_path / "deploy", "checkout", "-q", "--detach", "main")
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    got = ship(line, small(line, hub, ONE, "x = 'BAD'\n")[0], **small_given(ONE))["output"]
    assert not got["ok"] and "rolled back" in got["line"] and len(deploys(tmp_path)) == 2, got
    after, much_later = book(line).read_text(), time.time() + 2 * small_ones.LATE_S
    assert small_ones.left(book(line).parent, much_later) is None
    book(line).write_text(seen.read_text())  # as it stood when the way back began
    assert small_ones.left(book(line).parent, time.time()) is None  # it may still be at it
    found = small_ones.left(book(line).parent, much_later)
    assert found and found.red and found.cards == (ONE,)
    assert json.loads(after)["told"]


def test_a_red_one_nobody_could_be_told_of_is_not_marked_told(line, hub, tmp_path, monkeypatch):
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    hub.posts = {"/v1/rooms/team-kg/messages": (500, {})}
    got = ship(line, small(line, hub, ONE, "x = 'BAD'\n")[0], **small_given(ONE))["output"]
    assert "nobody was told" in got["line"], got
    note = json.loads(book(line).read_text())
    assert note["red"] and not note.get("told")


def test_a_damaged_note_stops_a_ship_and_says_what_to_do(line, hub, tmp_path):
    book(line).write_text('{"before": ')
    sha = branch(line, "big", {"hub/b.py": "b = 1\n"})
    got = ship(line, sha, execute=True)["output"]
    assert not got["ok"] and not deploys(tmp_path), got
    for words in ("ship-between.json is damaged", "make check", "prod.sh deploy", "move the file"):
        assert words in got["line"], got
    book(line).unlink()
    assert ship(line, sha, execute=True)["output"]["ok"]


def test_one_that_comes_while_an_earlier_one_is_checked_gets_its_own(line, hub, tmp_path, monkeypatch):  # fmt: skip
    (tmp_path / "slow").touch()
    monkeypatch.setenv("SHIP_BETWEEN_WAIT_S", "1")
    one = goes_live(line, hub, tmp_path, ONE)
    good = live(tmp_path)
    until(lambda: checks(tmp_path))
    two = goes_live(line, hub, tmp_path, TWO, "x = 'BAD'\n")
    (tmp_path / "slow").unlink()
    assert one.end()["ok"]
    got = two.end()
    # the first one was green by itself: it stays, and its card too
    assert not got["ok"] and f"rolled back: {good[:12]} is live again" in got["line"], got
    assert live(tmp_path) == good and ONE not in got["line"] and len(checks(tmp_path)) == 2


@pytest.mark.parametrize("path", ["hub/db/migrations/999_x.sql", "hub/console/migrations/9.sql"])
def test_a_migration_is_never_a_small_one(line, hub, tmp_path, path):
    sha = branch(line, "mig", {path: "CREATE TABLE t (x TEXT);\n", "tests/test_a1.py": "x = 1\n"})
    rows = [{"sha": s, "reviewer": "eng", "verdict": "APPROVE"} for s in ("", sha)]
    hub.api[f"/v1/tasks/{ONE}/reviews"] = {"reviews": rows}
    main = git(line, "rev-parse", "HEAD")
    got = ship(line, sha, **small_given(ONE))["output"]
    assert not got["ok"] and f"not allowed: {path} is" in got["line"], got
    assert git(line, "rev-parse", "HEAD") == main and not deploys(tmp_path)
