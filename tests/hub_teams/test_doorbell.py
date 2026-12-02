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


# DELIVERY-LOOP A (Ayman 2026-12-02): Claude Code draws a placeholder ("Try ...") or a suggestion FAINT in an EMPTY input box. Read as
# plain text the box always looked typed-in, so the doorbell was skipped for every real member (ULM, 2026-12-01 23:23). These panes are
# real `tmux capture-pane -e` output (after_turn_suggestion.ans: ulm-lead-1, 2026-12-02) and the same escapes for the fresh-session
# placeholder; typed text is the same line with no faint attribute.
FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures" / "panes"
FOOT = "\x1b[38;5;244m────────\x1b[39m\n  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[39m (shift+tab to cycle)\n"
TOP = "\x1b[38;5;244m──────── ulm-engineer-1 ─\x1b[39m\n"
FRESH = TOP + '\x1b[39m❯\xa0\x1b[2mTry "fix lint errors"\x1b[0m\n' + FOOT
REAL_TYPED = TOP + "\x1b[39m❯\xa0ship it and\x1b[0m\n" + FOOT
TYPED_THEN_FAINT = TOP + "\x1b[39m❯\xa0ship it\x1b[2m and tell me\x1b[0m\n" + FOOT


def test_a_faint_placeholder_or_suggestion_is_an_empty_box_real_typing_is_not() -> None:
    from hub_teams import identity

    after_turn = (FIXTURES / "after_turn_suggestion.ans").read_text()
    assert not dialogs.empty_prompt(after_turn)  # the old plain reading: this is the bug
    assert dialogs.empty_prompt(identity.without_dim(after_turn))
    assert dialogs.empty_prompt(identity.without_dim(FRESH))
    assert not dialogs.empty_prompt(identity.without_dim(REAL_TYPED))
    assert not dialogs.empty_prompt(
        identity.without_dim(TYPED_THEN_FAINT)
    )  # typed text with a faint completion after it


def test_the_doorbell_rings_a_member_whose_empty_box_shows_a_placeholder(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    for agent in (LEAD, E1, E2):
        rig.host.claude(agent)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]

    def ring(styled: str) -> list:
        rig.host.typed.clear()
        rig.host.panes[WIN[E1]] = __import__("re").sub(
            r"\x1b\[[0-9;]*m", "", styled
        )  # what a plain capture shows
        rig.host.styled[WIN[E1]] = styled
        rig.sup._doorbells["agent-hub"] = {E1}
        rig.sup.ring_doorbells(spec, "running", {})
        return list(rig.host.typed)

    [typed] = ring(FRESH)
    assert typed[1:] == (WIN[E1], supervisor.DOORBELL_TEXT)
    assert ring(REAL_TYPED) == []  # a person's half-typed words are never typed over
    assert ring(TYPED_THEN_FAINT) == []
