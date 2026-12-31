# ruff: noqa: F811
"""PIPELINE-TRUTH phase B: a commit binds its branch to a card (by the token's agent), the card follows, `hub-card` creates and
binds, and the git hook costs nothing when the hub is down."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub.teams import truth
from hub_teams import launcher
from hub_teams.assets import hub_card
from hub_teams.spec import Policies
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import E1, card, commit, git, merge, repo, setup, state_of  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def patch_id(repo: Path, sha: str) -> str:
    shown = git(repo, "show", "--format=%H", sha) + "\n"
    out = subprocess.run(
        ["git", "-C", str(repo), "patch-id", "--stable"], input=shown, capture_output=True, text=True, check=True
    )  # fmt: skip
    return out.stdout.split()[0]


async def send(team, repo: Path, branch: str, who: str = "e1", **extra):
    body = {"repo": str(repo), "branch": branch, "sha": "a" * 40, **extra}
    return await team.call(who, "POST", "/v1/pipeline/branch", json=body)


async def bound(hub, repo: Path, branch: str) -> str | None:
    r = await hub.db.fetchone(
        "SELECT task_id FROM card_branches WHERE repo=? AND branch=?", (str(repo), branch)
    )
    return r["task_id"] if r else None


async def test_a_commit_binds_only_a_card_it_names_and_asks_only_once_without_one(hub, repo):
    """CARD-TRUTH: the member's one card in progress is NOT a source (it bound eng1-hub-wait to an old card)."""
    team = await setup(hub, repo)
    r = await send(team, repo, "engineer-1-a")
    assert r.status_code == 200 and "hub-card new" in r.json()["line"], r.text
    assert (await send(team, repo, "engineer-1-a")).json()["line"] == ""  # once per branch
    task = await card(hub, team, "Build A", "in_progress")
    r = await send(team, repo, "engineer-1-a")
    assert r.json() == {"task_id": None, "line": ""}  # one open card is no reason to bind
    assert await bound(hub, repo, "engineer-1-a") is None
    r = await send(team, repo, "engineer-1-a", cards=[task])
    assert r.json() == {"task_id": task, "line": ""}
    await card(hub, team, "Build B", "in_progress")
    assert (await send(team, repo, "engineer-1-a")).json()["task_id"] == task
    assert (await send(team, repo, "engineer-1-b")).json()["task_id"] is None
    assert (await send(team, repo, "main")).json() == {"task_id": None, "line": ""}
    assert (await send(team, repo, "engineer-1-c", none=True)).json()["line"] == ""


async def test_a_named_backlog_card_starts_and_a_blocked_one_stays(hub, repo):
    team = await setup(hub, repo)
    waiting = await card(hub, team, "Waiting", "backlog")
    assert (await send(team, repo, "x1", cards=[waiting])).json()["task_id"] == waiting
    assert await state_of(hub, waiting) == "working"
    stuck = await card(hub, team, "Stuck", "in_progress")
    r = await team.call(
        "e1",
        "POST",
        f"/v1/tasks/{stuck}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "waiting"},
    )
    assert r.status_code == 200
    before = await state_of(hub, stuck)
    await send(team, repo, "x2", cards=[stuck])
    assert await state_of(hub, stuck) == before


async def test_only_your_own_cards_can_be_bound(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Engineer one's", "in_progress")
    r = await send(team, repo, "y", who="lead", op="bind", task_id=task)
    assert r.status_code == 403, r.text
    assert (await send(team, repo, "y", op="bind", task_id="0" * 26)).status_code == 404
    assert (await send(team, repo, "main", op="bind", task_id=task)).status_code == 422
    assert (await send(team, repo, "y; rm", op="bind", task_id=task)).status_code == 422


async def test_new_makes_one_card_per_branch(hub, repo):
    team = await setup(hub, repo)
    first = await send(team, repo, "engineer-1-n", op="new", title="Fix the thing")
    assert first.status_code == 200, first.text
    task = first.json()["task_id"]
    assert await state_of(hub, task) == "working"
    again = await send(team, repo, "engineer-1-n", op="new", title="Fix the thing again")
    same_title = await send(team, repo, "engineer-1-m", op="new", title="Fix the thing")
    assert again.json()["task_id"] == task == same_title.json()["task_id"]


async def test_the_endpoint_is_absent_while_the_flag_is_off(hub, repo, monkeypatch):
    team = await setup(hub, repo)
    monkeypatch.setattr(truth, "ON", False)
    assert (await send(team, repo, "z")).status_code == 404


def at(repo: Path, branch: str) -> dict:
    return {"sha": git(repo, "rev-parse", branch)}


async def test_a_review_card_that_names_no_commit_follows_its_branch_through_a_rebase(hub, repo):
    team = await setup(hub, repo)
    git(repo, "switch", "-qc", "engineer-1-r")
    commit(repo, "r1")
    git(repo, "switch", "-q", "main")
    task = await card(hub, team, "Build R", "in_progress")
    await send(team, repo, "engineer-1-r", cards=[task], **at(repo, "engineer-1-r"))
    r = await team.call(
        "e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "review", "note": "ready"}
    )
    assert r.status_code == 200
    commit(repo, "other", "other\n\ncard: none (x)")
    await truth.sweep(hub.db, None)
    git(repo, "switch", "-q", "engineer-1-r")
    git(repo, "rebase", "-q", "main")  # new ids: no commit hook says so
    git(repo, "switch", "-q", "main")
    await truth.sweep(hub.db, None)
    merge(repo, "engineer-1-r", "Merge R")
    snap = await truth.sweep(hub.db, None)
    assert snap["unlinked"] == []
    note = await hub.db.fetchone(
        "SELECT 1 FROM messages WHERE sender_id='system' AND json_extract(data,'$.note') LIKE 'merged %'"
    )
    assert note is not None


async def test_a_cherry_pick_of_bound_work_is_not_unlinked(hub, repo):
    team = await setup(hub, repo)
    git(repo, "switch", "-qc", "engineer-1-p")
    tip = commit(repo, "picked", "picked work")
    git(repo, "switch", "-q", "main")
    task = await card(hub, team, "Build P", "in_progress")
    patch = patch_id(repo, tip)
    await send(team, repo, "engineer-1-p", sha=tip, patch_id=patch, cards=[task])
    commit(repo, "ahead", "ahead\n\ncard: none (x)")
    git(repo, "cherry-pick", tip)
    assert git(repo, "rev-parse", "HEAD") != tip
    async with hub.db.write() as c:
        await c.execute("UPDATE card_commits SET sha=?", ("f" * 40,))  # only the patch id is left
        await c.execute("UPDATE card_branches SET branch='gone', tip=?", ("f" * 40,))
    assert (await truth.sweep(hub.db, None))["unlinked"] == []


# --------------------------------------------------------------------------------------- the hook and the CLI, over real HTTP
class Fake(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict]] = []
    answer: dict = {"task_id": None, "line": ""}

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.headers["Authorization"], body))
        out = json.dumps(self.answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def test_the_git_hook_tells_the_hub_spools_when_it_is_down_and_never_fails_git(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-qb", "main")
    commit(r, "first")
    done = subprocess.run(
        ["bash", str(ROOT / "scripts" / "install-git-hooks.sh"), str(r)], capture_output=True
    )
    assert done.returncode == 0, done.stderr
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "hub-card").symlink_to(ROOT / "hub_teams" / "assets" / "hub_card.py")
    env = {
        "PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path), "HUB_PIPELINE_STATE": str(tmp_path / "state"),
        "HUB_TOKEN": "t-secret", "AGENT_TEAM_AGENT": E1, "HUB_URL": "http://127.0.0.1:9",  # nothing listens there
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
        "AGENT_INFRA_DEPLOY": str(tmp_path / "nowhere"),
    }  # fmt: skip

    def work(name: str, **over: str) -> subprocess.CompletedProcess[str]:
        (r / name).write_text(name)
        git(r, "add", name)
        return subprocess.run(
            ["git", "-C", str(r), "commit", "-qm", f"{name} card 01ARZ3NDEKTSV4RRFFQ69G5FAV"],
            env={**env, **over}, capture_output=True, text=True,
        )  # fmt: skip

    git(r, "switch", "-qc", "engineer-1-h")
    try:
        down = work("one")
        assert down.returncode == 0 and down.stderr == ""
        spool = (tmp_path / "state" / "pipeline-spool.jsonl").read_text()
        assert "engineer-1-h" in spool and "t-secret" not in spool
        Fake.seen.clear()
        Fake.answer = {"task_id": None, "line": "no card for branch engineer-1-h: run hub-card"}
        up = work("two", HUB_URL=f"http://127.0.0.1:{server.server_port}")
        assert up.returncode == 0 and "no card for branch" in up.stderr
        Fake.seen[:] = [
            x for x in Fake.seen if "op" in x[1]
        ]  # the commit-msg check is its own call
        assert [b["branch"] for _, b in Fake.seen] == [
            "engineer-1-h"
        ] * 2  # this one, then the spooled one
        assert Fake.seen[0][0] == "Bearer t-secret" and len(Fake.seen[0][1]["patch_id"]) == 40
        assert Fake.seen[0][1]["cards"] == ["01ARZ3NDEKTSV4RRFFQ69G5FAV"]
        assert (tmp_path / "state" / "pipeline-spool.jsonl").read_text() == ""
        Fake.seen.clear()
        quiet = work("three", HUB_TOKEN="", HUB_URL=f"http://127.0.0.1:{server.server_port}")
        assert quiet.returncode == 0 and Fake.seen == []  # no token: the owner's own commits
    finally:
        server.shutdown()


def test_a_token_is_never_sent_in_the_clear_to_another_machine(monkeypatch):
    monkeypatch.setenv("HUB_URL", "http://example.invalid:8700")
    assert hub_card.post({}, "t", 0.1) == (400, {})


def test_only_the_subject_and_card_lines_name_the_card():
    one, two, three = ("01ARZ3NDEKTSV4RRFFQ69G5FA" + c for c in "VWX")
    message = f"fix {one}\n\nlike {two} did\ncard: {three}\n"
    assert hub_card.cards_in(message) == [one, three]


async def test_a_progress_note_naming_the_branch_clears_it(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Something", "in_progress")
    git(repo, "switch", "-qc", "engineer-1-noted")
    commit(repo, "n")
    git(repo, "switch", "-q", "main")
    assert (await truth.sweep(hub.db, None))["loose"] != []
    r = await team.call(
        "e1",
        "PUT",
        f"/v1/tasks/{task}/stage",
        json={"stage": "in_progress", "note": "work is on engineer-1-noted"},
    )
    assert r.status_code == 200, r.text
    assert (await truth.sweep(hub.db, None))["loose"] == []


async def test_the_host_is_told_to_install_hooks_only_when_the_flag_is_on(tmp_path, monkeypatch):
    done: list[Path] = []
    monkeypatch.setattr(launcher, "install_git_hooks", done.append)
    for on in (False, True):
        rig: Any = launcher.TeamLauncher.__new__(launcher.TeamLauncher)
        rig.pipeline_truth = on
        monkeypatch.setattr(launcher.TeamLauncher, "write_files", lambda *a: tmp_path / "x.sh")
        monkeypatch.setattr(launcher.trust, "ensure_trusted", lambda *a: None)
        spec: Any = SimpleNamespace(
            home_dir=tmp_path, tmux_session="s", policies=Policies(), observed=lambda m: False
        )
        member: Any = None
        assert rig._open_window(spec, member) is False  # noqa: SLF001 (stops at trust)
    assert done == [tmp_path]


# ---- the commit spool: an entry leaves only after the hub's answer ----------------------------------------------------------------
@pytest.fixture
def spool(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_PIPELINE_STATE", str(tmp_path))
    answers: dict[str, int] = {}
    posted: list[str] = []

    def post(body, _tok, _timeout):
        posted.append(body["sha"])
        return answers.get(body["sha"], answers.get("", 200)), {}

    monkeypatch.setattr(hub_card, "post", post)

    def shas(name="pipeline-spool.jsonl") -> list[str]:
        path = tmp_path / name
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(x)["body"]["sha"] for x in lines]

    def note() -> str:
        path = tmp_path / "pipeline-unchecked.log"
        return path.read_text() if path.exists() else ""

    return SimpleNamespace(answers=answers, posted=posted, shas=shas, note=note, dir=tmp_path)


@pytest.mark.parametrize("status", [0, 401, 403, 404, 429, 500])
def test_a_commit_the_hub_did_not_take_waits(spool, status):
    hub_card._spool(hub_card.key("t"), {"sha": "a"}, status)
    assert spool.shas() == ["a"]
    spool.answers[""] = status
    hub_card.replay("t")
    assert spool.shas() == ["a"]
    spool.answers.clear()
    hub_card.replay("t")
    assert spool.shas() == []


def test_a_commit_refused_for_good_is_set_aside_and_holds_up_nothing(spool):
    for sha in ("a", "b"):
        hub_card._spool(hub_card.key("t"), {"sha": sha}, 0)
    hub_card._spool("someone else", {"sha": "theirs"}, 0)
    spool.answers["a"] = 422
    hub_card.replay("t")
    assert spool.posted == ["a", "b"] and spool.shas() == ["theirs"]
    assert spool.shas("pipeline-refused.jsonl") == ["a"] and "refused by the hub" in spool.note()


def test_a_long_outage_and_an_old_entry(spool):
    for i in range(300):
        hub_card._spool(hub_card.key("t"), {"sha": str(i)}, 0)
    assert len(spool.shas()) == 300
    old = {"who": "gone", "body": {"sha": "old"}, "at": 1.0}
    first = {"who": "gone", "body": {"sha": "no time"}}  # an older version's
    path = spool.dir / "pipeline-spool.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in (old, first)) + "{cut\n")
    hub_card._spool(hub_card.key("t"), {"sha": "new"}, 0)
    assert spool.shas() == ["no time", "new"]
    assert "1 commit(s) never reached the hub" in spool.note() and "damaged" in spool.note()


def test_commits_made_at_the_same_moment_are_all_kept(spool):
    code = "import sys; from hub_teams.assets import hub_card as h; h._spool('w', {'sha': sys.argv[1]}, 0)"
    kids = [subprocess.Popen([sys.executable, "-c", code, str(i)], cwd=ROOT) for i in range(8)]
    assert [k.wait(60) for k in kids] == [0] * 8
    assert sorted(spool.shas()) == [str(i) for i in range(8)], spool.note()


def test_a_broken_answer_leaves_the_commit_in_the_spool(monkeypatch):
    """An answer that is no HTTP, or stops half way, is no answer: the commit was lost without a word."""
    for answer in (b"nonsense\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{"):

        class Odd(BaseHTTPRequestHandler):
            def do_POST(self, answer=answer):  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                self.wfile.write(answer)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Odd)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{server.server_port}")
        assert hub_card.post({"sha": "a"}, "t", 5) == (0, {})
        server.shutdown()


def test_what_is_written_down_is_said_once_and_does_not_grow_for_ever(spool):
    path = spool.dir / "pipeline-spool.jsonl"
    hub_card._spool(hub_card.key("t"), {"sha": "a"}, 0)
    with path.open("a") as f:
        f.write("{cut\n")
    spool.answers["a"] = 503
    for _ in range(5):
        hub_card.replay("t")
    assert "damaged" not in spool.note()  # it still lies there
    hub_card._spool(hub_card.key("t"), {"sha": "b"}, 0)
    assert spool.note().count("damaged") == 1 and spool.shas() == ["a", "b"]
    for i in range(3000):
        hub_card._note(f"{i} " + "x" * 200)
    assert sum(p.stat().st_size for p in spool.dir.glob("pipeline-unchecked.log*")) < 600_000
    assert "2999 " in spool.note()
