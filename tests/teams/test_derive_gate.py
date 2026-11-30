# ruff: noqa: F811
"""PIPELINE-DERIVE step 4: with derive on, a merge into main must be tied to a card; the hub being down never holds git up, and
what went unchecked is written down."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hub.teams import derive
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_blocking import ROOT
from tests.teams.test_derive import on, work  # noqa: F401  (derive on, after the app has started)
from tests.teams.test_truth import card, commit, git, repo, setup  # noqa: F401


async def ask(team, repo: Path, who: str = "e1", **extra) -> dict[str, Any]:
    body = {"point": "merge", "repo": str(repo), "branch": "main", "merged": ["c" * 40], **extra}
    r = await team.call(who, "POST", "/v1/pipeline/check", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def refused(hub) -> int:
    r = await hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action='pipeline.merge_refused'"
    )
    return r["n"]


async def test_a_merge_tied_to_no_card_is_refused_and_every_tie_lets_it_through(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Tied", "in_progress")
    got = await ask(team, repo)  # no gate is on: this is not a gate with modes
    assert got["block"] and "names no card" in got["line"] and "card: none" in got["line"], got
    assert got["line"].index("add `card: <id>`") < got["line"].index("hub-card bind"), got
    assert (await ask(team, repo, cards=["0" * 26]))["block"]  # an id that is no card
    assert await refused(hub) == 2
    sha = await work(team, repo, "engineer-1-t", "t", task)
    ties: list[dict[str, Any]] = [
        {"cards": [task]}, {"merged": [sha]}, {"branches": ["engineer-1-t"]}, {"none": True},
    ]  # fmt: skip
    for tie in ties:
        assert await ask(team, repo, **tie) == {"block": False, "line": ""}, tie
    assert await refused(hub) == 2


async def test_only_a_members_merge_in_a_watched_repository_with_derive_on(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    assert not (await ask(team, tmp_path / "elsewhere"))["block"]
    assert not (await ask(team, repo, who="outsider"))["block"]
    assert not (await ask(team, repo, who="owner"))["block"]
    assert (await ask(team, repo))["block"]
    monkeypatch.setattr(derive, "ON", False)
    assert not (await ask(team, repo))["block"]


def hook_repo(tmp_path: Path, url: str) -> tuple[Path, dict[str, str]]:
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-qb", "main")
    commit(r, "first")
    git(r, "switch", "-qc", "engineer-1-h")
    commit(r, "work")
    git(r, "switch", "-q", "main")
    subprocess.run(
        ["bash", str(ROOT / "scripts" / "install-git-hooks.sh"), str(r)],
        check=True,
        capture_output=True,
    )
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "hub-card").symlink_to(ROOT / "hub_teams" / "assets" / "hub_card.py")
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path), "HUB_TOKEN": "t", "HUB_URL": url,
        "HUB_PIPELINE_STATE": str(tmp_path / "state"), "AGENT_INFRA_DEPLOY": str(tmp_path / "no"),
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
    }  # fmt: skip
    return r, env


def merge_with(r: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(r), "merge", "--no-ff", "engineer-1-h", "-m", "Merge h"],
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("knows_branches", [True, False])
def test_the_hook_names_the_merged_branch_and_a_refusal_stops_the_merge(tmp_path, knows_branches):
    asked: list[dict[str, Any]] = []

    class Hub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            asked.append(body)
            status = 422 if "branches" in body and not knows_branches else 200
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps({"block": True, "line": "blocked: no card"}).encode())

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        r, env = hook_repo(tmp_path, f"http://127.0.0.1:{server.server_port}")
        got = merge_with(r, env)
    finally:
        server.shutdown()
    assert got.returncode != 0 and "blocked: no card" in got.stderr, got.stderr
    assert asked[0]["point"] == "merge" and asked[0]["branches"] == ["engineer-1-h"]
    assert len(asked) == (1 if knows_branches else 2)  # an older hub is asked again without them


def test_a_hub_that_is_down_never_stops_a_merge_and_the_miss_is_logged(tmp_path):
    r, env = hook_repo(tmp_path, "http://127.0.0.1:9")
    got = merge_with(r, env)
    assert got.returncode == 0, got.stderr
    assert "merge not checked (hub unreachable)" in got.stderr
    log = (tmp_path / "state" / "pipeline-unchecked.log").read_text()
    assert "merge not checked" in log and str(r.resolve()) in log


@pytest.mark.parametrize(("status", "logged"), [(401, True), (403, True), (404, False)])
def test_a_hub_that_will_not_answer_passes_the_merge_and_says_so_unless_the_check_is_off(
    tmp_path, status, logged
):
    class Hub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        r, env = hook_repo(tmp_path, f"http://127.0.0.1:{server.server_port}")
        got = merge_with(r, env)
    finally:
        server.shutdown()
    assert got.returncode == 0, got.stderr
    assert (tmp_path / "state" / "pipeline-unchecked.log").exists() is logged
    assert (f"merge not checked (hub answered {status})" in got.stderr) is logged
