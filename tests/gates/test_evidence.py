# ruff: noqa: F811
# pyright: reportOptionalSubscript=false
"""EVIDENCE-GATES P2: the ledger the hooks fill, proof before Done, and claims the ledger denies."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from hub.gates import evidence
from hub.gates import service as gates
from tests.gates.test_fields_and_admissions import hook
from tests.teams.conftest import hub, make_team  # noqa: F401
from tests.teams.test_task193 import add

pytestmark = pytest.mark.asyncio
E1 = "kg2-engineer-1"


def _taken(sent: list, body: dict | None) -> dict:
    """The hub's yes, in the words of POST /v1/evidence: without it nothing leaves the machine."""
    sent.extend(body["rows"])
    return {"kept": len(body["rows"]), "skipped": []}


@pytest.fixture(autouse=True)
def switched_on(hub, monkeypatch):  # after the app: creating it reads the flag
    monkeypatch.setattr(gates, "ON", True)


def row(cmd="", code=0, *, kind="cmd", ago=0, dirty=False, session="s1"):
    at = datetime.now(UTC) - timedelta(seconds=ago)
    return {
        "session": session, "kind": kind, "cmd": cmd, "exit": code, "repo": "/r", "head": "a" * 40,
        "dirty": dirty, "at": at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }  # fmt: skip


async def started(t, title, details=""):
    task = (await add(t, title, who="e1", assignee=E1, details=details))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "in_progress"})
    async with t.hub.db.write() as c:  # the work below happens after the claim
        await c.execute(
            "UPDATE tasks SET claimed_at='2020-01-01T00:00:00.000Z' WHERE message_id=?", (task,)
        )
    return task


async def done(t, task, who="e1"):
    return await t.call(who, "PUT", f"/v1/tasks/{task}/stage", json={"stage": "complete"})


async def report(t, *rows):
    r = await t.call("e1", "POST", "/v1/evidence", json={"rows": list(rows)})
    assert r.status_code == 200, r.text
    return r.json()["kept"]


def test_a_done_when_command_must_be_run_not_mentioned():
    for yes in (
        "cd /r && pytest tests/x -q",
        "pytest tests/x > log 2>&1",
        "set -o pipefail ; pytest tests/x | tail",
        "agent-job test -- env -u NEO4J_TEST_URI A=1 nice -n 10 perl -e 'alarm 9; exec @ARGV' /v/bin/python -m pytest tests/x",
        "/r/.agent-team/bin/agent-job test -- uv run pytest tests/x && echo ok",
    ):
        assert evidence.ran(yes, "pytest tests/x"), yes
    for no in (
        "echo pytest tests/x",
        "grep 'pytest tests/x' log",
        "pytest tests/xy",
        "pytest tests/x | tail -5",
        "pytest tests/x ; echo done",
        "pytest tests/x || true",
        "true || pytest tests/x",
        "pytest tests/x &",
        "pytest tests/x " + evidence.CUT,
        "sh -c 'pytest tests/x | tail'",
        "pytest tests/x --collect-only",
    ):
        assert not evidence.ran(no, "pytest tests/x"), no
    assert not evidence.ran("make check -n", "make check") and evidence.ran(
        "make check V=1", "make check"
    )
    assert evidence.ran("make lint && make test", "make lint && make test")
    assert not evidence.ran("make lint && make test || true", "make lint && make test")


async def test_done_needs_evidence_observed_then_enforced(hub):
    t = await make_team(hub)
    bare = await started(t, "no check named")
    assert (await done(t, bare)).status_code == 200  # observe: allowed, recorded
    got = await hub.db.fetchone("SELECT reason, outcome FROM gate_events WHERE gate='proof_done'")
    assert got["outcome"] == "would_block" and "no done_when" in got["reason"]
    await gates.set_mode(hub.db, "ayman", "proof_done", "enforce")
    task = await started(t, "checked work", "done_when: `pytest tests/x`")
    r = await done(t, task)
    assert r.status_code == 422 and "has not been run" in r.text, r.text
    await report(t, row("pytest tests/x -q", 1, ago=60))
    assert "did not exit 0" in await evidence.proof(hub.db, task)
    assert await report(t, row("cd /r && pytest tests/x", 0, ago=30), row(kind="edit", ago=10)) == 2
    assert "files changed after" in await evidence.proof(hub.db, task)
    await report(t, row("pytest tests/x", 0))
    assert await evidence.proof(hub.db, task) == ""
    assert (await done(t, task)).status_code == 200
    merged = await started(t, "merged work")
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (merged,))
    from hub.delivery import tasks as dtasks

    async with hub.db.write() as c:
        await dtasks._record_update(c, merged, "system", "review", "merged abc1234", None)
    assert (await done(t, merged)).status_code == 200
    other = await started(t, "owner's word")
    assert (await done(t, other, who="owner")).status_code == 200


async def test_a_claim_the_session_s_own_ledger_denies(hub):
    t = await make_team(hub)
    body = {"claims": ["tests pass", "committed"], "session": "s1"}

    async def say():
        r = await t.call("e1", "POST", "/v1/gates/claims", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    assert (await say())["block"] is False  # nothing known: nothing contradicted
    await report(t, row("pytest -q", 1, ago=20), row("git commit -qm x -- a", 1, ago=5))
    assert await evidence.contradicted(hub.db, E1, "s1", body["claims"]) == [
        "tests pass, but the last test run failed",
        "committed, but the last commit command failed",
    ]
    assert (await say())["block"] is False  # observe
    await gates.set_mode(hub.db, "ayman", "claims", "enforce")
    assert (await say())["block"] is True
    await report(t, row("pytest -q", 0), row("git commit -qm x -- a", 0))
    assert (await say())["block"] is False


def test_claims_are_read_from_plain_statements_only():
    h = hook()
    assert h.claims_in("All 12 tests pass. Committed as abc. I deployed it.") == [
        "tests pass",
        "committed",
        "deployed",
    ]
    for text in (
        "the tests do not pass yet",
        "not committed",
        "merge it once deployed",
        "no deploy",
    ):
        assert h.claims_in(text) == [], text


def test_the_hook_prints_nothing_spools_when_the_hub_is_away_and_replays(
    tmp_path, monkeypatch, capsys
):
    h = hook()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HUB_SESSION_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HUB_TOKEN", "tok-abc")
    monkeypatch.setenv("AGENT_TEAM_AGENT", E1)
    (tmp_path / "state").mkdir(mode=0o700)
    sent: list[dict] = []
    away = [True]

    def call(method, path, token, body=None, timeout=4.0):
        if away[0]:
            raise h.HubError(0, "down")
        return _taken(sent, body)

    monkeypatch.setattr(h, "call", call)
    data = {
        "session_id": "s1", "tool_name": "Bash", "cwd": str(repo),
        "tool_input": {"command": "curl -u me:hunter2 https://x && pytest"},
    }  # fmt: skip
    h.record_evidence({**data, "error": "Exit code 2"}, True)
    away[0] = False
    h.record_evidence(data, False)
    h.record_evidence(
        {**data, "tool_input": {"command": "sleep 9", "run_in_background": True}}, False
    )
    assert [r["exit"] for r in sent] == [2, 0, None]
    assert "hunter2" not in json.dumps(sent) and sent[0]["repo"].endswith("repo")
    assert not list((tmp_path / "state" / "evidence").glob("*.jsonl"))  # all of it is at the hub
    assert capsys.readouterr().out == ""


async def test_a_verdict_names_re_runs_that_are_in_the_reviewer_s_own_ledger(hub, monkeypatch):
    from hub.teams import truth

    t = await make_team(hub)
    monkeypatch.setattr(truth, "ON", True)
    lead = "kg2-lead-1"
    task = await started(t, "to review")
    r = await t.call(
        "e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "review", "reviewer": lead}
    )
    assert r.status_code == 200, r.text
    asked = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='task_review'"
    )
    assert "ran: <command>" in asked["body"]
    await gates.set_mode(hub.db, "ayman", "review_rerun", "enforce")

    async def say(note):
        return await t.call(
            "lead", "POST", f"/v1/tasks/{task}/verdict", json={"verdict": "APPROVE", "note": note}
        )

    r = await say("looks right")
    assert r.status_code == 422 and "names no re-run" in r.text, r.text
    note = "ran: pytest tests/x -q => exit 0"
    assert "not in the reviewer's ledger" in await evidence.rerun(hub.db, lead, task, note)
    await report(t, row("pytest tests/x -q", 0))  # the assignee's own run counts for nothing
    assert await evidence.rerun(hub.db, lead, task, note)
    r = await t.call(
        "lead", "POST", "/v1/evidence", json={"rows": [row("cd /w && pytest tests/x -q", 0)]}
    )
    assert r.status_code == 200, r.text
    r = await say(note)
    assert r.status_code == 200 and "warning" not in r.json(), r.text


def test_a_background_job_leaves_its_true_exit_for_the_session(tmp_path, monkeypatch):
    from hub_teams import jobs

    h = hook()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("HUB_SESSION_DIR", str(state))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    jobs._leave_result(["make", "check"], 2, 1_700_000_000.0)
    got = h.job_rows("s1")
    assert [(r["cmd"], r["exit"], r["session"]) for r in got] == [("make check", 2, "s1")]
    assert got[0]["at"].startswith("2023-11-14T") and h.job_rows("s1") == []  # taken once
    long = h.evidence_command("pytest " + "-k a " * 300 + "\n|| true")
    assert long.endswith(evidence.CUT) and not evidence.ran(long, "pytest")
    assert h.evidence_command("make check\necho done") == "make check ; echo done"


async def test_a_deliverable_card_in_review_with_its_file_needs_no_other_evidence(hub, tmp_path):
    t = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE teams SET status='running', home_dir=? WHERE id='kg2'", (str(tmp_path),)
        )
    task = await started(t, "design", "deliverable: design.md")
    await t.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "review"})
    assert await evidence.proof(hub.db, task)  # no file yet
    (tmp_path / "design.md").write_text("x")
    assert "accepts it" in await evidence.proof(hub.db, task, E1)  # never on its own say-so
    assert await evidence.proof(hub.db, task, "kg2-lead-1") == ""
    await gates.set_mode(hub.db, "ayman", "proof_done", "enforce")
    assert (await done(t, task)).status_code == 422
    assert (await done(t, task, who="lead")).status_code == 200


def notice(use: str, task: str, ending: str, as_: str = "user") -> str:
    """A transcript line, shaped as Claude Code 2.1 writes the notice that a background command ended."""
    text = (
        f"<task-notification>\n<task-id>{task}</task-id>\n<tool-use-id>{use}</tool-use-id>\n<output-file>/o</output-file>\n"
        f'<status>x</status>\n<summary>Background command "Rerun the checks (exit code 0)" {ending}</summary>\n</task-notification>'
    )
    origin = {"kind": "task-notification", "producer": "session-task"}
    if as_ == "user":
        entry = {"type": "user", "origin": origin, "message": {"role": "user", "content": text}}
    elif as_ == "attachment":
        held = {"type": "queued_command", "origin": origin, "prompt": text}
        entry = {"type": "attachment", "attachment": held}
    elif as_ == "typed":  # somebody wrote the same words
        entry = {"type": "user", "message": {"role": "user", "content": text}}
    else:  # a tool printed them
        result = [{"type": "tool_result", "tool_use_id": "other", "content": text}]
        entry = {"type": "user", "message": {"role": "user", "content": result}}
    return json.dumps(entry) + "\n"


CHECKS = "cd /wt/rev && uv run pytest -q tests/a.py && uv run ruff check . && uv run pyright"


def background(tmp_path, monkeypatch):
    """A hook in a session with a transcript; returns it, a launcher of background commands, the rows sent, the transcript."""
    h = hook()
    repo, state, log = tmp_path / "repo", tmp_path / "state", tmp_path / "t.jsonl"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    state.mkdir(mode=0o700)
    log.write_text(notice("toolu_1", "b1", "completed (exit code 0)"))  # before the launch: not its
    monkeypatch.setenv("HUB_SESSION_DIR", str(state))
    monkeypatch.setenv("HUB_TOKEN", "tok-abc")
    monkeypatch.setenv("AGENT_TEAM_AGENT", E1)
    sent: list[dict] = []
    monkeypatch.setattr(h, "call", lambda m, p, t, body=None, timeout=4.0: _taken(sent, body))
    base = {"session_id": "s1", "cwd": str(repo), "transcript_path": str(log), "tool_name": "Bash"}

    def launch(use: str, task: str, asked: bool = True, command: str = CHECKS) -> None:
        given = {"command": command, "run_in_background": asked}
        h.record_evidence(
            {**base, "hook_event_name": "PostToolUse", "tool_use_id": use, "tool_input": given,
             "tool_response": {"stdout": "", "backgroundTaskId": task}},
            False,
        )  # fmt: skip

    def next_tool() -> list[tuple[str, int | None]]:
        before = len(sent)
        h.record_evidence({**base, "hook_event_name": "PreToolUse"}, False)
        return [(r["cmd"], r["exit"]) for r in sent[before:]]

    def say(text: str) -> None:
        with log.open("a") as f:
            f.write(text)

    return launch, next_tool, say, sent, state


@pytest.mark.parametrize("as_", ["user", "attachment"])
def test_a_background_check_gets_its_exit_when_the_harness_says_it_ended(
    tmp_path, monkeypatch, as_
):
    launch, next_tool, say, sent, state = background(tmp_path, monkeypatch)
    launch("toolu_1", "b1")
    assert [r["exit"] for r in sent] == [None] and next_tool() == []  # still running
    line = notice("toolu_1", "b1", "completed (exit code 0)", as_)
    say(line[:40])
    assert next_tool() == []  # half written
    say(line[40:])
    assert next_tool() == [(CHECKS, 0)]
    assert sent[1]["at"] == sent[0]["at"] and next_tool() == []  # dated at its start, told once
    assert not (state / "bg-s1.json").exists()
    assert evidence.ran(sent[1]["cmd"], "uv run pyright")


@pytest.mark.parametrize(
    "ending, code",
    [
        ("failed with exit code 144", 144),
        ("completed (exit code 1: No matches found)", 1),
        ("was stopped", None),  # killed: no result, never a pass
    ],
)
def test_a_background_command_s_own_ending_is_what_is_recorded(tmp_path, monkeypatch, ending, code):
    launch, next_tool, say, _, _ = background(tmp_path, monkeypatch)
    launch("toolu_1", "b1")
    say(notice("toolu_1", "b1", ending))
    assert next_tool() == ([] if code is None else [(CHECKS, code)])


def test_only_the_harness_s_notice_for_that_very_command_counts(tmp_path, monkeypatch):
    launch, next_tool, say, sent, _ = background(tmp_path, monkeypatch)
    launch("toolu_1", "b1")
    launch("toolu_2", "b2", asked=False, command="make check")  # moved there while it ran
    assert [r["exit"] for r in sent] == [None, None]  # not a pass at the launch
    ok = "completed (exit code 0)"
    say(notice("toolu_1", "b1", ok, "typed") + notice("toolu_1", "b1", ok, "printed"))
    say(notice("toolu_9", "b1", ok) + notice("toolu_1", "b9", ok))  # another call, another task
    assert next_tool() == []
    say(notice("toolu_2", "b2", "failed with exit code 2"))
    assert next_tool() == [("make check", 2)]  # the other one still has no result


@pytest.mark.parametrize("broken", ["transcript gone", "bad file", "odd line"])
def test_trouble_reading_a_notice_never_stops_the_session_s_other_rows(
    tmp_path, monkeypatch, broken
):
    launch, next_tool, say, _, state = background(tmp_path, monkeypatch)
    launch("toolu_1", "b1")
    if broken == "transcript gone":
        (tmp_path / "t.jsonl").unlink()
    elif broken == "bad file":
        (state / "bg-s1.json").write_text("[1]")
    else:  # then the real notice
        say('["task-notification"]\nnot json task-notification\n')
        say(notice("toolu_1", "b1", "completed (exit code 0)"))
    (state / "jobs-s1.jsonl").write_text(
        json.dumps({"cmd": "make check", "exit": 0, "cwd": str(tmp_path), "started": 1.7e9}) + "\n"
    )
    wanted = [("make check", 0)] + ([(CHECKS, 0)] if broken == "odd line" else [])
    assert next_tool() == wanted
    assert not (state / "bg-s1.json").exists()
    if broken != "odd line":  # said once, and the session's later runs are still ledgered
        assert next_tool() == []
        said = (state / "hook.log").read_text()
        assert said.count("evidence background:") == 1, said
        (tmp_path / "t.jsonl").write_text("")
        launch("toolu_2", "b2", command="make check")
        say(notice("toolu_2", "b2", "completed (exit code 0)"))
        assert next_tool() == [("make check", 0)]


def test_a_moved_transcript_is_read_where_it_is_now(tmp_path, monkeypatch):
    h, state = hook(), tmp_path / "state"
    launch, _, say, sent, _ = background(tmp_path, monkeypatch)
    launch("toolu_1", "b1")
    say(notice("toolu_1", "b1", "failed with exit code 2"))
    (tmp_path / "t.jsonl").rename(tmp_path / "moved.jsonl")
    monkeypatch.setattr(h, "call", lambda m, p, t, body=None, timeout=4.0: _taken(sent, body))
    data = {"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "Bash"}
    h.record_evidence({**data, "transcript_path": str(tmp_path / "moved.jsonl")}, False)
    assert [(r["cmd"], r["exit"]) for r in sent][1:] == [(CHECKS, 2)]
    assert (state / "hook.log").read_text().count("transcript moved") == 1


def test_a_full_spool_and_a_damaged_line_do_not_stop_the_reports(tmp_path, monkeypatch):
    """REVIEW-RERUN-CHECK: the spool outgrew read_private's 64 KiB, its last line came back cut, and nothing was sent again."""
    h = hook()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("HUB_SESSION_DIR", str(state))
    monkeypatch.setenv("HUB_TOKEN", "tok-abc")
    monkeypatch.setenv("AGENT_TEAM_AGENT", E1)
    other = json.dumps({"who": "someone-else", "row": {"cmd": "x" * 900}})
    h.write_private(state / "evidence-spool.jsonl", (other + "\n") * 100 + "{cut\n")
    assert (state / "evidence-spool.jsonl").stat().st_size > 65536
    sent: list[dict] = []
    monkeypatch.setattr(h, "call", lambda m, p, t, body=None, timeout=4.0: _taken(sent, body))
    data = {
        "hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s-1", "cwd": str(tmp_path),
        "tool_input": {"command": "pytest -q"},
    }  # fmt: skip
    h.record_evidence(data, False)
    assert [r["cmd"] for r in sent] == ["pytest -q"]
    # the others' rows wait each in its own box; the shared file is small again for sessions on an older version
    assert len((state / "evidence" / "token-someone-else.jsonl").read_text().splitlines()) == 100
    assert not (state / "evidence-spool.jsonl").exists()
