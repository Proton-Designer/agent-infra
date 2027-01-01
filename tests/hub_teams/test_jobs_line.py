"""RM-4 step 2, practice: the order of the line by card. One test per rule, mixed versions, the file missing and stale. The old
order still decides every start; the door's line says what this order would have picked."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from hub_teams import jobs, supervisor

A, B, C = "01" + "A" * 24, "01" + "B" * 24, "01" + "C" * 24
SHA = "ab" * 20


@pytest.fixture
def q(tmp_path, monkeypatch):
    for name in (
        jobs.HELD,
        jobs.WORKERS,
        jobs.URGENT,
        jobs.RESULT_SESSION,
        jobs.SESSION,
        "AGENT_JOBS_AGE_S",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    (tmp_path / "jobs").mkdir()
    return Line(tmp_path / "jobs")


class Line:
    """Tickets written as a waiter writes them, and the supervisor's file."""

    def __init__(self, state: Path) -> None:
        self.state, self.n = state, 0
        self.cards: dict = {}
        self.branches: dict = {}
        self.members = {"x-1": "x", "x-2": "x", "y-1": "y"}
        self.leads = {"x": "x-1", "y": "y-1"}
        self.write()

    def write(self, age: float = 0) -> None:
        got = {
            "at": time.time() - age,
            "cards": self.cards,
            "branches": self.branches,
            "members": self.members,
            "leads": self.leads,
        }
        (self.state / jobs.LINE_FILE).write_text(json.dumps(got))

    def card(self, card: str, urgent: str = "", waited: bool = False, team: str = "x") -> str:
        self.cards[card] = {"team": team, "urgent": urgent, "waited": waited}
        self.write()
        return card

    def ticket(
        self, waited: float = 10, who: str = "x-1", v: int | None = jobs.VERSION, **entry
    ) -> Path:
        self.n += 1
        path = self.state / f"{int((time.time() - waited) * 1e9):020d}.{900000 + self.n}"
        path.write_text(json.dumps({"who": who, **({} if v is None else {"v": v}), **entry}))
        return path

    def said(self, mine: Path, *others: Path) -> dict:
        return jobs._said_of_line("heavy", [mine, *others], mine)

    def order(self, *tickets: Path, served: dict | None = None) -> list[Path]:
        line = jobs._line_file()
        return sorted(
            tickets,
            key=lambda p: jobs._line_rank(p, json.loads(p.read_text()), line, served or {})[0],
        )

    def rank(self, ticket: Path) -> str:
        return jobs._line_rank(ticket, json.loads(ticket.read_text()), jobs._line_file(), {})[1]

    def hold(self, key: str = "k", sha: str = SHA, kind: str = "hold", left: float = 600) -> None:
        holder = {
            "who": "x-lead",
            "card": C,
            "sha": sha,
            "kind": kind,
            "token": "t",
            "until": time.time() + left,
        }
        (self.state / f"turn-{key}.json").write_text(json.dumps({"holder": holder, "line": []}))


def test_urgent_goes_first_ayman_before_a_lead_then_the_longest_wait(q):
    q.card(A, urgent="lead")
    q.card(B, urgent="owner")
    old_lead, new_lead = q.ticket(waited=900, card=A), q.ticket(waited=20, card=A)
    ayman, rest = q.ticket(waited=5, card=B), q.ticket(waited=3000)
    q.hold()
    release = q.ticket(waited=2000, turn="k", sha=SHA)
    assert q.order(rest, release, new_lead, old_lead, ayman)[:3] == [ayman, old_lead, new_lead]
    assert (q.rank(ayman), q.rank(old_lead)) == ("urgent (Ayman)", "urgent (lead)")


def test_after_an_hour_a_job_is_right_behind_urgent(q):
    q.card(A, urgent="lead")
    q.hold()
    urgent, release = q.ticket(card=A), q.ticket(turn="k", sha=SHA)
    aged, fresh = q.ticket(waited=3700, long=True), q.ticket(waited=100)
    assert q.order(fresh, release, aged, urgent) == [urgent, aged, release, fresh]
    assert q.rank(aged) == "waited over 1 h"


def test_the_release_is_the_commit_somebody_holds_the_turn_for(q):
    q.card(A, waited=True)
    q.hold(sha=SHA[:12])
    release, waited = q.ticket(waited=5, turn="k", sha=SHA), q.ticket(waited=500, card=A)
    assert q.order(waited, release) == [release, waited] and q.rank(release) == "release"
    assert q.rank(q.ticket(turn="k", sha="cd" * 20)) == "the rest, short"
    assert q.rank(q.ticket(turn="other", sha=SHA)) == "the rest, short"
    q.hold(left=-1)
    assert q.rank(release) == "the rest, short"
    q.hold(kind="ship")  # a ship whose process is gone holds nothing
    assert q.rank(release) == "the rest, short"
    lock = os.open(q.state / "turn-t.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX)
        assert q.rank(release) == "release"
    finally:
        os.close(lock)


def test_a_marked_release_counts_only_for_a_job_that_names_the_card(q, monkeypatch, capsys):
    q.card(A, team="y")
    q.card(B, team="y")
    q.branches = {"/r": {"topic": A}}
    q.write()
    monkeypatch.setenv("AGENT_TEAM_AGENT", "y-1")
    assert jobs.main(["release", "--card", A]) == 0
    named = q.ticket(who="y-1", card=A)
    by_branch = q.ticket(who="y-1", repo="/r", branch="topic")
    other = q.ticket(who="y-2", card=B)
    assert [q.rank(t) for t in (named, by_branch, other)] == [
        "release",
        "the rest, short",
        "the rest, short",
    ]
    assert jobs.main(["release", "--card", B]) == 0  # one per team
    assert [q.rank(named), q.rank(other)] == ["the rest, short", "release"]
    monkeypatch.setattr(jobs, "clock", lambda: time.time() + jobs.MARK_S + 1)
    q.write(age=-jobs.MARK_S)  # the supervisor goes on writing; only the mark is old
    assert q.rank(q.ticket(who="y-2", card=B, waited=-jobs.MARK_S)) == "the rest, short"
    assert jobs.main(["release", "--card", B]) == 0  # the lead sets it again
    assert q.rank(q.ticket(who="y-2", card=B, waited=-jobs.MARK_S)) == "release"
    assert jobs.main(["release", "--off"]) == 0 and jobs._read(q.state / jobs.MARK_FILE) == {}


def test_a_mark_ends_with_its_card_and_only_the_lead_sets_it(q, monkeypatch, capsys):
    q.card(A, team="y")
    for who in ("y-2", "x-1", ""):
        monkeypatch.setenv("AGENT_TEAM_AGENT", who)
        assert jobs.main(["release", "--card", A]) == 2
    assert (
        "only the team's lead" in capsys.readouterr().out
        and not (q.state / jobs.MARK_FILE).exists()
    )
    monkeypatch.setenv("AGENT_TEAM_AGENT", "y-1")
    assert jobs.main(["release", "--card", C]) == 2  # no such open card
    assert jobs.main(["release", "--card", A]) == 0
    ticket = q.ticket(who="y-1", card=A)
    assert q.rank(ticket) == "release"
    del q.cards[A]  # done
    q.write()
    assert q.rank(ticket) == "the rest, short"
    q.write(age=901)
    assert jobs.main(["release", "--off"]) == 2


def test_a_long_job_moves_up_under_a_stream_of_short_ones(q, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(jobs, "clock", lambda: now[0])
    long = q.ticket(waited=0, long=True, who="y-1")
    picked = []
    for minute in range(0, 75, 5):  # every 5 minutes a new short job, and one slot to give
        now[0] = jobs._stamp(long) + minute * 60 + 1
        q.write(age=time.time() - now[0])
        short = q.ticket(waited=time.time() - now[0], long=False)
        picked.append(q.order(long, short)[0] == long)
        short.unlink()
    assert picked == [minute >= 60 for minute in range(0, 75, 5)]


def test_a_card_others_wait_on_comes_before_the_rest(q):
    q.card(A, waited=True)
    q.card(B)
    waited, rest = q.ticket(waited=5, card=A), q.ticket(waited=500, card=B)
    assert q.order(rest, waited) == [waited, rest] and q.rank(waited) == "others wait on its card"


def test_in_the_rest_short_goes_before_long(q):
    long, short = q.ticket(waited=500, long=True), q.ticket(waited=5, long=False)
    assert q.order(long, short) == [short, long]
    assert (q.rank(short), q.rank(long)) == ("the rest, short", "the rest, long")


def test_equal_ones_take_turns_by_team(q):
    x1, x2, y = (
        q.ticket(waited=500, who="x-1"),
        q.ticket(waited=400, who="x-2"),
        q.ticket(waited=5, who="y-1"),
    )
    assert q.order(x1, x2, y) == [x1, x2, y]  # no team served yet: the longest wait
    assert q.order(x1, x2, y, served={"x": 100.0}) == [y, x1, x2]
    assert q.order(x1, x2, y, served={"x": 100.0, "y": 200.0}) == [x1, x2, y]
    q.said(x1, x2, y)  # x takes a slot: noted for the next time
    assert q.said(x2, y)["would"]["who"] == "y-1"


def test_the_card_is_the_named_one_else_the_branchs(q):
    q.card(A, urgent="lead")
    q.card(B, waited=True)
    q.branches = {"/r": {"topic": A}}
    q.write()
    assert q.said(q.ticket(repo="/r", branch="topic"))["card"] == A
    named = q.said(q.ticket(repo="/r", branch="topic", card=B))
    assert (named["card"], named["rank"]) == (B, "others wait on its card")
    assert q.said(q.ticket(repo="/r", branch="other"))["card"] is None


def test_without_a_binding_the_open_card_of_the_commit_counts_else_the_one_in_progress(q):
    for card in (A, B, C):
        q.card(card)
    line = {**jobs._line_file(), "doing": {"x-1": B}, "branches": {"/r": {"bound": C}}}

    def of(who="x-1", **entry):
        return jobs._card_of({"who": who, **entry}, line)

    assert of(card=A, repo="/r", branch="bound", commit_card=B) == A
    assert of(repo="/r", branch="bound", commit_card=A) == C
    assert of(repo="/r", branch="other", commit_card=A) == A
    assert of(repo="/r", branch="other", commit_card="01" + "D" * 24) == B, "that card is done"
    assert of(repo="/r", branch="other") == B
    assert of(who="x-2") == ""


@pytest.mark.parametrize(
    "script,goes_to",
    [
        ("cd {d} && make check", True),
        ('set -e\nD={d}; cd "$D" && pytest 2>&1 | tail -3', True),
        ("cd {d}\nmake check; echo 'it is done", True),
        ("echo first; cd {d}", False),
        ("cd {d}/none && make check", False),
        ("cd $UNSET && make check", False),
    ],
)
def test_a_script_that_starts_with_cd_works_in_that_folder(tmp_path, script, goes_to):
    d = str(tmp_path)
    for shell in (["bash", "-c"], ["env", "A=1", "sh", "-lc"]):
        assert jobs._run_folder([*shell, script.format(d=d)]) == (d if goes_to else ".")
    assert jobs._run_folder(["python3", "-c", script.format(d=d)]) == "."


def test_the_commits_of_the_branch_name_its_card_newest_first(q, tmp_path):
    tree = tmp_path / "tree"

    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "-C", str(tree), *who, *args], check=True, capture_output=True)

    def commit(text):
        git("commit", "--allow-empty", "-qm", text)

    subprocess.run(["git", "init", "-q", "-b", "main", str(tree)], check=True)
    commit(f"on main (card: {A})")
    script = ["bash", "-c", f"cd {tree} && make check"]
    assert "commit_card" not in jobs._where(script), "main's own commits name no job's card"
    git("checkout", "-qb", "topic")
    assert "commit_card" not in jobs._where(script)
    commit(f"first (card: {B})")
    commit(f"second (card: {C})")
    commit("third, no card")
    assert jobs._where(script)["commit_card"] == C
    assert jobs._where(script)["branch"] == "topic"
    git("checkout", "-qb", "release", "main")
    git("merge", "-q", "--no-ff", "topic", "-m", "Merge topic")
    assert "commit_card" not in jobs._where(script), "what was merged in is not this branch's work"


def test_the_same_steps_in_another_wrapping_keep_their_length(q):
    def wrapped(folder, tail):
        script = f"cd /w/{folder} && make handin; a=$?; uv run --frozen pytest -q -n 4 tests/hub_teams {tail}"
        return ["bash", "-c", script]

    jobs._remember_length(wrapped("one", "> /tmp/1.log"), 700, "/r")
    assert jobs._is_long(wrapped("two", "2>&1 | tail -3"), "/r")
    assert not jobs._is_long(wrapped("two", ""), "/other")
    assert not jobs._is_long(wrapped("two", "tests/teams"), "/r"), "more files is other work"
    jobs._remember_length(["sh", "-c", "echo one"], 700, "/r")
    assert not jobs._is_long(["sh", "-c", "echo two"], "/r"), "no step known: the exact command"


def test_what_it_would_have_picked_stands_next_to_what_ran(q):
    q.card(A, urgent="owner")
    ran, urgent = q.ticket(waited=100), q.ticket(waited=5, who="y-1", card=A)
    assert q.said(ran, urgent) == {
        "card": None,
        "rank": "the rest, short",
        "waiting": 2,
        "would": {"who": "y-1", "card": A, "rank": "urgent (Ayman)"},
    }
    assert q.said(urgent)["would"] is None


def test_while_an_older_copy_waits_the_old_order_holds(q):
    q.card(A, urgent="owner")
    ran, urgent = q.ticket(waited=100, v=None), q.ticket(waited=5, card=A)
    said = q.said(ran, urgent)
    assert said["old_copy"] is True and said["would"] is None


@pytest.mark.parametrize("gone", ["missing", "stale"])
def test_without_a_fresh_file_every_job_is_the_rest(q, gone):
    q.card(A, urgent="owner")
    q.card(B, waited=True)
    if gone == "missing":
        (q.state / jobs.LINE_FILE).unlink()
    else:
        q.write(age=901)
    q.hold()
    urgent, waited = q.ticket(waited=5, card=A), q.ticket(waited=50, card=B)
    release, aged = q.ticket(waited=100, turn="k", sha=SHA), q.ticket(waited=3700)
    assert q.order(urgent, waited, release, aged) == [aged, release, waited, urgent]  # by arrival
    assert {q.rank(t) for t in (urgent, waited, release)} == {"the rest, short"}
    assert q.said(urgent)["line_file"] == "missing or old"


def test_a_file_that_is_not_the_supervisors_counts_as_none(q):
    (q.state / jobs.LINE_FILE).write_text(json.dumps({"at": time.time(), "cards": []}))
    assert jobs._line_file() == {}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True).stdout.strip()  # fmt: skip


def test_where_a_job_runs_is_named_as_the_hubs_hook_names_it(q, tmp_path):
    repo, tree = tmp_path / "repo", tmp_path / "tree"
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    git(repo, "commit", "-qm", "first", "--allow-empty")
    git(repo, "worktree", "add", "-qb", "topic", str(tree))
    got = jobs._where(["uv", "run", "--directory", str(tree), "pytest"])
    assert (got["repo"], got["branch"]) == (os.path.realpath(repo), "topic")
    assert got["sha"] == git(tree, "rev-parse", "HEAD")
    from foundry.ship import turn

    assert got["turn"] == turn._key(str(tree))
    assert jobs._where(["make", "-C", str(tree), "check"])["branch"] == "topic"
    assert jobs._where(["uv", "run", "--directory", str(tmp_path), "pytest"]) == {}


def test_the_old_order_still_decides_and_the_line_says_what_would_have(q, tmp_path):
    """Two tickets wait behind a running job: the ordinary one came first and runs first; the line says Ayman's would have."""
    q.card(A, urgent="owner")
    (tmp_path / "pressure").write_text("1")
    env = {**os.environ, "AGENT_JOBS_PRESSURE_FILE": str(tmp_path / "pressure"), "AGENT_JOBS_TEST_SLOTS": "1",
           "AGENT_JOBS_MIN_FREE_GB": "0"}  # fmt: skip

    def start(who: str, code: str, *flags: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, jobs.__file__, "test", *flags, "--", sys.executable, "-c", code],
            env={**env, "AGENT_TEAM_AGENT": who},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def until(cond) -> None:
        end = time.monotonic() + 20
        while not cond():
            assert time.monotonic() < end
            time.sleep(0.05)

    go, queue = tmp_path / "go", q.state / "heavy.queue"
    first = start("x-1", f"import os,time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
    until(lambda: (q.state / "heavy.holder").exists())
    second = start("x-2", "pass")
    until(lambda: len(list(queue.iterdir())) == 1)
    third = start("y-1", "pass", "--card", A)
    until(lambda: len(list(queue.iterdir())) == 2)
    go.write_text("1")
    assert [p.wait(30) for p in (first, second, third)] == [0, 0, 0]
    starts = [
        x
        for x in (json.loads(t) for t in (q.state / "door.jsonl").read_text().splitlines())
        if "rank" in x
    ]
    assert [x["who"] for x in starts] == ["x-1", "x-2", "y-1"]  # the old order decided
    assert starts[1]["would"] == {"who": "y-1", "card": A, "rank": "urgent (Ayman)"}
    assert (starts[2]["card"], starts[2]["would"]) == (A, None)


def test_the_order_is_only_for_the_test_and_build_slot(q):
    q.card(A, urgent="owner")
    assert jobs.run("deploy", [sys.executable, "-c", "pass"], card=A) == 0
    start = json.loads((q.state / "door.jsonl").read_text().splitlines()[0])
    assert (
        start["lane"] == "deploy"
        and "rank" not in start
        and not (q.state / "line-turns.json").exists()
    )


def test_the_supervisor_writes_the_file_only_from_an_answer(q):
    (q.state / jobs.LINE_FILE).unlink()
    answer: dict = {}
    sup: Any = types.SimpleNamespace(
        api=types.SimpleNamespace(job_line=lambda host: answer), host="mini"
    )
    assert (
        supervisor.TeamSupervisor.write_job_line(sup) is False
        and not (q.state / jobs.LINE_FILE).exists()
    )
    answer.update(cards={A: {"urgent": "owner", "waited": False}}, branches={}, members={})
    assert supervisor.TeamSupervisor.write_job_line(sup) is True
    assert jobs._line_file()["cards"][A]["urgent"] == "owner"
