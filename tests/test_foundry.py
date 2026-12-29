"""SCRIPTS P1: foundry runs hand-written scripts only as approved (by content hash), checks their input and output, and logs
every run. The three first scripts run against golden fixtures (foundry/<name>/tests/golden.json)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import foundry
from foundry.__main__ import main
from hub_teams import jobs

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("inbox-triage", "ship", "standup")


def golden(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "foundry" / name / "tests" / "golden.json").read_text())


class Fake(BaseHTTPRequestHandler):
    api: dict[str, Any] = {}
    seen: list[tuple[str, str]] = []
    posts: dict[str, tuple[int, Any]] = {}  # path -> the answer to a POST
    sent: list[tuple[str, Any]] = []

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        Fake.seen.append(("GET", self.path))
        body = json.dumps(Fake.api.get(path, {"detail": "Not Found"})).encode()
        self.send_response(200 if path in Fake.api else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        Fake.seen.append(("POST", self.path))
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, answer = Fake.posts.get(self.path, (500, {}))
        Fake.sent.append((self.path, sent))
        body = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def hub(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    Fake.api, Fake.seen, Fake.posts, Fake.sent = {}, [], {}, []
    yield Fake
    server.shutdown()


@pytest.fixture
def box(tmp_path, monkeypatch) -> Path:
    """A copy of the real script folders, and its own approvals and run log."""
    scripts = tmp_path / "foundry"
    for name in SCRIPTS:
        shutil.copytree(
            ROOT / "foundry" / name, scripts / name, ignore=shutil.ignore_patterns("__pycache__")
        )
    monkeypatch.setenv("FOUNDRY_SCRIPTS", str(scripts))
    monkeypatch.setenv("FOUNDRY_STATE", str(tmp_path / "state"))
    return scripts


def log(tmp_path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (tmp_path / "state" / "runs.jsonl").read_text().splitlines()]


def pin_pressure(tmp_path, monkeypatch) -> None:
    """The heavy lane holds while the host reports memory pressure (a busy make check reaches warn): these tests are not about that,
    so the level is pinned to normal (FLAKE-CHAT-FOLLOW, same cause as test_headless)."""
    level = tmp_path / "pressure"
    level.write_text("1")
    monkeypatch.setenv("AGENT_JOBS_PRESSURE_FILE", str(level))


@pytest.mark.parametrize("name", ["inbox-triage", "standup"])
def test_a_read_script_gives_its_golden_answer_and_changes_nothing(name, box, hub, tmp_path):
    case = golden(name)
    hub.api = case["api"]
    foundry.approve(name, "lead")
    got = foundry.run(name, case["input"])
    assert got == {"ok": True, "output": case["expect"]}
    assert {m for m, _ in hub.seen} == {"GET"}  # nothing marked read, nothing written
    entry = log(tmp_path)[-1]
    assert (
        entry["script"] == name
        and entry["ok"]
        and entry["exit"] == 0
        and entry["est_tokens_saved"] > 0
    )
    assert "t-secret" not in (tmp_path / "state" / "runs.jsonl").read_text()


def test_one_changed_byte_blocks_an_approved_script_until_it_is_approved_again(box, hub, tmp_path):
    case = golden("standup")
    hub.api = case["api"]
    with pytest.raises(foundry.Refused, match="not approved"):
        foundry.run("standup", case["input"])  # never approved
    foundry.approve("standup", "lead")
    assert foundry.run("standup", case["input"])["ok"]
    for change in (
        box / "standup" / "run.py",
        box / "standup" / "manifest.yaml",
        box / "standup" / "tests" / "golden.json",
    ):
        before = change.read_bytes()
        change.write_bytes(before + b" ")
        with pytest.raises(foundry.Refused, match="not approved"):
            foundry.run("standup", case["input"])
        change.write_bytes(before)
        assert foundry.run("standup", case["input"])["ok"]
    (box / "standup" / "extra.py").write_text("")  # a new file too
    with pytest.raises(foundry.Refused, match="not approved"):
        foundry.run("standup", case["input"])


def test_input_and_output_are_checked_and_a_slow_script_is_stopped(box, tmp_path):
    folder = box / "standup"
    for bad in ({"hours": 0}, {"team": 5}, {"surprise": 1}):
        with pytest.raises(foundry.Refused, match="input"):
            foundry.run("standup", bad)
    spec = (folder / "manifest.yaml").read_text()
    for body, why in (
        ("print('{\"ok\": true}')", "output"),
        ("print('not json')", "not one JSON object"),
        ("raise SystemExit('broken here')", "broken here"),
        ("import time; time.sleep(30)", "no answer within"),
    ):
        (folder / "run.py").write_text(body)
        (folder / "manifest.yaml").write_text(spec.replace("timeout_s: 60", "timeout_s: 1"))
        foundry.approve("standup", "lead")
        with pytest.raises(foundry.Refused, match=why):
            foundry.run("standup", {})
        assert log(tmp_path)[-1]["ok"] is False and why.split()[0] in log(tmp_path)[-1]["why"]
    (folder / "run.py").write_text('print(\'{"ok": false, "team": "kg", "lines": []}\')')
    foundry.approve("standup", "lead")
    assert foundry.run("standup", {})["ok"] is False  # the success check, not the exit code
    assert main(["run", "standup"]) == 1
    assert main(["run", "../standup"]) == 3 and main(["run", "standup", "--json", "{"]) == 3


@pytest.mark.parametrize(
    ("me", "teams", "may"),
    [
        ({"agent_id": "ayman", "kind": "human"}, [], True),
        (
            {"agent_id": "kg-lead", "kind": "claude_code"},
            [{"id": "kg", "lead_agent_id": "kg-lead"}],
            True,
        ),
        (
            {"agent_id": "kg-eng", "kind": "claude_code"},
            [{"id": "kg", "lead_agent_id": "kg-lead"}],
            False,
        ),
        ({"agent_id": "ayman", "kind": "claude_code"}, [], False),
    ],
)
def test_only_ayman_or_a_team_lead_approves(me, teams, may, box, hub, capsys):
    hub.api = {"/v1/agents/me": me, "/v1/teams": {"teams": teams}}
    assert main(["approve", "standup"]) == (0 if may else 3)
    assert ("standup" in foundry.approvals()) is may


def test_list_is_names_and_one_liners_and_the_same_bytes_every_time(box, capsys):
    assert main(["list"]) == 0
    first = capsys.readouterr().out
    main(["list"])
    assert capsys.readouterr().out == first
    assert [line.split(":")[0] for line in first.splitlines()] == list(SCRIPTS)
    for name in SCRIPTS:
        assert foundry.manifest(name)["side_effect"] in foundry.SIDE_EFFECTS


# ------------------------------------------------------------------ ship, on a throwaway repository
def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def shippable(
    tmp_path: Path, monkeypatch, check: str = "true", deploy: str = "true"
) -> tuple[Path, str]:
    for key, value in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "Makefile").write_text(f"check:\n\t{check}\n")
    (repo / "scripts" / "prod.sh").write_text(
        f'#!/bin/sh\n[ "$1" = deploy ] && {deploy} && touch deployed\n'
    )
    (repo / "scripts" / "prod.sh").chmod(0o755)
    (repo / ".gitignore").write_text("deployed\n")
    git(repo, "init", "-qb", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "first")
    git(repo, "switch", "-qc", "work")
    (repo / "work").write_text("w")
    git(repo, "add", "work")
    git(repo, "commit", "-qm", "The work")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    return repo, sha


LEAD = {
    "/v1/agents/me": {"agent_id": "kg-lead", "kind": "claude_code"},
    "/v1/teams": {"teams": [{"id": "kg", "lead_agent_id": "kg-lead"}]},
}


def ship(repo: Path, sha: str, **more: Any) -> dict[str, Any]:
    foundry.approve("ship", "lead")
    return foundry.run(
        "ship", {"repo": str(repo), "card": golden("ship")["card"], "sha": sha, **more}
    )


def test_ship_says_what_it_would_do_then_does_it_with_the_card_trailer(
    box, hub, tmp_path, monkeypatch
):
    hub.api = LEAD
    repo, sha = shippable(tmp_path, monkeypatch)
    before = git(repo, "rev-parse", "HEAD")
    got = ship(repo, sha)
    assert got["ok"] and got["output"]["line"] == golden("ship")["dry_run_line"]
    assert git(repo, "rev-parse", "HEAD") == before and not (repo / "deployed").exists()
    got = ship(repo, sha[:10], execute=True)
    assert got["ok"], got
    steps = got["output"]["steps"]
    assert [steps[1], steps[3]] == ["check passed", "deploy passed"] and (
        repo / "deployed"
    ).exists()
    assert git(repo, "log", "-1", "--format=%B").split("\n") == [
        "Merge The work", "", f"card: {golden('ship')['card']}",
    ]  # fmt: skip
    assert "already on main" in ship(repo, sha, execute=True)["output"]["line"]


SHIPPED = f"/v1/tasks/{golden('ship')['card']}/shipped"
OLD_HUB = (404, {"detail": "Not Found"})


def test_ship_tells_the_hub_after_the_check_and_before_the_deploy(box, hub, tmp_path, monkeypatch):
    hub.api = LEAD
    hub.posts = {SHIPPED: (200, {"recorded": True, "line": "reviewed by shipping"})}
    told = tmp_path / "told"
    # the deploy finds the review there already: the card is completed by it
    repo, sha = shippable(tmp_path, monkeypatch, deploy=f"touch {told}")
    assert ship(repo, sha)["ok"] and hub.sent == []  # a dry run
    got = ship(repo, sha[:10], execute=True)
    assert got["output"]["steps"][1:] == ["check passed", "card: reviewed by shipping", "deploy passed"]  # fmt: skip
    assert hub.sent == [(SHIPPED, {"sha": sha})] and told.exists()  # the whole id


@pytest.mark.parametrize("fails", ["merge", "check", "deploy"])
def test_a_ship_that_did_not_get_through_the_check_is_no_review(
    fails, box, hub, tmp_path, monkeypatch
):
    hub.api = LEAD
    repo, sha = shippable(
        tmp_path, monkeypatch,
        check="false" if fails == "check" else "true", deploy="false" if fails == "deploy" else "true",
    )  # fmt: skip
    if fails == "merge":
        (repo / "work").write_text("other")
        git(repo, "add", "work")
        git(repo, "commit", "-qm", "conflicting")
    assert not ship(repo, sha, execute=True)["ok"]
    # a failed deploy: the work is reviewed, checked and on main, and waits for a deploy that works
    assert len(hub.sent) == (1 if fails == "deploy" else 0)


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (OLD_HUB, "does not record it yet"),
        ((409, {"detail": "the hub is paused"}), "the hub is paused"),
        ((429, {"detail": {"code": "rate_limited", "message": "too fast"}}), "too fast. "),
        ((503, {}), "it answered 503"),
        ((200, {}), "no usable answer"),
        ((500, []), "no usable answer"),
        (None, "the hub did not answer"),
    ],
)
def test_no_answer_of_the_hub_stops_a_ship(answer, why, box, hub, tmp_path, monkeypatch):
    hub.api = LEAD
    repo, sha = shippable(tmp_path, monkeypatch)
    if answer is None:  # it goes down between the start and the end of the check
        run = foundry.subprocess.run

        def gone(argv, **kw):
            if str(argv[1]).endswith("run.py"):
                kw["env"] = {**kw["env"], "HUB_URL": "http://127.0.0.1:9"}
            return run(argv, **kw)

        monkeypatch.setattr(foundry.subprocess, "run", gone)
    else:
        hub.posts = {SHIPPED: answer}
    got = ship(repo, sha, execute=True)
    assert got["ok"] and (repo / "deployed").exists()
    line = got["output"]["steps"][2]
    assert "not recorded as reviewed by shipping" in line and why in line


@pytest.mark.parametrize("state", ["clean", "dirty", "check fails", "base"])
def test_ship_removes_the_shipped_worktree_only_when_nothing_is_lost(
    state, box, hub, tmp_path, monkeypatch
):
    hub.api = LEAD
    repo, sha = shippable(
        tmp_path, monkeypatch, check="false" if state == "check fails" else "true"
    )
    wt = tmp_path / "repo-wt" / ("eng1" if state == "base" else "work")
    git(repo, "worktree", "add", "-q", str(wt), "work")
    if state == "dirty":
        (wt / "unsaved").write_text("u")
    got = ship(repo, sha, execute=True)
    assert wt.exists() is (state != "clean"), got
    if state == "dirty":
        assert got["ok"] and "kept worktree work" in got["output"]["steps"][-1]
    if state == "base":
        assert got["ok"] and "base worktree" in got["output"]["steps"][-1]
    assert git(repo, "branch", "--list", "work")  # the branch itself is never deleted


def test_ship_stops_at_the_first_failure_and_says_where_things_stand(
    box, hub, tmp_path, monkeypatch
):
    hub.api = LEAD
    repo, sha = shippable(tmp_path, monkeypatch, check="false")
    got = ship(repo, sha, execute=True)
    assert (
        not got["ok"]
        and "NOT deployed" in got["output"]["line"]
        and not (repo / "deployed").exists()
    )
    assert git(repo, "log", "-1", "--format=%s") == "Merge The work"  # nothing is reset


def test_ship_aborts_a_conflicting_merge_and_refuses_a_dirty_or_other_branch(
    box, hub, tmp_path, monkeypatch
):
    hub.api = LEAD
    repo, sha = shippable(tmp_path, monkeypatch)
    (repo / "work").write_text("other")
    git(repo, "add", "work")
    git(repo, "commit", "-qm", "conflicting")
    head = git(repo, "rev-parse", "HEAD")
    got = ship(repo, sha, execute=True)
    assert not got["ok"] and "aborted" in got["output"]["line"]
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""
    (repo / "work").write_text("dirty")
    assert "uncommitted" in ship(repo, sha, execute=True)["output"]["line"]
    (repo / "work").write_text("other")
    git(repo, "switch", "-q", "work")
    assert "not on main" in ship(repo, sha, execute=True)["output"]["line"]


def test_ship_check_and_deploy_get_no_token_session_or_import_path(box, hub, tmp_path, monkeypatch):
    seen = tmp_path / "seen"
    for key in ("HUB_TOKEN_FILE", "CLAUDE_CODE_SESSION_ID", "NEO4J_TEST_URI"):
        monkeypatch.setenv(key, "leak")
    monkeypatch.delenv("JARVIS_MUTE", raising=False)
    hub.api = LEAD
    repo, sha = shippable(
        tmp_path, monkeypatch, check=f"env > {seen}.check", deploy=f"env > {seen}.deploy"
    )
    assert ship(repo, sha, execute=True)["ok"]
    for step in ("check", "deploy"):
        env = dict(
            line.split("=", 1)
            for line in Path(f"{seen}.{step}").read_text().splitlines()
            if "=" in line
        )
        assert env["JARVIS_MUTE"] == "1", step
        assert not {
            "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "HUB_TOKEN", "HUB_TOKEN_FILE", "CLAUDE_CODE_SESSION_ID",
            "NEO4J_TEST_URI", "FOUNDRY_STATE",
        } & set(env), step  # fmt: skip


def test_only_a_lead_really_ships_while_the_dry_run_stays_open(box, hub, tmp_path, monkeypatch):
    hub.api = {
        "/v1/agents/me": {"agent_id": "kg-eng", "kind": "claude_code"},
        "/v1/teams": LEAD["/v1/teams"],
    }
    repo, sha = shippable(tmp_path, monkeypatch)
    before = git(repo, "rev-parse", "HEAD")
    assert ship(repo, sha)["ok"]
    assert log(tmp_path)[-1]["est_tokens_saved"] == 0  # a dry run saved nothing
    with pytest.raises(foundry.Refused, match="only Ayman or a team lead"):
        ship(repo, sha, execute=True)
    assert git(repo, "rev-parse", "HEAD") == before and not (repo / "deployed").exists()


@pytest.mark.parametrize("what", ["a symlinked file", "a symlinked folder", "a sourceless pyc"])
def test_the_hash_cannot_be_walked_around(what, box, tmp_path):
    folder = box / "standup"
    foundry.approve("standup", "lead")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "helper.py").write_text("X = 1")
    if what == "a sourceless pyc":
        (folder / "helper.pyc").write_bytes(b"code")
        with pytest.raises(foundry.Refused, match="not approved"):
            foundry.run("standup", {})
        return
    target = outside if what == "a symlinked folder" else outside / "helper.py"
    (folder / "helper").symlink_to(target)
    for does in (lambda: foundry.run("standup", {}), lambda: foundry.approve("standup", "lead")):
        with pytest.raises(foundry.Refused, match="symlink"):
            does()


@pytest.mark.parametrize("queue_kind", ["current", "older", "nested"])
def test_ship_check_and_deploy_leave_the_callers_session_a_job_result(
    queue_kind, box, hub, tmp_path, monkeypatch
):
    """Through the real agent-job: the session gets the true exit of both steps, and no step ever sees the session: not
    through a copy of agent-job from before the variable, nor when ship already runs inside a job of that lane."""
    sessions, seen = tmp_path / "sessions", tmp_path / "seen"
    monkeypatch.setenv("HUB_SESSION_DIR", str(sessions))
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    pin_pressure(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENT_JOBS_HELD", raising=False)  # this test may itself run inside a job
    locks = []
    if (
        queue_kind == "nested"
    ):  # this process really holds both lanes: agent-job execs the step itself and records nothing
        for lane in ("heavy", "deploy"):
            locks.append(jobs._try_lock(lane))
            (jobs.state_dir() / f"{lane}.holder").write_text(json.dumps({"pid": os.getpid()}))
        monkeypatch.setenv(jobs.HELD, f"heavy={os.getpid()},deploy={os.getpid()}")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "caller-1")
    hub.api = LEAD
    repo, sha = shippable(tmp_path, monkeypatch, check=f"env > {seen}", deploy="false")
    queue = repo / ".agent-team" / "bin" / "agent-job"
    queue.parent.mkdir(parents=True)
    shutil.copy(ROOT / "hub_teams" / "jobs.py", queue)
    queue.write_text(queue.read_text().replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
    if queue_kind == "older":
        queue.write_text(queue.read_text().replace("AGENT_JOBS_SESSION", "AGENT_JOBS_NOTHING"))
    queue.chmod(0o755)
    assert "deploy failed" in ship(repo, sha, execute=True)["output"]["line"]
    record = sessions / "jobs-caller-1.jsonl"
    if queue_kind == "current":
        rows = [json.loads(x) for x in record.read_text().splitlines()]
        assert [(r["cmd"], r["exit"]) for r in rows] == [
            ("make check", 0),
            ("./scripts/prod.sh deploy", 1),
        ]
    else:
        assert not record.exists()
    env = seen.read_text()
    assert "caller-1" not in env and "AGENT_JOBS_SESSION" not in env
    for fd in locks:
        os.close(fd)


# ------------------------------------------------------------------ FAST-TESTS: ship does not test the same tree twice
def with_agent_job(repo: Path) -> Path:
    """The repo's own team copy of agent-job (the one ship asks about passed trees), unqueued: a state dir of its own."""
    queue = repo / ".agent-team" / "bin" / "agent-job"
    queue.parent.mkdir(parents=True)
    shutil.copy(ROOT / "hub_teams" / "jobs.py", queue)
    queue.write_text(queue.read_text().replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
    queue.chmod(0o755)
    return queue


def record_pass_of(repo: Path, branch: str, tmp_path: Path) -> str:
    """A full check passed on `branch` in a clean checkout of it: what `make check` leaves in agent-job's record."""
    clean = tmp_path / f"clean-{branch}"
    git(repo, "worktree", "add", "-q", str(clean), branch)
    done = subprocess.run(
        [sys.executable, str(ROOT / "hub_teams" / "jobs.py"), "pass", "record"],
        cwd=clean, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stdout
    return git(clean, "rev-parse", "HEAD^{tree}")


def test_ship_skips_the_check_for_a_tree_that_already_passed_and_says_so(
    box, hub, tmp_path, monkeypatch
):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    pin_pressure(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENT_JOBS_HELD", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    hub.api = LEAD
    seen = tmp_path / "check-ran"
    repo, sha = shippable(tmp_path, monkeypatch, check=f"touch {seen}")
    with_agent_job(repo)
    tree = record_pass_of(repo, "work", tmp_path)
    got = ship(repo, sha, execute=True)
    assert got["ok"], got
    steps = got["output"]["steps"]
    assert any(
        s.startswith(f"check skipped: tree {tree[:12]} already passed a full make check")
        for s in steps
    ), steps
    assert not seen.exists() and "deploy passed" in steps  # the check did not run; the deploy did


def test_ship_runs_the_check_when_main_moved_so_the_merged_tree_was_never_tested(
    box, hub, tmp_path, monkeypatch
):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    pin_pressure(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENT_JOBS_HELD", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    hub.api = LEAD
    seen = tmp_path / "check-ran"
    repo, sha = shippable(tmp_path, monkeypatch, check=f"touch {seen}")
    with_agent_job(repo)
    record_pass_of(repo, "work", tmp_path)
    (repo / "other").write_text("o")  # main moves on: the merge result is a tree nobody tested
    git(repo, "add", "other")
    git(repo, "commit", "-qm", "main moved")
    got = ship(repo, sha, execute=True)
    assert got["ok"] and seen.exists(), got
    assert not any("check skipped" in s for s in got["output"]["steps"])


def test_ship_skips_the_check_for_a_docs_only_merge_but_not_for_one_that_touches_code(
    box, hub, tmp_path, monkeypatch
):
    hub.api = LEAD
    seen = tmp_path / "check-ran"
    repo, _ = shippable(tmp_path, monkeypatch, check=f"touch {seen}")
    for branch, files in (
        ("docs", ["docs/notes.md", "docs/a/b.txt", "adr/0001-x.md"]),
        ("mixed", ["docs/notes2.md", "code.py"]),
        ("skill", ["integrations/claude-code/plugin/skills/x/SKILL.md"]),
        ("template", ["templates/ROLE.md"]),
        ("prompt", ["CLAUDE.md"]),
    ):
        git(repo, "switch", "-qc", branch, "main")
        for f in files:
            (repo / f).parent.mkdir(parents=True, exist_ok=True)
            (repo / f).write_text("x")
            git(repo, "add", f)
        git(repo, "commit", "-qm", f"The {branch} change")
        sha = git(repo, "rev-parse", "HEAD")
        git(repo, "switch", "-q", "main")
        seen.unlink(missing_ok=True)  # each case is judged on its own run
        got = ship(repo, sha, execute=True)
        assert got["ok"], got
        steps = got["output"]["steps"]
        if branch == "docs":
            assert any(s.startswith("check skipped: the merge changed only docs") for s in steps), (
                steps
            )
            assert not seen.exists()
        else:
            assert not any("check skipped" in s for s in steps) and seen.exists(), steps
