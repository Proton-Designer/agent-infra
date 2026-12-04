# ruff: noqa: F811
"""PIPELINE-TRUTH phase F: the commit, merge and deploy checks go through gate modes (observe records, enforce refuses), the way
past is `card: none (reason)`, and the git hook only ever stops git when the hub says so."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hub.gates import service as gates
from hub.teams import blocking, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import E1, branch_with, card, commit, git, merge, repo, setup  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
LEAD = "kg2-lead-1"


@pytest.fixture
def both(monkeypatch):
    monkeypatch.setattr(gates, "ON", True)


async def on(hub, repo):
    team = await setup(hub, repo)
    gates.ON = True  # creating the app reads the flags
    return team


async def events(hub) -> list[tuple[str, str]]:
    return [
        (r["gate"], r["outcome"])
        for r in await hub.db.fetchall("SELECT gate, outcome FROM gate_events ORDER BY rowid")
    ]


async def test_a_commit_with_no_card_is_recorded_then_refused_when_enforced(hub, repo, both):
    team = await on(hub, repo)

    async def ask(**extra):
        body = {"point": "commit", "repo": str(repo), "branch": "engineer-1-q", **extra}
        r = await team.call("e1", "POST", "/v1/pipeline/check", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    assert await ask() == {"block": False, "line": ""}  # observe: silent, recorded
    assert await events(hub) == [("card_commit", "would_block")]
    await gates.set_mode(hub.db, "ayman", "card_commit", "enforce")
    got = await ask()
    assert got["block"] and "hub-card new" in got["line"] and "card: none" in got["line"]
    assert await ask(none=True) == {"block": False, "line": ""}
    one = await card(hub, team, "Now there is one", "in_progress")
    assert (await ask())[
        "block"
    ]  # CARD-TRUTH: one open card is not a binding source, so it does not pass either
    assert await ask(cards=[one]) == {"block": False, "line": ""}  # naming it does
    assert await ask(branch="main") == {"block": False, "line": ""}


async def test_a_merge_needs_an_approved_card(hub, repo, both):
    team = await on(hub, repo)
    await gates.set_mode(hub.db, "ayman", "card_merge", "enforce")
    task = await card(hub, team, "Merge me", "in_progress")
    got = await blocking.merge(hub.db, None, LEAD, [], False, ["c" * 40])
    assert got["block"] and "names no card" in got["line"]
    got = await blocking.merge(hub.db, None, LEAD, [task], False, ["d" * 40])
    assert got["block"] and "no APPROVE" in got["line"]
    await team.call(
        "e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "review", "reviewer": LEAD}
    )
    r = await team.call(
        "lead", "POST", f"/v1/tasks/{task}/verdict", json={"verdict": "APPROVE", "note": "ran it"}
    )
    assert r.status_code == 200, r.text
    assert not (await blocking.merge(hub.db, None, LEAD, [task], False, ["e" * 40]))["block"]
    assert not (await blocking.merge(hub.db, None, LEAD, [], True, ["f" * 40]))["block"]


async def test_a_deploy_with_unlinked_commits_is_refused_and_waivers_are_counted(hub, repo, both):
    await on(hub, repo)
    old = git(repo, "rev-parse", "HEAD")
    commit(repo, "loose", "hotfix by hand")
    commit(repo, "waved", "tiny\n\ncard: none (typo)")
    span = f"{old}..{git(repo, 'rev-parse', 'HEAD')}"
    got = await blocking.deploy(hub.db, None, "ayman", str(repo), span)
    assert not got["block"] and "hotfix by hand" in got["line"] and "tiny" not in got["line"]
    await gates.set_mode(hub.db, "ayman", "card_deploy", "enforce")
    assert (await blocking.deploy(hub.db, None, "ayman", str(repo), span))["block"]
    gates.ON = False
    assert await blocking.deploy(hub.db, None, "ayman", str(repo), span) == {
        "block": False,
        "line": "",
    }
    gates.ON = True
    snap = await truth.sweep(hub.db, None)
    assert snap["waived"] >= 1
    assert "waved through (card: none)" in await truth.digest_line(hub.db, "2000-01-01")


def test_the_commit_msg_hook_never_stops_git_when_the_hub_is_unreachable(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-qb", "main")
    commit(r, "first")
    done = subprocess.run(
        ["bash", str(ROOT / "scripts" / "install-git-hooks.sh"), str(r)], capture_output=True
    )
    assert done.returncode == 0 and (r / ".git" / "hooks" / "commit-msg").exists()
    git(r, "switch", "-qc", "engineer-1-h")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "hub-card").symlink_to(ROOT / "hub_teams" / "assets" / "hub_card.py")
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path), "HUB_TOKEN": "t",
        "HUB_URL": "http://127.0.0.1:9", "HUB_PIPELINE_STATE": str(tmp_path / "state"), "AGENT_INFRA_DEPLOY": str(tmp_path / "no"),
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
    }  # fmt: skip
    (r / "x").write_text("x")
    git(r, "add", "x")
    got = subprocess.run(
        ["git", "-C", str(r), "commit", "-qm", "x"], env=env, capture_output=True, text=True
    )
    assert got.returncode == 0, got.stderr
    # and a broken tool does not stop it either
    (tmp_path / "bin" / "hub-card").unlink()
    (tmp_path / "bin" / "hub-card").write_text("this is not python (")
    (tmp_path / "bin" / "hub-card").chmod(0o755)
    (r / "y").write_text("y")
    git(r, "add", "y")
    got = subprocess.run(
        ["git", "-C", str(r), "commit", "-qm", "y"], env=env, capture_output=True, text=True
    )
    assert got.returncode == 0, got.stderr


def test_the_commit_msg_hook_stops_git_when_the_hub_says_so(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-qb", "main")
    commit(r, "first")
    subprocess.run(
        ["bash", str(ROOT / "scripts" / "install-git-hooks.sh"), str(r)],
        check=True,
        capture_output=True,
    )
    git(r, "switch", "-qc", "engineer-1-h")
    (tmp_path / "bin").mkdir()
    stop = tmp_path / "bin" / "hub-card"
    stop.write_text(
        'import sys\nif sys.argv[1] == "check":\n    print("blocked: no card", file=sys.stderr)\n    sys.exit(3)\n'
    )
    stop.chmod(0o755)
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path), "HUB_TOKEN": "t",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
    }  # fmt: skip
    (r / "x").write_text("x")
    git(r, "add", "x")
    got = subprocess.run(
        ["git", "-C", str(r), "commit", "-qm", "x"], env=env, capture_output=True, text=True
    )
    assert got.returncode != 0 and "blocked: no card" in got.stderr
