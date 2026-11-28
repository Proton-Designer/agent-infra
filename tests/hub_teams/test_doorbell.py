# ruff: noqa: F811
"""TASK-234 rung 3 on the host: the fixed line is typed only into an empty, waiting input box of a member that is not the lead."""

from __future__ import annotations

from hub_teams import dialogs, supervisor
from tests.hub_teams.test_adopted import E1, E2, LEAD
from tests.hub_teams.test_identity import PROMPT, WIN, IdRig

PERMISSION = "Do you want to proceed?\n❯ 1. Yes\n  2. No\n  Esc to cancel\n"
BUSY = "✻ Working… (esc to interrupt)\n❯ \n  ⏵⏵ bypass permissions on\n"
TYPED = "❯ ship it and\n  ⏵⏵ bypass permissions on\n"
SECOND_LINE = "❯ \n  half a message\n  ⏵⏵ bypass permissions on\n"


def test_only_an_empty_waiting_input_box_counts() -> None:
    assert dialogs.empty_prompt(PROMPT)
    assert dialogs.empty_prompt("──────\n❯\n──────\n  ? for shortcuts\n")
    for pane in (PERMISSION, TYPED, SECOND_LINE, "$ \n", ""):
        assert not dialogs.empty_prompt(pane), pane


def test_the_doorbell_is_typed_only_when_it_is_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    for agent in (LEAD, E1, E2):
        rig.host.claude(agent)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]

    def ring(pane: str, *agents: str, status: str = "running", mem: dict | None = None) -> list:
        rig.host.typed.clear()
        rig.host.panes[WIN[E1]] = pane
        rig.sup._doorbells["agent-hub"] = set(agents)
        rig.sup.ring_doorbells(spec, status, mem or {})
        return list(rig.host.typed)

    [typed] = ring(PROMPT, E1)
    assert typed[1:] == (WIN[E1], supervisor.DOORBELL_TEXT)
    assert "agent-hub" not in rig.sup._doorbells  # handled once
    for pane in (PERMISSION, BUSY, TYPED, SECOND_LINE):
        assert ring(pane, E1) == [], pane
    assert ring(PROMPT, LEAD) == []  # Ayman types in the lead's pane
    assert ring(PROMPT, E1, status="paused") == []
    assert ring(PROMPT, E1, mem={"ops": {E1: {"phase": "checkpoint"}}}) == []


def test_the_hub_s_answer_to_a_state_report_queues_the_ring(tmp_path):
    rig = IdRig(tmp_path)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    rig.hub.member_state = lambda *a, **kw: {"ok": True, "live": {}, "doorbells": [E1]}  # type: ignore[method-assign]
    rig.sup._report(spec, rig.now, "running", [])
    assert rig.sup._doorbells == {"agent-hub": {E1}}


def test_the_channel_flag_follows_what_the_hub_last_said(tmp_path):
    rig = IdRig(tmp_path)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    assert rig.launcher.dev_channel is False
    for turn, (answer, want) in enumerate((({"team_dev_channel": True}, True), ({}, False))):
        rig.hub.member_state = lambda *a, _out=answer, **kw: {"ok": True, "live": {}, **_out}  # type: ignore[method-assign]
        rig.sup._report(spec, rig.now + 3600 * turn, "running", [])  # past the report gap
        assert rig.launcher.dev_channel is want
        sh = rig.launcher.write_files(spec, spec.members[0]).read_text()
        assert ("development-channels" in sh) is want
