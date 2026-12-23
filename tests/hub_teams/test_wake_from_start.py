# ruff: noqa: F811
"""TEAM-WAKE-FROM-START: a new team member hears its first message with nobody typing."""

from __future__ import annotations

import pytest

from hub_teams import dialogs, launcher, screen, supervisor
from tests.hub_teams.test_adopted import E1, E2, LEAD
from tests.hub_teams.test_identity import PROMPT, WIN, IdRig

LOGIN = "⏺ Login expired · Please run /login\n❯ \n  ⏵⏵ bypass permissions on\n"
OTHER_ACCOUNT = (
    "⎿ This session belongs to another account\n❯ 1. Continue\n  2. Exit\n  Enter to confirm\n"
)


@pytest.mark.parametrize("pane", [LOGIN, OTHER_ACCOUNT])
def test_a_login_or_account_screen_is_never_typed_into(pane):
    assert screen.blocker(pane)


def test_the_same_words_in_prose_do_not_block():
    pane = 'the docs say "Login expired · Please run /login"\n❯ \n  ⏵⏵ bypass permissions on\n'
    assert dialogs.blocked_screen(pane) == ("", "")
    assert screen.blocker(pane) == ""


def test_a_changing_banner_does_not_hold_the_first_ring_but_typing_does(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    rig.host.claude(E1)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    m = next(x for x in spec.members if x.agent_id == E1)
    typed: list[str] = []

    class T:
        def type(self, _s, _w, text):
            typed.append(text)

    banner = iter(["  ✉ You've got mail\n" + PROMPT, "  * You've got mail\n" + PROMPT])
    assert supervisor.ring_pane(T(), spec, m, lambda: next(banner)) == "rung"
    someone = iter([PROMPT, "❯ half a li\n  ⏵⏵ bypass permissions on\n"])
    assert supervisor.ring_pane(T(), spec, m, lambda: next(someone)) == "skipped:pane_changed"
    assert typed == [supervisor.DOORBELL_TEXT]


def test_members_register_their_wake_at_every_session_start():
    import inspect

    src = inspect.getsource(launcher.render_settings)
    assert "member-wake" in src and '"SessionStart"' in src


def test_the_member_wake_hook_writes_the_node_record_and_registers(tmp_path, monkeypatch):
    import importlib.util

    path = launcher.RULES_HOOK_SRC  # what every member runs
    spec = importlib.util.spec_from_file_location("hub_hook_wake", path)
    hook = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(hook)  # type: ignore[union-attr]
    sent: list[tuple] = []
    monkeypatch.setattr(hook, "call", lambda *a, **k: sent.append(a) or {})
    monkeypatch.setenv("HUB_SESSION_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("HUB_TOKEN", "ahk_x")
    monkeypatch.setenv("AGENT_TEAM_AGENT", E1)
    monkeypatch.setenv("TMUX_PANE", "%7")
    for name in ("CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_ENTRYPOINT", "HUB_NODE_RESUME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("HUB_OWN_WAKE", raising=False)
    monkeypatch.delenv("HUB_WAKE_TYPE", raising=False)
    # after /clear the session id is a new one: each start writes its own record and registers that id
    for sid in ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"):
        assert hook.cmd_member_wake({"session_id": sid, "cwd": str(tmp_path)}) == 0
        assert sent[-1][1] == "/v1/agents/me/wake"
        assert sent[-1][3] == {"wake": {"type": "tmux", "target": {"session_id": sid}}}
        record = (tmp_path / "s" / f"{sid}.session.json").read_text()
        assert '"%7"' in record and E1 in record
    # a real start shows online; the supervisor's repair (no source) never calls a busy member idle
    assert not [c for c in sent if c[1] == "/v1/agents/me/status"]
    hook.cmd_member_wake({"session_id": sid, "cwd": str(tmp_path), "source": "startup"})
    assert sent[-1][1] == "/v1/agents/me/status" and sent[-1][3]["status"] == "idle"


def test_only_members_the_hub_names_are_healed_and_not_again_at_once(tmp_path):
    rig = IdRig(tmp_path)
    for agent in (LEAD, E1, E2):
        rig.host.claude(agent)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    done: list[str] = []
    rig.sup.launcher.register_wake = lambda _s, m, sid: done.append(m.agent_id) or True  # type: ignore[method-assign]
    rig.sup.heal_wakes(spec, [E1], 1000.0)
    rig.sup.heal_wakes(spec, [E1], 1010.0)
    assert done == [E1]
    rig.sup.heal_wakes(spec, [E1], 1000.0 + supervisor.HEAL_EVERY_S)
    assert done == [E1, E1]
    assert not [t for t in rig.host.typed if t[1] == WIN[E1]]  # nothing is typed to heal
