# ruff: noqa: F811
"""SHIP-BETWEEN: small changes stay live without a full check when their ship ends or the Mini restarts. Then the lead is told, once."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hub_teams import small_ones
from tests.hub_teams.test_adopted import E1, LEAD, Rig, rig  # noqa: F401


def note(folder: Path, at: float, **more) -> None:
    small = [{"card": "C1", "head": "b" * 40, "tests": [], "at": at, "by": E1}]
    folder.mkdir(exist_ok=True)
    (folder / small_ones.NOTE).write_text(json.dumps({"before": "a" * 40, "small": small, "heads": ["b" * 40]} | more))  # fmt: skip


def told(rig: Rig) -> list:
    return [d for d in rig.hub.dms if "small changes" in d[1].lower()]


@pytest.fixture
def team(rig: Rig) -> Rig:
    assert rig.run().ok
    return rig


def look(rig: Rig, after: float = small_ones.EVERY_S) -> list:
    rig.now += after
    rig.sup.tick()
    return told(rig)


def test_an_open_note_past_the_limit_is_told_to_the_lead_once(team: Rig):
    note(team.home / ".git", team.now)
    assert look(team) == [] and look(team, small_ones.LATE_S - 2 * small_ones.EVERY_S) == []
    (said,) = look(team)
    assert said[0] == LEAD and "C1" in said[1]
    team.sup._small_ones_asked = float("-inf")  # a restart does not say it again  # noqa: SLF001
    assert len(look(team)) == 1
    note(team.home / ".git", team.now)  # another set, later: news again
    assert len(look(team, small_ones.LATE_S + 1)) == 2


def test_a_later_one_does_not_push_the_alarm_for_the_oldest_out(team: Rig):
    old = team.now
    first = {"card": "C1", "head": "b" * 40, "tests": [], "at": old, "by": E1}
    later = first | {"card": "C2", "head": "c" * 40, "at": old + 3000}
    note(team.home / ".git", old, small=[first, later], heads=["b" * 40, "c" * 40])
    assert look(team, small_ones.LATE_S - small_ones.EVERY_S) == []
    (said,) = look(team, small_ones.EVERY_S + 1)
    assert "C1, C2" in said[1] and "agent-job status" in said[1]


@pytest.mark.parametrize("more", [{"red": True, "told": True}, {"small": []}, {"small": None}])
def test_nothing_is_said_when_they_were_taken_back_or_there_are_none(team: Rig, more):
    note(team.home / ".git", team.now, **more)
    assert look(team, small_ones.LATE_S + 1) == []


def test_a_red_one_whose_ship_ended_before_the_team_was_told_is_told_once(team: Rig):
    note(team.home / ".git", team.now, red=True, red_at=team.now)
    assert look(team) == []  # it may still be taking them back
    (said,) = look(team, small_ones.BACK_S)
    assert said[0] == LEAD and "RED" in said[1] and "a" * 12 in said[1]
    assert len(look(team, small_ones.LATE_S)) == 1


def test_an_open_one_that_was_told_and_then_turns_red_is_told_again(team: Rig):
    at = team.now
    note(team.home / ".git", at)
    assert len(look(team, small_ones.LATE_S + 1)) == 1
    note(team.home / ".git", at, red=True, red_at=team.now)
    assert len(look(team, small_ones.BACK_S + 1)) == 2


def test_a_hub_that_is_away_is_told_later(team: Rig, monkeypatch):
    note(team.home / ".git", team.now)

    def away(*a, **k):
        raise OSError("no hub")

    with monkeypatch.context() as m:
        m.setattr(team.hub, "send_dm", away)
        assert look(team, small_ones.LATE_S + 1) == []
    assert len(look(team)) == 1


def test_all_worktrees_of_a_repository_share_one_git_folder(tmp_path: Path):
    main, tree = tmp_path / "main" / ".git", tmp_path / "tree"
    (main / "worktrees" / "tree").mkdir(parents=True)
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {main}/worktrees/tree\n")
    assert small_ones.git_folder(tree) == small_ones.git_folder(tmp_path / "main") == main
    assert small_ones.git_folder(tmp_path) is None
