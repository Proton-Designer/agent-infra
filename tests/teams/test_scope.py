# ruff: noqa: F811
"""Item 42, by itself: a card in review is held against what it asked for, over a real throwaway git repository. Its lead sees what
was found; nobody else does, nothing is refused and nobody is told."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub.auth.deps import AuthContext
from hub.teams import pipeline, scope
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive import work
from tests.teams.test_truth import card, commit, git, merge, repo, setup, state_of  # noqa: F401

OFF: Any = SimpleNamespace(
    scope_reader="off", scope_spec_folders=[], sorter_accounts=["/x"], sorter_claude="claude"
)


async def ask(hub, task: str, text: str) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET body=? WHERE id=?", (text, task))


async def in_review(hub, team, repo: Path, *, may: str, files: tuple[str, ...]) -> str:
    task = await card(hub, team, "Fix the clock", "in_progress")
    await ask(hub, task, f"Fix the clock\n\nmay_touch: {may}")
    for name in files:
        await work(team, repo, "engineer-1-clock", name, task)
    await to_review(hub, task)
    return task


async def to_review(hub, task: str) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (task,))


async def seen(team, who: str, task: str) -> tuple[Any, Any]:
    """(on the card, in the list)"""
    name = {"lead": "kg2-lead-1", "e1": "kg2-engineer-1", "e2": "kg2-engineer-2"}.get(who, "ayman")
    tier = "owner" if who == "owner" else "local"
    ctx = AuthContext(name, "claude_code", tier, "permanent", None, frozenset({"hub:read"}), "t")
    one = await pipeline.get_task(team.hub.db, ctx, task)
    many = await pipeline.list_pipeline(team.hub.db, ctx, "kg2")
    row = next(t for t in many["stages"]["review"] if t["id"] == task)
    return one.get("scope"), row.get("scope")


async def test_the_lead_sees_it_and_nobody_else_and_nothing_else_happens(hub, repo):
    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt", "bell.txt"))
    before = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    assert await scope.sweep(hub.db, OFF) == 1 and await scope.sweep(hub.db, OFF) == 0  # once
    on_card, in_list = await seen(team, "lead", task)
    assert [(f["kind"], f["file"]) for f in on_card["found"]] == [("outside", "bell.txt")]
    assert (
        "1 to look at" in on_card["text"]
        and in_list["text"].startswith("1 to look at")
        and "outside bell.txt" in in_list["text"]
    )
    assert on_card["trust"] == in_list["trust"] == "untrusted_peer_content"  # a model's words: data
    for who in ("e1", "e2", "owner"):
        assert await seen(team, who, task) == (None, None), who
    after = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    assert before["n"] == after["n"] and await state_of(hub, task) == "review"

    await work(team, repo, "engineer-1-clock", "hand.txt", task)  # a new commit: looked at again
    assert await scope.sweep(hub.db, OFF) == 1
    got = (await seen(team, "lead", task))[0]["found"]
    assert (
        len(got) == 1 and "bell.txt, hand.txt" in got[0]["what"]
    )  # one thing to look at, not one per file
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (task,))
    await scope.sweep(hub.db, OFF)
    assert await scope.of(hub.db, [task]) == {}


async def test_what_came_in_with_another_card_is_not_held_against_this_one(hub, repo):
    team = await setup(hub, repo)
    other = await card(hub, team, "The bell", "in_progress")
    await work(team, repo, "engineer-2-bell", "bell.txt", other)
    task = await card(hub, team, "Fix the clock", "in_progress")
    await ask(hub, task, "Fix the clock\n\nmay_touch: clock.txt")
    await work(team, repo, "engineer-1-clock", "clock.txt", task)
    git(repo, "switch", "-q", "engineer-1-clock")
    git(repo, "merge", "-q", "--no-edit", "engineer-2-bell")
    git(repo, "switch", "-q", "main")
    await work(team, repo, "engineer-1-clock", "clock2.txt", task)
    await to_review(hub, task)
    await scope.sweep(hub.db, OFF)
    got = (await seen(team, "lead", task))[0]["found"]
    assert [f["file"] for f in got] == ["clock2.txt"]


async def test_what_cannot_be_read_is_quietly_not_checked(hub, repo, monkeypatch):
    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))

    async def says(why: str) -> None:
        async with hub.db.write() as c:
            await c.execute("DELETE FROM hub_state WHERE key LIKE 'scope_check:%'")
        await scope.sweep(hub.db, OFF)
        on_card, in_list = await seen(team, "lead", task)
        assert why in on_card["text"] and "not checked" in on_card["text"] and in_list is None

    async with hub.db.write() as c:
        await c.execute("UPDATE card_branches SET worked_tip=?", ("a" * 40,))
    await says("not in the repository")
    async with hub.db.write() as c:
        await c.execute("UPDATE card_branches SET repo='/nowhere'")
    await says("not one the hub reads")

    async def broken(*a: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(scope, "change", broken)
    await says("the check itself failed")
    assert await state_of(hub, task) == "review"


async def test_what_is_on_main_already_is_not_checked(hub, repo):
    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    merge(repo, "engineer-1-clock", "Merge the clock")
    await scope.sweep(hub.db, OFF)
    assert "on the main branch already" in (await seen(team, "lead", task))[0]["text"]


async def outside(hub, team, task: str) -> str:
    await scope.sweep(hub.db, OFF)
    return (await seen(team, "lead", task))[0]["text"]


async def test_a_branch_cut_from_a_release_is_charged_with_its_own_files_only(hub, repo):
    team = await setup(hub, repo)
    git(repo, "switch", "-qc", "h2-release9")
    commit(repo, "theirs.txt")  # in the release already, and no card named in it
    git(repo, "switch", "-qc", "engineer-1-clock")
    git(repo, "switch", "-q", "main")
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    git(
        repo, "switch", "-qc", "h2-release10", "h2-release9"
    )  # a later release that has this card already
    merge(repo, "engineer-1-clock", "Merge the clock")
    git(repo, "switch", "-q", "main")
    assert (await outside(hub, team, task)).endswith("nothing found")


async def test_work_merged_into_the_release_it_was_cut_from_is_still_charged_with_its_own_files(hub, repo):  # fmt: skip
    team = await setup(hub, repo)
    git(repo, "switch", "-qc", "h2-release9")
    commit(repo, "theirs.txt")
    git(repo, "switch", "-qc", "engineer-1-clock")
    git(repo, "switch", "-q", "main")
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    git(repo, "switch", "-q", "h2-release9")
    merge(repo, "engineer-1-clock", "Merge the clock")
    git(repo, "switch", "-qc", "engineer-2-bell")
    commit(repo, "bell.txt")
    git(repo, "switch", "-q", "h2-release9")
    merge(repo, "engineer-2-bell", "Merge the bell")  # and the release went on
    git(repo, "switch", "-q", "main")
    assert (await outside(hub, team, task)).endswith("nothing found")


async def test_work_that_sits_on_a_release_s_own_line_is_not_called_merged_to_main(hub, repo):
    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    git(repo, "switch", "-qc", "h2-release9", "engineer-1-clock")
    git(repo, "switch", "-qc", "engineer-2-bell")
    commit(repo, "bell.txt")
    git(repo, "switch", "-q", "h2-release9")
    merge(repo, "engineer-2-bell", "Merge the bell")
    git(repo, "switch", "-q", "main")
    assert (await outside(hub, team, task)).endswith("nothing found")


async def test_a_main_that_lags_behind_origin_is_not_the_cut_point(hub, repo):
    team = await setup(hub, repo)
    git(repo, "switch", "-qc", "ahead")
    commit(repo, "theirs.txt")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "engineer-1-clock")
    git(repo, "switch", "-q", "main")
    git(repo, "branch", "-qD", "ahead")
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    assert (await outside(hub, team, task)).endswith("nothing found")


async def test_a_card_read_by_the_old_rule_is_read_once_more(hub, repo):
    team = await setup(hub, repo)
    await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    assert await scope.sweep(hub.db, OFF) == 1
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE hub_state SET value=json_remove(value, '$.rule') WHERE key LIKE 'scope_check:%'"
        )
    assert await scope.sweep(hub.db, OFF) == 1 and await scope.sweep(hub.db, OFF) == 0


async def test_when_no_cut_point_can_be_told_nothing_is_said(hub, repo):
    team = await setup(hub, repo)
    git(repo, "switch", "-q", "--orphan", "engineer-1-clock")
    commit(repo, "alone.txt")
    git(repo, "switch", "-q", "main")
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    assert await scope.sweep(hub.db, OFF) == 1 and await scope.sweep(hub.db, OFF) == 0
    assert await seen(team, "lead", task) == (None, None)


def fake_claude(tmp_path: Path, answer: str) -> tuple[str, Path]:
    """Stands in for the Claude CLI: notes how it was called and gives one answer."""
    exe, called = tmp_path / "claude", tmp_path / "called"
    exe.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {called}\ncat > {called}.in\ncat <<'X'\n{answer}\nX\n")  # fmt: skip
    os.chmod(exe, exe.stat().st_mode | stat.S_IXUSR)
    return str(exe), called


ANSWER = (
    '{"type":"result","subtype":"success","is_error":false,"usage":{"input_tokens":900,"output_tokens":40},"structured_output":'
    '{"answers":[{"kind":"not_asked","file":"clock.txt","line":"clock.txt","what":"It also rings."},'
    '{"kind":"removed","file":"clock.txt","line":"never in the diff","what":"Made up."}]}}'
)


@pytest.mark.parametrize(
    "switch,writer,model",
    [("off", "sonnet", ""), ("on", "sonnet", "opus"), ("on", "opus", "sonnet")],  # fmt: skip
)
async def test_another_model_reads_it_only_when_switched_on(hub, repo, tmp_path, switch, writer, model):  # fmt: skip
    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt",))
    async with hub.db.write() as c:
        await c.execute("UPDATE team_members SET model=?", (writer,))
    exe, called = fake_claude(tmp_path, ANSWER)
    settings: Any = SimpleNamespace(scope_reader=switch, scope_spec_folders=[], sorter_accounts=[str(tmp_path)], sorter_claude=exe)  # fmt: skip
    await scope.sweep(hub.db, settings)
    got = (await seen(team, "lead", task))[0]
    if not model:
        assert not called.exists() and got["found"] == [] and got["read_by"] == "rules"
        return
    assert f"--model {model}" in called.read_text() and got["read_by"] == model
    assert [(f["kind"], f["what"]) for f in got["found"]] == [("not_asked", "It also rings.")]


async def test_a_second_model_that_does_not_answer_leaves_the_rules(hub, repo, tmp_path):
    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt", "bell.txt"))
    exe, _ = fake_claude(tmp_path, "not json")
    settings: Any = SimpleNamespace(scope_reader="on", scope_spec_folders=[], sorter_accounts=[str(tmp_path)], sorter_claude=exe)  # fmt: skip
    await scope.sweep(hub.db, settings)
    got = (await seen(team, "lead", task))[0]
    assert got["read_by"] == "rules" and "did not answer" in got["note"] and len(got["found"]) == 1


def test_a_renamed_file_is_not_a_deleted_one():
    said = "M\0a.py\0R100\0tests/old.py\0tests/new.py\0D\0tests/gone.py\0"
    assert scope._changed(said) == [("M", "a.py"), ("R", "tests/new.py"), ("D", "tests/gone.py")]


async def test_a_spec_is_read_only_where_specs_may_be(hub, repo, tmp_path):
    """Whoever writes a card names the path: it must not carry a file out of its folder."""
    away = tmp_path / "away"
    away.mkdir()
    (away / "secret.md").write_text("may_touch: bell.txt")
    (repo / "spec.md").write_text("may_touch: clock.txt")
    (repo / "link.md").symlink_to(away / "secret.md")
    (repo / "up.md").symlink_to(repo / "spec.md")
    here = [str(repo)]
    for path, folders, read in (
        (repo / "spec.md", here, "clock.txt"),
        (repo / "up.md", here, "clock.txt"),  # a link that stays inside
        (away / "secret.md", here, ""),
        (repo / "link.md", here, ""),  # a link that leads outside
        (repo / ".." / "away" / "secret.md", here, ""),
        (repo / "gone.md", here, ""),
        (away / "secret.md", [*here, str(away)], "bell.txt"),  # a folder from the setting
        (away / "secret.md", [*here, ""], ""),
    ):
        text, said = await scope.task_of(f"Fix the clock\n\nSpec: {path}", folders)
        if read:
            assert read in text and not said, path
        else:
            assert "bell" not in text and "spec not read" in said, path

    team = await setup(hub, repo)
    task = await in_review(hub, team, repo, may="clock.txt", files=("clock.txt", "bell.txt"))
    await ask(hub, task, f"Fix the clock\n\nmay_touch: clock.txt\nSpec: {away / 'secret.md'}")
    await scope.sweep(hub.db, OFF)
    got = (await seen(team, "lead", task))[0]
    assert "spec not read" in got["note"] and [f["file"] for f in got["found"]] == ["bell.txt"]
