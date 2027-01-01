# ruff: noqa: F811
"""`ship` and the turn: it is taken and given back by itself, also when the ship fails half way."""

from __future__ import annotations

import shutil

from foundry.ship import low_risk  # noqa: F401  the ship folder is importable the way the tests of ship use it
from tests.foundry.test_turn import turn
from tests.test_foundry import box, hub, ship  # noqa: F401
from tests.test_ship_after import approved, change, deploys, git, quick, world  # noqa: F401

FILE = "hub/console/a.py"


def test_a_ship_waits_in_line_while_another_holds_and_merges_nothing(
    world, hub, tmp_path, monkeypatch
):
    sha = change(world, {FILE: "x = 1\n"})
    approved(hub, sha)
    before = git(world, "rev-parse", "HEAD")
    turn.take(
        str(world), "other-lead", "01ARZ3NDEKTSV4RRFFQ69G5FAV", "b" * 40, "hold", "full check"
    )
    dry = quick(world, sha, execute=False)
    assert dry["ok"] and "other-lead is holding (full check)" in dry["steps"][0], dry
    got = quick(world, sha)
    assert not got["ok"] and got["line"].startswith("in line, place 1: other-lead"), got
    assert git(world, "rev-parse", "HEAD") == before and not deploys(tmp_path)
    got = quick(world, sha, take_over="other-lead left for the night")
    assert got["ok"], got
    assert turn.peek(str(world))["holder"] is None


def test_a_ship_that_fails_half_way_gives_the_turn_back(world, hub, tmp_path):
    sha = change(world, {FILE: "x = 1\n"})
    approved(hub, sha)
    (tmp_path / "no-deploy").touch()
    got = quick(world, sha)
    assert not got["ok"] and "deploy FAILED" in got["line"], got
    assert turn.peek(str(world)) == {"holder": None, "line": []}


def test_a_ship_refused_before_the_merge_leaves_the_leads_hold(world, hub, tmp_path, monkeypatch):
    sha = change(world, {"hub/auth/a.py": "x = 1\n"})
    approved(hub, sha)
    monkeypatch.setenv("AGENT_TEAM_AGENT", "kg-lead")
    turn.take(str(world), "kg-lead", "01ARZ3NDEKTSV4RRFFQ69G5FAV", sha, "hold", "full check")
    got = quick(world, sha)
    assert not got["ok"] and "under hub/auth/" in got["line"], got
    assert turn.peek(str(world))["holder"]["kind"] == "hold"


def test_a_turn_that_cannot_be_written_does_not_change_what_the_ship_says(
    world, hub, tmp_path, monkeypatch
):
    sha = change(world, {FILE: "x = 1\n"})
    approved(hub, sha)

    # the ship runs in its own process: break `done` there, through the script the runner starts
    import foundry

    scripts = tmp_path / "scripts"
    shutil.copytree(
        foundry.scripts_dir() / "ship",
        scripts / "ship",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    with (scripts / "ship" / "turn.py").open("a") as f:
        f.write(
            "\n\ndef done(repo, got, restore=False):\n    raise OSError(28, 'No space left on device')\n"
        )
    monkeypatch.setenv("FOUNDRY_SCRIPTS", str(scripts))
    got = quick(world, sha)
    assert got["ok"] and "not handed back cleanly (OSError)" in got["steps"][-1], got
    assert turn.peek(str(world))["holder"] is None  # its lock went with the process
