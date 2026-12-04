# ruff: noqa: F811
"""TASK-234 rung 3 on the host: the fixed line is typed only into an empty, waiting input box of a member, the lead included."""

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
    # DELIVERY-LOOP B: the lead is rung like any member; what protects Ayman's typing is the same pane check (a typed line, a
    # dialog, a turn in progress = no ring)
    rig.host.typed.clear()
    rig.host.panes[WIN[LEAD]] = PROMPT
    rig.sup._doorbells["agent-hub"] = {LEAD}
    rig.sup.ring_doorbells(spec, "running", {})
    assert [t[1:] for t in rig.host.typed] == [(WIN[LEAD], supervisor.DOORBELL_TEXT)]
    for pane in (PERMISSION, BUSY, TYPED, SECOND_LINE):
        rig.host.typed.clear()
        rig.host.panes[WIN[LEAD]] = pane
        rig.sup._doorbells["agent-hub"] = {LEAD}
        rig.sup.ring_doorbells(spec, "running", {})
        assert rig.host.typed == [], pane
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


def test_every_request_is_reported_with_what_became_of_it(tmp_path, monkeypatch):
    """DELIVERY-LOOP C: the executor reports each request: rung | skipped:<reason> | no_pane, with the next state report, once."""
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    for agent in (LEAD, E1):
        rig.host.claude(agent)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    seen: list[dict] = []
    rig.hub.member_state = lambda *a, **kw: seen.append(kw.get("rings")) or {"ok": True, "live": {}}  # type: ignore[method-assign]

    def ask(pane: str, agent: str, status="running", mem=None) -> dict[str, str]:
        rig.host.panes[WIN[agent]] = pane
        rig.sup._doorbells["agent-hub"] = {agent}
        rig.sup.ring_doorbells(spec, status, mem or {})
        return dict(rig.sup._ring_results.get("agent-hub", {}))

    assert ask(PROMPT, E1) == {E1: "rung"}
    assert ask(TYPED, E1) == {E1: "skipped:input_not_empty"}
    assert ask(PERMISSION, E1) == {E1: "skipped:dialog"}
    assert ask(BUSY, E1) == {E1: "skipped:busy"}
    assert ask(PROMPT, E1, status="paused") == {E1: "skipped:paused"}
    assert ask(PROMPT, E1, mem={"ops": {E1: {"phase": "checkpoint"}}}) == {E1: "skipped:compacting"}
    assert (
        ask(TYPED, LEAD)[LEAD] == "skipped:input_not_empty"
    )  # the lead too: Ayman's line is real text
    assert ask(PROMPT, E2)[E2] == "no_pane"  # not running at all (no window)
    rig.sup._report(spec, rig.now + 3600, "running", [])
    assert seen[-1] == {E1: "skipped:compacting", LEAD: "skipped:input_not_empty", E2: "no_pane"}
    assert rig.sup._ring_results["agent-hub"] == {}  # reported once
    rig.sup._report(spec, rig.now + 7200, "running", [])
    assert seen[-1] is None  # nothing new: the key is not sent


def test_the_reported_ring_reads_the_box_the_way_the_real_cli_draws_it(tmp_path, monkeypatch):
    """DELIVERY-LOOP: the ring, skip and report run on the SAME box reading as part A (faint placeholder/suggestion = empty, real
    typing = not): the real after-a-turn capture and the fresh placeholder ring (lead included); a typed line is `input_not_empty`."""
    import re

    from hub_teams import identity  # noqa: F401

    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    for agent in (LEAD, E1):
        rig.host.claude(agent)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    after_turn = (FIXTURES / "after_turn_suggestion.ans").read_text()

    def ask(agent: str, styled: str) -> str:
        rig.host.panes[WIN[agent]] = re.sub(r"\x1b\[[0-9;]*m", "", styled)
        rig.host.styled[WIN[agent]] = styled
        rig.sup._ring_results.pop("agent-hub", None)
        rig.sup._doorbells["agent-hub"] = {agent}
        rig.sup.ring_doorbells(spec, "running", {})
        return rig.sup._ring_results["agent-hub"][agent]

    assert ask(LEAD, after_turn) == "rung"  # the real capture, the lead's box with a suggestion
    assert ask(E1, FRESH) == "rung"
    assert ask(E1, REAL_TYPED) == "skipped:input_not_empty"
    assert ask(LEAD, TYPED_THEN_FAINT) == "skipped:input_not_empty"


def test_the_one_second_poll_rings_at_once_without_waiting_for_the_state_report(
    tmp_path, monkeypatch
):
    """WAKE-IDLE-FAST: the hub's request reaches the host with the runs poll (1 s), not the 30 s report."""
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    for agent in (LEAD, E1, E2):
        rig.host.claude(agent)
    rig.host.panes[WIN[E1]] = PROMPT
    asked: list[str] = []
    rig.hub.doorbells = lambda host: asked.append(host) or [E1]  # type: ignore[attr-defined]
    rig.sup.handle_doorbells()
    assert asked and [t[1:] for t in rig.host.typed] == [(WIN[E1], supervisor.DOORBELL_TEXT)]
    rig.host.typed.clear()
    rig.hub.doorbells = lambda host: []  # type: ignore[attr-defined]
    rig.sup.handle_doorbells()
    assert rig.host.typed == []  # nothing asked, nothing typed
    rig.hub.doorbells = lambda host: (_ for _ in ()).throw(RuntimeError("hub down"))  # type: ignore[attr-defined]
    rig.sup.handle_doorbells()  # a missed poll never raises
    rig.host.panes[WIN[E1]] = BUSY
    rig.hub.doorbells = lambda host: [E1]  # type: ignore[attr-defined]
    rig.sup.handle_doorbells()
    assert rig.host.typed == []  # the same pane check: a turn in progress is never typed into


def test_the_runs_poll_loop_asks_for_doorbells_every_second(tmp_path):
    rig = IdRig(tmp_path)
    asked: list[str] = []
    rig.hub.doorbells = lambda host: asked.append(host) or []  # type: ignore[attr-defined]
    t = [0.0]
    rig.sup.await_runs(
        3.0, poll=1.0, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s)
    )
    assert len(asked) >= 3
