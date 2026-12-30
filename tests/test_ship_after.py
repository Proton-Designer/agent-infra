# ruff: noqa: F811
"""foundry/ship `check: after`: what may go live before the full check, in throwaway repos, and what happens when it is red."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from foundry.ship import low_risk
from tests.teams.test_truth import git
from tests.test_foundry import LEAD, Fake, box, golden, hub, ship, shippable  # noqa: F401

CARD = golden("ship")["card"]
TEST = "tests/test_x.py"


def approved(hub: type[Fake], sha: str, **more: Any) -> None:
    rows = [
        {"sha": s, "reviewer": "eng", "verdict": "APPROVE", "by": "eng"} | more for s in ("", sha)
    ]
    hub.api = LEAD | {f"/v1/tasks/{CARD}/reviews": {"reviews": rows}}
    hub.posts = {
        "/v1/rooms/team-kg/messages": (200, {}),
    }


def change(repo: Path, files: dict[str, str]) -> str:
    """A branch with these files on it, from main."""
    git(repo, "switch", "-qC", "quick", "main")
    for name, text in {TEST: "def test_x():\n    pass\n", **files}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
        git(repo, "add", name)
    git(repo, "commit", "-qm", "A small change")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    return sha


@pytest.fixture
def world(box, hub, tmp_path, monkeypatch):
    """A repo whose deploy writes the sha into a made-up deploy checkout, and a `uv` that only notes what it was asked."""
    repo, _ = shippable(tmp_path, monkeypatch, check=f"test ! -e {tmp_path}/red")
    (repo / "Makefile").write_text(
        f"check:\n\ttest ! -e {tmp_path}/red\nhandin:\n\ttest ! -e {tmp_path}/no-handin\n"
    )
    live = tmp_path / "deploy"
    (repo / "scripts" / "prod.sh").write_text(
        f'#!/bin/sh\n[ "$1" = deploy ] || exit 2\n[ -e {tmp_path}/no-deploy ] && exit 1\n'
        f'git -C {live} checkout -q --detach "${{2:-main}}" && git -C {live} rev-parse HEAD >> {tmp_path}/deploys\n'
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "the world")
    git(repo, "worktree", "add", "-q", "--detach", str(live), "main")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "uv").write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/uv\n[ ! -e {tmp_path}/no-tests ]\n'
    )
    (bin_ / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("AGENT_INFRA_DEPLOY", str(live))
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    return repo


def quick(repo: Path, sha: str, **more: Any) -> dict[str, Any]:
    given = {"check": "after", "tests": [TEST], "execute": True} | more
    return ship(repo, sha, **given)["output"]


def state(repo: Path) -> Path:
    return repo / ".git" / "ship-after.json"


def deploys(tmp_path: Path) -> list[str]:
    path = tmp_path / "deploys"
    return path.read_text().split() if path.exists() else []


def test_a_small_approved_change_is_live_before_the_full_check(world, hub, tmp_path):
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    approved(hub, sha)
    before = git(world, "rev-parse", "HEAD")
    dry = quick(world, sha, execute=False)
    assert dry["ok"] and dry["steps"][1] == "make handin", dry
    assert git(world, "rev-parse", "HEAD") == before and not deploys(tmp_path)
    got = quick(world, sha)
    assert got["ok"], got
    assert got["steps"][1:] == ["handin passed", "tests passed", "deploy passed", "check passed"]
    assert deploys(tmp_path) == [git(world, "rev-parse", "HEAD")] and not state(world).exists()
    assert TEST in (tmp_path / "uv").read_text()
    assert not [p for p, _ in hub.sent if p.endswith("/shipped")]


@pytest.mark.parametrize(
    "files,said",
    [
        ({"newthing/a.py": "x\n"}, "no folder that is classified"),
        ({"a.py": "x\n"}, "no folder that is classified"),
        ({"hub/newpart/a.py": "x\n"}, "no folder that is classified"),
        ({"hub/auth/a.py": "x\n"}, "under hub/auth/"),
        ({"hub/db/migrations/999_x.sql": "x\n"}, "under hub/db/"),
        ({"foundry/ship/run.py": "x\n"}, "under foundry/"),
        ({"scripts/x.sh": "x\n"}, "under scripts/"),
        ({"hub/console/trust_page.py": "x\n"}, "named after trust"),
        ({"hub/console/a.py": 'q = "DELETE FROM t"\n'}, "changes what deletes data"),
        ({"hub/console/a.py": "tmux('send-keys')\n"}, "types into panes"),
        ({"hub/console/a.py": "secretfile.read()\n"}, "handles secrets"),
        ({"hub/console/a.py": "x = 1\n" * 151}, "151 changed lines"),
    ],
)
def test_what_is_refused_stops_before_the_merge(world, hub, tmp_path, files, said):
    sha = change(world, files)
    approved(hub, sha)
    before = git(world, "rev-parse", "HEAD")
    got = quick(world, sha)
    assert not got["ok"] and said in got["line"], got
    assert git(world, "rev-parse", "HEAD") == before and not deploys(tmp_path)
    assert not state(world).exists()


DELETING = '''KEEP = 90
SHOWN = 5
SQL = "DELETE " "FROM u"


def limit():
    return KEEP


def purge(db):
    db.run("""
DELETE FROM t
WHERE age > ?
""", limit())


def by_text(db):
    db.run(SQL)


def show(x):
    return x[:SHOWN]
'''


@pytest.mark.parametrize(
    "old,new,ok",
    [
        ("x[:SHOWN]", "x[SHOWN:]", True),  # a function that has nothing to do with it
        ("SHOWN = 5", "SHOWN = 6", True),
        ("WHERE age > ?", "WHERE age < ?", False),  # flush left in the SQL
        ("KEEP = 90", "KEEP = 0", False),  # a constant, reached through a helper
        ("return KEEP", "return 0", False),
        ("db.run(SQL)", "db.run(SQL + x)", False),  # the text is elsewhere
        ('"DELETE " "FROM u"', '"DELETE " "FROM v"', False),  # in two pieces
        ("return x[:SHOWN]", 'return x.run("DELETE FROM v")', False),
        ("SHOWN = 5", "SHOWN = 5\nKEEP = 0", False),  # set a second time
        ("return x[:SHOWN]", "return x[:SHOWN", False),  # not Python any more
    ],
)
def test_a_delete_counts_with_what_it_depends_on_not_with_its_whole_file(world, hub, old, new, ok):
    assert DELETING.count(old) == 1
    git(world, "switch", "-q", "main")
    (world / "hub/console").mkdir(parents=True, exist_ok=True)
    (world / "hub/console/a.py").write_text(DELETING)
    git(world, "add", "hub/console/a.py")
    git(world, "commit", "-qm", "a file that deletes")
    sha = change(world, {"hub/console/a.py": DELETING.replace(old, new)})
    got = low_risk.refused_change(str(world), sha, [TEST])
    assert got == ("" if ok else "hub/console/a.py changes what deletes data")


def test_tests_do_not_count_as_lines_and_must_be_named_and_there(world, hub):
    sha = change(world, {"hub/console/a.py": "x = 1\n" * 150, "tests/test_big.py": "y = 1\n" * 500})
    approved(hub, sha)
    assert quick(world, sha, execute=False)["ok"]
    for tests, said in (
        ([], "name the tests"),
        (["-p"], "not a test file"),
        (["tests/../x.py"], "not a test file"),
        (["tests/test_missing.py"], "there is no"),
    ):
        got = quick(world, sha, tests=tests, execute=False)
        assert not got["ok"] and said in got["line"], got


@pytest.mark.parametrize(
    "rows,said",
    [
        ([], "nobody was asked"),
        ([("", None)], "has not approved"),
        ([("", "CHANGES")], "has not approved"),
        ([("", "APPROVE"), ("0" * 40, "APPROVE")], "no APPROVE for"),
    ],
)
def test_no_approval_of_this_commit_no_quick_release(world, hub, rows, said):
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    reviews = [{"sha": s, "reviewer": "eng", "verdict": v} for s, v in rows]
    hub.api = LEAD | {f"/v1/tasks/{CARD}/reviews": {"reviews": reviews}}
    got = quick(world, sha)
    assert not got["ok"] and said in got["line"], got
    hub.api = LEAD  # an older hub: no answer is no approval
    assert "did not say" in quick(world, sha)["line"]


@pytest.mark.parametrize(
    "flag,said", [("no-handin", "handin failed"), ("no-tests", "tests failed")]
)
def test_a_failing_handin_or_test_stops_before_the_deploy(world, hub, tmp_path, flag, said):
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    approved(hub, sha)
    (tmp_path / flag).touch()
    got = quick(world, sha)
    assert not got["ok"] and said in got["line"] and "NOT deployed" in got["line"], got
    assert not deploys(tmp_path) and not state(world).exists()


def test_a_red_full_check_puts_the_previous_sha_back_and_holds_the_next(world, hub, tmp_path):
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    approved(hub, sha)
    before = git(tmp_path / "deploy", "rev-parse", "HEAD")
    (tmp_path / "red").touch()
    got = quick(world, sha)
    merged = git(world, "rev-parse", "HEAD")  # main keeps the merge
    assert not got["ok"] and "FULL CHECK RED" in got["line"], got
    assert f"rolled back: {before[:12]} is live again" in got["line"] and before in got["line"]
    assert deploys(tmp_path) == [merged, before]
    assert git(tmp_path / "deploy", "rev-parse", "HEAD") == before
    assert any(p == "/v1/rooms/team-kg/messages" for p, _ in hub.sent), hub.sent
    assert json.loads(state(world).read_text())["red"]

    second = change(world, {"hub/console/b.py": "y = 1\n"})
    approved(hub, second)
    held = quick(world, second)
    assert not held["ok"] and "failed" in held["line"] and git(world, "rev-parse", "HEAD") == merged
    # the repair goes the usual way, and its green check ends the hold
    (tmp_path / "red").unlink()
    assert ship(world, second, execute=True)["ok"]
    assert not state(world).exists()


def test_no_rollback_over_a_newer_release(world, hub, tmp_path):
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    approved(hub, sha)
    live = tmp_path / "deploy"
    newer = git(world, "rev-parse", "HEAD")
    # the check itself finds that something else went live meanwhile
    (world / "Makefile").write_text(
        f"check:\n\tgit -C {live} checkout -q --detach {newer} && false\nhandin:\n\ttrue\n"
    )
    git(world, "commit", "-qam", "red, and something else goes live")
    git(live, "checkout", "-q", "--detach", git(world, "rev-parse", "HEAD"))  # main is all live
    newer_live = newer
    got = quick(world, sha)
    assert "NOT rolled back" in got["line"] and len(deploys(tmp_path)) == 1, got
    assert git(live, "rev-parse", "HEAD") == newer_live


def test_one_quick_release_at_a_time(world, hub, tmp_path):
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    approved(hub, sha)
    state(world).write_text(json.dumps({"head": "a" * 40, "card": CARD, "pid": os.getpid()}))
    for after in ("after", "before"):  # a running one holds every ship
        got = ship(world, sha, execute=True, check=after, tests=[TEST])["output"]
        assert not got["ok"] and "still running" in got["line"], got
    state(world).write_text(json.dumps({"head": "a" * 40, "card": CARD, "pid": 999_999_999}))
    assert "never finished" in quick(world, sha)["line"]
    assert not deploys(tmp_path)


def test_every_never_path_is_refused_even_if_its_folder_were_allowed():
    for never in low_risk.NEVER:
        assert low_risk.refused_path(never + ("x.py" if never.endswith("/") else "")), never


def test_main_must_be_what_is_live_or_more_than_the_judged_change_would_go_out(
    world, hub, tmp_path
):
    (world / "hub" / "auth").mkdir(parents=True)
    (world / "hub" / "auth" / "a.py").write_text("x = 1\n")
    git(world, "add", "hub/auth/a.py")
    git(world, "commit", "-qm", "on main, never deployed")
    sha = change(world, {"hub/console/a.py": "x = 1\n"})
    approved(hub, sha)
    before = git(world, "rev-parse", "HEAD")
    for execute in (False, True):
        got = quick(world, sha, execute=execute)
        assert not got["ok"] and "more than this change would go out" in got["line"], got
    assert git(world, "rev-parse", "HEAD") == before and not deploys(tmp_path)
    assert not state(world).exists()
