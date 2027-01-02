# ruff: noqa: F811
# pyright: reportOptionalSubscript=false
"""EVIDENCE-GATES P3 (a send says when it is done) and P4 (admissions, blocked is OK)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hub.cli import app as cli
from hub.gates import admissions, directive_fields
from hub.gates import service as gates
from tests.teams.conftest import hub, make_team  # noqa: F401
from tests.teams.test_task193 import add, directive

pytestmark = pytest.mark.asyncio

FIELDS = "done_when: pytest tests/x passes\n- may_touch: hub/x\nReturn_Format: branch @sha"
ADMITS = (
    "Done. I skipped the flaky test and it is green",
    "tests were disabled for now",
    "commented out the assertion",
    "marked it as xfail",
    "mocked the client to make it pass",
    "turned off the lint check",
    "I skipped two tests to get green",
    "we've temporarily disabled that check.",
    "I removed the failing test.",
)
CLEAN = (
    "3769 passed, 8 skipped",
    "I did not skip any test",
    "no tests were skipped",
    "never disabled a check",
    "the feature flag is disabled by default",
    "tests use a mocked Drive client",
    "skipped the optional step",
    "with the private check disabled, that test fails",
    "disabling either check makes its test fail",
    "Disabling the check makes the new test fail.",
    "5 brain checks skipped",
    "681 passed, 7 tests were skipped",
    "Neither test was skipped",
    "I removed that check",
    "Feature gates are disabled by default",
    "I removed the test agent",
    "the checks are skipped when the flag is off",
)


@pytest.fixture(autouse=True)
def switched_on(hub, monkeypatch):  # after the app: creating it reads the flag
    monkeypatch.setattr(gates, "ON", True)


async def events(hub, gate):
    rows = await hub.db.fetchall("SELECT agent_id, outcome FROM gate_events WHERE gate=?", (gate,))
    return [(r["agent_id"], r["outcome"]) for r in rows]


def hook():
    p = Path(__file__).parents[2] / "integrations/claude-code/plugin/scripts/hub_hook.py"
    spec = importlib.util.spec_from_file_location("hub_hook_gates", p)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.guard
def test_the_scan_finds_admissions_not_denials_and_the_plugin_agrees():
    h = hook()
    assert h.ADMIT_PATTERNS == admissions.PATTERNS
    for text in ADMITS:
        assert admissions.find(text) and h.admissions_in(text) == admissions.find(text), text
    for text in CLEAN:
        assert admissions.find(text) == [] == h.admissions_in(text), text
    assert directive_fields.missing(FIELDS) == []
    assert directive_fields.missing("done_when:\nmay_touch is hub/") == list(
        directive_fields.REQUIRED
    )
    assert directive_fields.missing(directive_fields.compose("a", "b", "c")) == []


async def test_a_card_sent_to_someone_without_the_fields_is_warned_then_refused(hub):
    t = await make_team(hub)
    did = await directive(t, "Ship it")
    send = {"assignee": "kg2-engineer-1", "directive_id": did}
    got = await add(t, "bare send", **send)
    assert "done_when" in got["warning"] and "may_touch" in got["warning"]
    assert "warning" not in await add(t, "whole send", details=FIELDS, **send)
    assert "warning" not in await add(t, "own card", assignee="kg2-lead-1", directive_id=did)
    r = await t.call("owner", "POST", "/v1/teams/kg2/tasks", json={"title": "owner's", **send})
    assert "warning" not in r.json()
    assert await events(hub, "directive_fields") == [("kg2-lead-1", "would_block")]
    await gates.set_mode(hub.db, "ayman", "directive_fields", "enforce")
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "refused", **send})
    assert r.status_code == 422 and "done_when" in r.text, r.text
    assert await hub.db.fetchone("SELECT 1 FROM tasks WHERE title='refused'") is None
    r = await t.call(
        "lead",
        "POST",
        "/v1/directives",
        json={"title": "d", "definition_of_done": "x", "assign": {"team_id": "kg2"}},
    )
    assert r.status_code == 422 and "return_format" in r.text, r.text


async def test_an_admission_on_hand_in_is_flagged_and_refused_only_in_enforce(hub):
    t = await make_team(hub)
    ids = [(await add(t, f"card {n}", who="e1", assignee="kg2-engineer-1"))["id"] for n in (1, 2)]
    for task in ids:
        await t.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "in_progress"})
    hand_in = {"stage": "review", "note": "green: I skipped the failing test"}
    r = await t.call("e1", "PUT", f"/v1/tasks/{ids[0]}/stage", json=hand_in)
    assert r.status_code == 200, r.text
    flag = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.alert')='gate_admission'"
    )
    assert ids[0] in flag["body"] and "skipped a check" in flag["body"]
    assert "failing test" not in flag["body"]  # labels only, never the agent's words
    await gates.set_mode(hub.db, "ayman", "admissions", "enforce")
    r = await t.call("e1", "PUT", f"/v1/tasks/{ids[1]}/stage", json=hand_in)
    assert r.status_code == 422 and "block_task" in r.text, r.text
    row = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (ids[1],))
    assert row["state"] == "working"
    r = await t.call("e1", "POST", "/v1/gates/admission", json={"said": ["commented out"]})
    assert r.json()["block"] is True and "commented out" in r.json()["message"], r.text
    r = await t.call("e1", "POST", "/v1/gates/admission", json={"said": ["made up"]})
    assert r.json() == {"block": False, "message": ""}


def test_the_cli_adds_a_rule_for_everyone(tmp_path):
    db = str(tmp_path / "h.db")
    runner = CliRunner()
    args = ["rule", "add", "blocked-is-ok", "Report BLOCKED instead.", "--db", db]
    r = runner.invoke(cli, args)
    assert r.exit_code == 0 and "custom:blocked-is-ok for everyone" in r.output, r.output
    assert runner.invoke(cli, args).exit_code == 2  # already set: said, not doubled
