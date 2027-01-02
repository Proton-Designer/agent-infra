"""Item 44: a started card gets its own worktree and branch; it goes when the card is complete, never with work that would be lost."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.teams import card_folders as hub_side
from hub.teams import pipeline
from hub_teams import card_folders
from tests.mcp.conftest import open_env
from tests.teams.test_teams_mcp import OWNER, call, setup

CARD = "01MBCARDFOLDERTEST00000001"


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(folder), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(name, "t")
    for name in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "t@example.invalid")
    home = tmp_path / "shed"
    home.mkdir()
    git(home, "init", "-q", "-b", "main")
    (home / "a.txt").write_text("one\n")
    (home / ".gitignore").write_text("*.db\n__pycache__/\n")
    git(home, "add", "a.txt", ".gitignore")
    git(home, "commit", "-qm", "first")
    return home


def commit(folder: Path, name: str) -> None:
    (folder / name).write_text(name)
    git(folder, "add", name)
    git(folder, "commit", "-qm", name)


def test_made_looked_at_and_removed_when_nothing_would_be_lost(repo):
    made = card_folders.make(repo, CARD)
    path = Path(made["path"])
    assert path.parent == repo.parent / "shed-wt" and (path / "a.txt").exists()
    assert made["branch"] == f"card/{CARD[-card_folders.TAIL :].lower()}"
    assert card_folders.make(repo, CARD)["path"] == made["path"]  # asked again: the same one
    (path / "a.txt").write_text("two\n")
    (path / "new.txt").write_text("n")
    seen = card_folders.look(repo, CARD, made["base"])
    assert seen["files"] == ["M a.txt", "? new.txt"] and seen["more"] == 0
    git(path, "checkout", "-q", "--", "a.txt")
    (path / "new.txt").unlink()
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "x.pyc").write_text("x")  # made again by itself: no reason to stay
    assert card_folders.drop(repo, CARD) == {
        "path": made["path"], "branch": made["branch"], "gone": True, "kept": "",
    }  # fmt: skip
    assert not path.exists() and made["branch"] not in git(repo, "branch", "--list")


@pytest.mark.parametrize(
    ("leave", "said"),
    [
        (lambda p: (p / "a.txt").write_text("changed"), "unsaved changes: a.txt"),
        (lambda p: (p / "draft.txt").write_text("new"), "unsaved changes: draft.txt"),
        (lambda p: (p / "notes.db").write_text("data"), "files git ignores: notes.db"),
        (lambda p: commit(p, "b.txt"), "1 commits neither pushed nor merged"),
        (
            lambda p: (git(p, "checkout", "-q", "--detach"), commit(p, "c.txt")),
            "1 commits neither pushed nor merged",
        ),
    ],
    ids=["edited", "untracked", "ignored", "committed", "detached"],
)
def test_a_folder_with_anything_to_lose_stays_and_says_what(repo, leave, said):
    path = Path(card_folders.make(repo, CARD)["path"])
    leave(path)
    got = card_folders.drop(repo, CARD)
    assert got["kept"].startswith(said) and "gone" not in got and path.is_dir()


def test_merged_work_is_safe_and_the_folder_goes(repo):
    made = card_folders.make(repo, CARD)
    commit(Path(made["path"]), "b.txt")
    git(repo, "merge", "-q", "--no-edit", made["branch"])
    assert card_folders.drop(repo, CARD)["gone"] is True


def test_what_the_hub_names_is_only_ever_a_card(repo, tmp_path):
    for bad in ("../../etc", "a b c d e f g", "", "x" * 80, "--force-remove"):
        with pytest.raises(card_folders.GitFailed):
            card_folders.names(repo, bad if bad != "--force-remove" else "--force -x")
    got = card_folders.carry_out(tmp_path / "not-a-repo", {"make": [{"card": CARD}]})
    assert got[0][0] == CARD and got[0][1]["error"]


async def test_orders_follow_the_card_and_the_card_shows_what_the_host_saw(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_side, "NAMED", ())
    async with open_env(tmp_path) as env:
        await setup(env)
        db, state = env.app.state.db, env.app.state
        added, err = await call(env, "kg2-lead-1", "add_pipeline_task", team="kg2", title="Paint",
                                details="d", assignee="kg2-engineer-1")  # fmt: skip
        assert not err
        card = added["id"]
        await call(env, "kg2-engineer-1", "move_task", task_id=card, stage="in_progress")
        now = datetime.now(UTC)
        assert await hub_side.orders(db, "kg2", "mini", now) == {}  # off
        hub_side.NAMED = (card,)  # one card, to try it
        assert await hub_side.orders(db, "kg2", "mini", now) == {"make": [{"card": card}]}
        await hub_side.report(db, state, OWNER, "kg2", card, "mini", {"error": "no git"}, now)
        assert await hub_side.orders(db, "kg2", "mini", now + timedelta(minutes=2)) == {}
        assert "make" in await hub_side.orders(db, "kg2", "mini", now + timedelta(minutes=11))

        async def seen(at: datetime, **got) -> None:
            await hub_side.report(db, state, OWNER, "kg2", card, "mini", got, at)

        async def told() -> int:
            row = await db.fetchone(
                "SELECT COUNT(*) AS n FROM messages WHERE json_extract(data,'$.kind')='card_folder'"
            )
            return row["n"]

        await seen(now, path="/x/shed-wt/card-1", branch="card/1", base="abcdef1234", files=[])
        await seen(
            now, path="/x/shed-wt/card-1", branch="card/1", base="abcdef1234", files=["M a.txt"]
        )
        assert await told() == 1
        assert await hub_side.orders(db, "kg2", "mini", now) == {}  # looked at a moment ago
        later = now + timedelta(minutes=2)
        assert (await hub_side.orders(db, "kg2", "mini", later))["look"] == [
            {"card": card, "base": "abcdef1234"}
        ]
        assert await hub_side.orders(db, "kg2", "otherhost", later) == {}
        got = await pipeline.get_task(db, OWNER, card)
        assert got["folder"]["files"] == ["M a.txt"] and "base" not in got["folder"]
        async with db.write() as c:
            await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (card,))
        hub_side.NAMED = ()  # switched off: what exists is still cleared away
        assert await hub_side.orders(db, "kg2", "mini", later) == {"drop": [{"card": card}]}
        await seen(later, path="/x/shed-wt/card-1", branch="card/1", kept="unsaved changes: a.txt")
        assert (await pipeline.get_task(db, OWNER, card))["folder"]["kept"].startswith("unsaved")
        await seen(later, path="/x/shed-wt/card-1", branch="card/1", gone=True, kept="")
        assert await hub_side.orders(db, "kg2", "mini", later + timedelta(minutes=5)) == {}


def test_the_commits_link_points_only_at_what_is_on_github(repo):
    made = card_folders.make(repo, CARD)
    path, branch, base = Path(made["path"]), made["branch"], made["base"]
    assert card_folders.look(repo, CARD, base)["commits"] == 0
    commit(path, "b.txt")
    seen = card_folders.look(repo, CARD, base)
    assert (seen["commits"], seen["url"]) == (1, "")  # no origin
    git(repo, "remote", "add", "origin", "git@github.com:acme/shed.git")
    assert card_folders.look(repo, CARD, base)["url"] == ""  # never pushed
    git(repo, "update-ref", f"refs/remotes/origin/{branch}", base)  # pushed before its first commit
    assert card_folders.look(repo, CARD, base)["url"] == ""
    pushed = git(path, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", f"refs/remotes/origin/{branch}", pushed)
    commit(path, "c.txt")
    seen = card_folders.look(repo, CARD, base)
    assert seen["url"] == f"https://github.com/acme/shed/compare/{base}...{pushed}"
    assert (seen["commits"], seen["unpushed"]) == (2, 1)
    git(repo, "remote", "set-url", "origin", "https://someone:k3y@github.com/acme/shed.git")
    assert card_folders.look(repo, CARD, base)["url"] == ""  # what is in it is never passed on
