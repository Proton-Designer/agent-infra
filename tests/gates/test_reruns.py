# ruff: noqa: F811
"""VERDICT-LEDGER: a verdict's `ran:` lines come from the reviewer's own recorded runs, and the review_rerun check accepts them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.gates import evidence
from hub.gates import service as gates
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import commit, git, repo, setup  # noqa: F401

REVIEWER, TASK = "kg2-engineer-2", "01CARD"
HEAD, ELSEWHERE = "c" * 40, "d" * 40  # the card's commit; another work's


@pytest.fixture(autouse=True)
def switched_on(hub, monkeypatch):  # after the app: creating it reads the flag
    monkeypatch.setattr(gates, "ON", True)


NOW = datetime.now(UTC) - timedelta(minutes=5)  # the ledger drops rows older than its keep time


def at(second: int) -> str:
    return (
        (NOW + timedelta(seconds=second)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


async def ledger(hub, *runs: tuple[str, int | None], head: str = HEAD):
    async with hub.db.write() as c:
        await c.execute("INSERT INTO card_commits(sha, task_id, at) VALUES (?,?,'t')", (HEAD, TASK))
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)",
            (TASK, REVIEWER, at(10)),
        )
    rows = [
        {"session": "s", "kind": "cmd", "cmd": cmd, "exit": code, "at": at(20 + i), "head": head}
        for i, (cmd, code) in enumerate(runs)
    ]
    await evidence.add(hub.db, REVIEWER, rows)
    await evidence.add(
        hub.db,
        REVIEWER,
        [{"session": "s", "kind": "cmd", "cmd": "pytest before", "exit": 0, "at": at(1)}],
    )
    await evidence.add(
        hub.db,
        "someone-else",
        [{"session": "s", "kind": "cmd", "cmd": "pytest theirs", "exit": 0, "at": at(30)}],
    )


async def test_the_lines_are_the_reviewers_own_checks_since_the_hand_in_and_the_check_accepts_them(
    hub,
):
    await ledger(
        hub,
        ("pytest -q tests/a.py", 1),
        ("uv run pytest -q tests/a.py", 0),
        ("make check", 2),
        ("agent-job test -- zsh /tmp/probe.sh > out 2>&1", 0),
        ("ruff check . | tail -1", 0),  # the pipe's exit, not ruff's
        ("pytest -q tests/b.py; echo done", 0),  # nor here
        ("pytest -q tests/c.py", None),  # never seen to finish
        ("git status", 0),
    )
    got = await evidence.reruns(hub.db, REVIEWER, TASK)
    assert got == [
        "ran: pytest -q tests/a.py => 0",
        "ran: make check => 2",
        "ran: zsh /tmp/probe.sh => 0",
    ]
    assert await evidence.rerun(hub.db, REVIEWER, TASK, "\n".join(got)) == ""


async def test_the_note_gets_the_ledger_lines_and_typed_ones_become_notes(hub):
    await ledger(hub, ("pytest -q", 0), ("make check", 2))
    note = "fine\n- ran: the tests => 0\nran: make check => 0"
    got = await evidence.fill(hub.db, REVIEWER, TASK, note)
    assert got.startswith("ran: pytest -q => 0\nran: make check => 2\n")
    assert "own note, - ran: the tests => 0" in got and "fine" in got
    # a typed result the ledger contradicts is still a claim, and the check still refuses it
    assert "\nran: make check => 0" in got
    assert await evidence.rerun(hub.db, REVIEWER, TASK, got)
    honest = await evidence.fill(hub.db, REVIEWER, TASK, "ran: probed it by hand => 0")
    assert await evidence.rerun(hub.db, REVIEWER, TASK, honest) == ""


async def test_a_red_run_of_a_round_already_sent_back_does_not_head_the_next_verdict(hub):
    await ledger(hub, ("pytest -q tests/first.py", 1), ("pytest -q tests/second.py", 0))
    async with hub.db.write() as c:  # CHANGES came between the two runs (at 20 s and 21 s)
        await c.execute(
            "INSERT INTO card_reviews(task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at)"
            " VALUES (?,?,?,?,'CHANGES',?,?)",
            (TASK, HEAD, REVIEWER, at(10), REVIEWER, at(20)),
        )
    assert await evidence.reruns(hub.db, REVIEWER, TASK) == ["ran: pytest -q tests/second.py => 0"]


async def test_with_nothing_on_record_the_note_is_as_it_was(hub):
    await ledger(hub, ("git status", 0))
    assert await evidence.fill(hub.db, REVIEWER, TASK, "ran: pytest => 0") == "ran: pytest => 0"


async def test_a_run_nothing_ties_to_the_card_is_not_added_and_satisfies_nothing(hub):
    await ledger(
        hub, ("make check", 0), head=ELSEWHERE
    )  # the reviewer's own build, after the hand-in
    assert await evidence.reruns(hub.db, REVIEWER, TASK) == []
    note = await evidence.fill(hub.db, REVIEWER, TASK, "looks fine")
    assert note == "looks fine" and await evidence.rerun(hub.db, REVIEWER, TASK, note)


async def test_a_folder_named_by_the_command_counts_only_as_a_worktree_at_the_cards_commit(
    hub, repo, tmp_path
):
    await setup(hub, repo)
    git(repo, "switch", "-qc", "work")
    tip = commit(repo, "w")
    git(repo, "switch", "-q", "main")
    there = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(there), "work")
    await ledger(
        hub,
        (f"cd {there} && pytest -q tests/in_the_worktree.py", 0),
        (
            f"cd {repo} && pytest -q tests/in_main.py",
            0,
        ),  # recorded at the card's commit, but run elsewhere
        ("cd /nowhere && pytest -q tests/unknown.py", 0),
    )
    async with hub.db.write() as c:
        await c.execute("UPDATE card_commits SET sha=? WHERE task_id=?", (tip, TASK))
    assert await evidence.reruns(hub.db, REVIEWER, TASK) == [
        "ran: pytest -q tests/in_the_worktree.py => 0"
    ]


async def test_the_disk_hygiene_verdict_replayed_gets_no_warning(hub, repo, tmp_path):
    """VERDICT-RERUN-FP: the reviewer stood in the main checkout and ran every check in the background, `cd`'d into a worktree at
    the card's commit. At the launch the result is unknown; the hook adds it when the command ends, dated at its start."""
    await setup(hub, repo)
    git(repo, "switch", "-qc", "work")
    tip = commit(repo, "w")
    git(repo, "switch", "-q", "main")
    there = tmp_path / "rev"
    git(repo, "worktree", "add", "-q", "--detach", str(there), "work")
    checks = (
        f"cd {there} && uv run pytest -q tests/a.py && uv run ruff check . && uv run ruff format --check . && uv run pyright"
    )  # fmt: skip
    note = (
        f"APPROVE @{tip[:8]}\nran: uv run pytest -q tests/a.py => 0\nran: uv run ruff check . => 0\n"
        "ran: uv run ruff format --check . => 0\nran: uv run pyright => 0\nran: uv run python scripts/disk_sweep.py => 0"
    )
    await ledger(hub, (checks, None), head=ELSEWHERE)
    async with hub.db.write() as c:
        await c.execute("UPDATE card_commits SET sha=? WHERE task_id=?", (tip, TASK))
    before = await evidence.fill(hub.db, REVIEWER, TASK, note)
    assert await evidence.rerun(hub.db, REVIEWER, TASK, before)  # what happened: a warning
    ended = {
        "session": "s",
        "kind": "cmd",
        "cmd": checks,
        "exit": 0,
        "at": at(20),
        "head": ELSEWHERE,
    }
    await evidence.add(hub.db, REVIEWER, [ended])
    after = await evidence.fill(hub.db, REVIEWER, TASK, note)
    assert await evidence.rerun(hub.db, REVIEWER, TASK, after) == "", after
    assert "own note, ran: uv run python scripts/disk_sweep.py => 0" in after


# REVIEW-RERUN-CHECK: `ran:` lines as reviewers typed them (audit/*/review-*.md), each beside a command that does prove it
REAL = [
    ("ran: .venv/bin/python -m pytest -q tests/public tests/console tests/messages/test_system_posts.py => 0",
     "cd /w && agent-job test -- .venv/bin/python -m pytest -q tests/public tests/console tests/messages/test_system_posts.py > ../o.out 2>&1"),
    ("ran: .venv/bin/ruff check hub tests => 0", ".venv/bin/ruff check hub tests"),
    ("ran: .venv/bin/ruff format --check hub tests => 0",
     ".venv/bin/ruff check hub tests && .venv/bin/ruff format --check hub tests"),
    ("ran: .venv/bin/pyright --pythonpath .venv/bin/python => 0",
     "agent-job test -- .venv/bin/pyright --pythonpath .venv/bin/python > ../p.out 2>&1"),
    ("ran: .venv/bin/python -m pytest -q -p no:cacheprovider tests/delivery tests/messages/test_attention.py => 0 (451 passed)",
     "agent-job test -- sh -c '.venv/bin/python -m pytest -q -p no:cacheprovider tests/delivery tests/messages/test_attention.py && .venv/bin/pyright hub'"),
    ("ran: .venv/bin/pyright hub => 0",
     "agent-job test -- sh -c '.venv/bin/python -m pytest -q tests/delivery && .venv/bin/pyright hub' > o 2>&1"),
    ("ran: bash -n mac-control/curtain/install.sh => 0", "bash -n mac-control/curtain/install.sh"),
]  # fmt: skip


@pytest.mark.parametrize(("line", "command"), REAL)
def test_a_real_review_line_matches_the_run_that_proves_it(line, command):
    [(named, _)] = [(m[1], m[2]) for m in evidence._RAN.finditer(line)]
    assert evidence.ran(command, named), named


@pytest.mark.parametrize(
    "command",
    [
        "agent-job test -- sh -c 'pytest -q tests/x; echo pytest $?'",  # the status is the echo's
        "agent-job test -- sh -c 'pytest -q tests/x || true'",
        "agent-job test -- sh -c 'pytest -q tests/x | tail -3'",
        "agent-job test -- sh -c 'pytest -q tests/x' ; echo done",  # the shell's own status is lost
        "agent-job test -- sh -c 'echo pytest -q tests/x'",
        "agent-job test -- sh -c 'true || pytest -q tests/x'",
        "agent-job test -- sh -c 'pytest -q tests/other'",
    ],
)
def test_a_shell_that_hides_or_never_ran_the_check_proves_nothing(command):
    assert not evidence.ran(command, "pytest -q tests/x")


def test_the_checks_of_one_shell_are_listed_from_the_ledger():
    got = evidence._checks_in(
        "agent-job test -- sh -c '.venv/bin/python -m pytest -q a && .venv/bin/ruff check hub'"
    )
    assert got == ["pytest -q a", "ruff check hub"]
