# ruff: noqa: F811
"""PIPELINE-TRUTH phase A over real throwaway git repositories: cards follow merges and deploys, work no card names is listed,
loose branches count as untracked, quiet cards go stale and can be closed or parked, and the digest says so in one line."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.delivery import digest
from hub.teams import discipline, truth
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import make_team

E1 = "kg2-engineer-1"


def git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
           "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(repo)}  # fmt: skip
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def commit(repo: Path, name: str, message: str | None = None) -> str:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-qm", message or name)
    return git(repo, "rev-parse", "HEAD")


def merge(repo: Path, branch: str, message: str) -> str:
    git(repo, "merge", "-q", "--no-ff", branch, "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-qb", "main")
    commit(r, "first", "first\n\ncard: none (seed)")
    monkeypatch.setattr(truth, "ON", True)
    monkeypatch.setattr(truth, "EXTRA_REPOS", ())
    monkeypatch.setattr(truth, "DEPLOY_DIR", None)
    return r


async def setup(hub, repo: Path):
    team = await make_team(hub)
    monkeypatched = str(repo)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE teams SET status='running', home_dir=? WHERE id='kg2'", (monkeypatched,)
        )
    truth.ON = True  # creating the app reads the flag
    async with hub.db.write() as c:  # these tests list what they commit: no history to hide
        await truth._put(c, truth.SINCE_KEY, {"": "2000-01-01T00:00:00Z"})
    return team


async def card(hub, team, title: str, stage: str, note: str = "") -> str:
    r = await team.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": title, "assignee": E1}
    )
    assert r.status_code < 300, r.text
    task = r.json()["id"]
    for to in ("in_progress", "review"):
        if stage == "backlog":
            break
        r = await team.call(
            "e1",
            "PUT",
            f"/v1/tasks/{task}/stage",
            json={"stage": to, "note": note if to == "review" else None},
        )
        assert r.status_code < 300, r.text
        if to == stage:
            break
    return task


async def state_of(hub, task: str) -> str:
    return (await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (task,)))["state"]


def branch_with(repo: Path, branch: str, *files: str) -> str:
    git(repo, "switch", "-qc", branch)
    tip = ""
    for f in files:
        tip = commit(repo, f)
    git(repo, "switch", "-q", "main")
    return tip


async def test_a_handed_in_card_follows_its_commit_to_main_and_the_deploy(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    tip = branch_with(repo, "engineer-1-x", "x")
    task = await card(hub, team, "Build X", "review", f"engineer-1-x @{tip[:10]}")
    snap = await truth.sweep(hub.db, None)
    assert snap["moved"] == [] and await state_of(hub, task) == "review"
    deploy = tmp_path / "deploy"
    git(tmp_path, "clone", "-q", str(repo), str(deploy))
    monkeypatch.setattr(truth, "DEPLOY_DIR", deploy)
    await truth.sweep(hub.db, None)  # the deployed checkout as it is before the work
    merge(repo, "engineer-1-x", "Merge X")
    await truth.sweep(hub.db, None)
    commit(repo, "later", "later\n\ncard: none (x)")
    await truth.sweep(hub.db, None)  # main moved on: "merged" is not said twice
    notes = await hub.db.fetchall(
        "SELECT 1 FROM messages WHERE sender_id='system' AND json_extract(data,'$.note') LIKE 'merged %'"
    )
    assert len(notes) == 1 and await state_of(hub, task) == "review"
    git(deploy, "pull", "-q")
    snap = await truth.sweep(hub.db, None)
    assert snap["moved"] == [task] and await state_of(hub, task) == "completed"


async def test_quoting_work_that_is_already_there_moves_nothing(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    tip = branch_with(repo, "engineer-2-y", "y")
    merge(repo, "engineer-2-y", "Merge Y")
    deploy = tmp_path / "deploy"
    git(tmp_path, "clone", "-q", str(repo), str(deploy))
    monkeypatch.setattr(truth, "DEPLOY_DIR", deploy)
    note = f"CHANGES on engineer-2-y @{tip[:10]}, my fix is not written yet"
    first = await card(hub, team, "Fix what Y broke", "review", note)
    assert (await truth.sweep(hub.db, None))["moved"] == []  # first sight of the repository
    second = await card(hub, team, "Fix it again", "review", note)
    commit(repo, "more", "more\n\ncard: none (x)")
    git(deploy, "pull", "-q")
    assert (await truth.sweep(hub.db, None))["moved"] == []
    assert [await state_of(hub, t) for t in (first, second)] == ["review", "review"]


async def test_work_on_main_that_no_card_names_is_listed_once_per_merge(hub, repo):
    team = await setup(hub, repo)
    named_tip = branch_with(repo, "engineer-1-named", "n1", "n2")
    await card(hub, team, "Named", "review", f"engineer-1-named @{named_tip[:10]}")
    merge(repo, "engineer-1-named", "Merge named work")
    branch_with(repo, "eng1-silent", "s1", "s2")
    merge(repo, "eng1-silent", "Merge silent work (eng1)")
    direct = commit(repo, "direct", "hotfix by hand")
    commit(repo, "waved", "small thing\n\ncard: none (typo)")
    snap = await truth.sweep(hub.db, None)
    assert [(u["subject"], u["agent"]) for u in snap["unlinked"]] == [
        ("hotfix by hand", "-"), ("Merge silent work (eng1)", "eng1"),
    ]  # fmt: skip
    assert snap["unlinked"][0]["sha"] == direct[:12] and snap["unlinked_n"] == 2


async def test_a_branch_no_card_names_makes_its_member_untracked_despite_an_open_card(hub, repo):
    team = await setup(hub, repo)
    await card(hub, team, "Something else", "in_progress")
    branch_with(repo, "engineer-1-side", "side")
    snap = await truth.sweep(hub.db, None)
    assert snap["loose"] == [{"team": "kg2", "agent": E1, "branch": "engineer-1-side"}]
    later = datetime.now(UTC) + timedelta(seconds=discipline.WRAPUP_S + 5)
    async with hub.db.write() as c:  # a sign of work that is not the card's own wrap-up
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action) VALUES ('probe',?,?,'mcp.send')",
            (truth._iso(later), E1),
        )
    assert ("kg2", E1) in await discipline.scan(hub.db, later)
    assert E1 in await discipline.sweep(hub.db, hub.app.state, later)
    said = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.branch')='engineer-1-side'"
    )
    assert said["body"].startswith("Pipeline reminder: your branch engineer-1-side is on no card")
    much_later = later + timedelta(seconds=discipline.NUDGE_EVERY_S + 5)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action) VALUES ('probe2',?,?,'mcp.send')",
            (truth._iso(much_later), E1),
        )
    assert E1 not in await discipline.sweep(hub.db, hub.app.state, much_later)  # once per branch
    await card(hub, team, "Side work", "review", "branch engineer-1-side")
    assert (await truth.sweep(hub.db, None))["loose"] == []


async def test_a_quiet_card_goes_stale_and_the_owner_closes_or_parks_it(hub, repo):
    team = await setup(hub, repo)
    one = await card(hub, team, "Quiet one", "in_progress")
    two = await card(hub, team, "Quiet two", "review", "no commits")
    three = await card(hub, team, "Blocked one", "in_progress")
    blocked = await team.call(
        "e1",
        "POST",
        f"/v1/tasks/{three}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "waiting"},
    )
    assert blocked.status_code == 200, blocked.text
    old = truth._iso(datetime.now(UTC) - timedelta(hours=30))
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET updated_at=?", (old,))
    snap = await truth.sweep(hub.db, None)
    assert sorted(x["id"] for x in snap["stale"]) == sorted([one, two])
    line = (await digest.build(hub.db))["text"]
    assert "pipeline: 0 unlinked commits, 2 stale cards, cards moved by code 0 / by hand" in line
    async with (
        hub.db.write() as c
    ):  # a blocker that appeared after the list was drawn, whatever the card's state says
        await c.execute("UPDATE task_blockers SET task_id=? WHERE task_id=?", (two, three))
    assert not await truth.settle(hub.db, None, "ayman", two, "close")
    async with hub.db.write() as c:
        await c.execute("UPDATE task_blockers SET task_id=? WHERE task_id=?", (three, two))
    c_ = await login(hub)
    assert (
        'hx-get="/dashboard/fragments/work/teams/kg2/truth"'
        in (await c_.get("/dashboard/work/teams/kg2")).text
    )
    panel = (await c_.get("/dashboard/fragments/work/teams/kg2/truth")).text
    assert "Quiet one" in panel and "Quiet two" in panel and "Blocked one" not in panel
    assert (await c_.post(f"/dashboard/work/teams/kg2/truth/{one}/park")).status_code == 403
    r = await c_.post(f"/dashboard/work/teams/kg2/truth/{one}/park", headers=HX)
    assert await state_of(hub, one) == "submitted" and "Quiet one" not in r.text
    await c_.post(f"/dashboard/work/teams/kg2/truth/{two}/close", headers=HX)
    assert await state_of(hub, two) == "completed"


async def test_a_broken_or_missing_repository_never_stops_the_sweep(hub, repo, monkeypatch):
    await setup(hub, repo)
    monkeypatch.setattr(truth, "EXTRA_REPOS", ("/nowhere/at/all",))
    monkeypatch.setattr(truth, "_git", lambda repo, *args: None)
    snap = await truth.sweep(hub.db, None)
    assert snap["unlinked"] == [] and snap["loose"] == [] and snap["moved"] == []


def dated(repo: Path, name: str, when: str) -> None:
    (repo / name).write_text(name)
    git(repo, "add", name)
    env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}  # fmt: skip
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", name], check=True, env=env)


async def test_old_commits_are_history_the_panel_is_one_fold_and_can_be_marked(hub, repo):
    team = await setup(hub, repo)
    async with hub.db.write() as c:
        await c.execute("DELETE FROM hub_state WHERE key=?", (truth.SINCE_KEY,))
    dated(repo, "before", (datetime.now(UTC) - timedelta(days=2)).isoformat())
    assert (await truth.sweep(hub.db, None))["unlinked"] == []  # there before the first run
    c_ = await login(hub)
    url = "/dashboard/fragments/work/teams/kg2/truth"
    assert (await c_.get(url)).text == ""  # all linked: no panel
    async with hub.db.write() as c:  # as if the sweep was switched on yesterday
        await truth._put(
            c, truth.SINCE_KEY, {"": (datetime.now(UTC) - timedelta(days=1)).isoformat()}
        )
    for n in range(13):
        dated(repo, f"after{n}", (datetime.now(UTC) - timedelta(hours=1)).isoformat())
    assert (await truth.sweep(hub.db, None))["unlinked_n"] == 13
    panel = (await c_.get(url)).text
    assert "13 commits without a card" in panel and "<details data-remember" in panel
    assert panel.count('data-qa="truth-unlinked"') == 10 and "+ 3 more" in panel
    post = "/dashboard/work/teams/kg2/truth/history"
    assert (await c_.post(post)).status_code == 403
    assert (await team.call("e1", "POST", "/v1/teams/kg2/pipeline-history")).status_code == 403
    assert (await c_.post(post, headers=HX)).text == ""
    assert (await team.call("lead", "POST", "/v1/teams/kg2/pipeline-history")).status_code == 200
    dated(repo, "newer", (datetime.now(UTC) + timedelta(seconds=60)).isoformat())
    assert [u["subject"] for u in (await truth.sweep(hub.db, None))["unlinked"]] == ["newer"]


async def test_a_deliverable_card_is_accepted_only_when_its_file_is_there(hub, repo, tmp_path):
    team = await setup(hub, repo)
    task = await card(hub, team, "Design X", "review", "done\ndeliverable: `audit/design.md`")
    out = await card(hub, team, "Escape", "review", "deliverable: ../outside.md")
    (tmp_path / "outside.md").write_text("x")
    snap = await truth.sweep(hub.db, None)
    assert {(d["id"], d["ready"]) for d in snap["deliverables"]} == {(task, False), (out, False)}
    assert not await truth.settle(hub.db, None, "ayman", task, "accept")
    (repo / "audit").mkdir()
    (repo / "audit" / "design.md").write_text("the design")
    await truth.sweep(hub.db, None)
    assert await state_of(hub, task) == "review"  # never by itself
    c_ = await login(hub)
    url = "/dashboard/fragments/work/teams/kg2/truth"
    panel = (await c_.get(url)).text
    assert "2 deliverables" in panel and panel.count(">Accept<") == 1 and "file not there" in panel
    r = await c_.post(f"/dashboard/work/teams/kg2/truth/{task}/accept", headers=HX)
    assert r.status_code == 200 and await state_of(hub, task) == "completed"
    assert "Design X" not in r.text


async def test_a_live_branch_completes_cards_and_what_is_already_live_is_flagged(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    other = tmp_path / "jarvis"
    other.mkdir()
    git(other, "init", "-qb", "v2")
    commit(other, "base", "base\n\ncard: none (seed)")
    truth.configure(True, f"{other}:v2")
    assert truth.trunk(str(other)) == "v2" and truth.EXTRA_REPOS == (str(other),)
    git(other, "switch", "-qc", "eng2-instant")
    tip = commit(other, "fast")
    git(other, "switch", "-q", "v2")
    task = await card(hub, team, "Jarvis work", "review", f"eng2-instant @{tip[:10]}")
    snap = await truth.sweep(hub.db, None)
    assert snap["moved"] == [] and snap["landed"] == []
    git(other, "merge", "-q", "--ff-only", "eng2-instant")  # no merge commit: still live
    snap = await truth.sweep(hub.db, None)
    assert snap["moved"] == [task] and await state_of(hub, task) == "completed"
    # handed in after it was already live: flagged, not moved
    late = await card(hub, team, "Handed in late", "review", f"eng2-instant @{tip[:10]}")
    snap = await truth.sweep(hub.db, None)
    assert await state_of(hub, late) == "review"
    assert [(c["id"], c["repo"]) for c in snap["landed"]] == [(late, "jarvis")]
    assert "1 live but still in review" in await truth.digest_line(hub.db, "2000-01-01")
    c_ = await login(hub)
    panel = (await c_.get("/dashboard/fragments/work/teams/kg2/truth")).text
    assert "Handed in late" in panel and 'data-qa="truth-landed"' in panel
    r = await c_.post(f"/dashboard/work/teams/kg2/truth/{late}/close", headers=HX)
    assert await state_of(hub, late) == "completed" and "Handed in late" not in r.text
