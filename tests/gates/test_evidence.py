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
        sent.extend(body["rows"])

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
    assert (tmp_path / "state" / "evidence-spool.jsonl").read_text() == ""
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
