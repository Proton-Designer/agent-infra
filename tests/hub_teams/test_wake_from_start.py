# ruff: noqa: F811
"""TEAM-WAKE-FROM-START: a new team member hears its first message with nobody typing."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hub_teams import dialogs, identity, launcher, screen, supervisor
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
        def type(self, _s, _w, text, **_):
            typed.append(text)

    banner = iter(["  ✉ You've got mail\n" + PROMPT, "  * You've got mail\n" + PROMPT])
    assert supervisor.ring_pane(T(), spec, m, lambda: next(banner)) == "rung"
    someone = iter([PROMPT, "❯ half a li\n  ⏵⏵ bypass permissions on\n"])
    assert supervisor.ring_pane(T(), spec, m, lambda: next(someone)) == "skipped:pane_changed"
    assert typed == [supervisor.DOORBELL_TEXT]


@pytest.mark.guard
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


def _hook():
    spec = importlib.util.spec_from_file_location("hub_hook_nested", launcher.RULES_HOOK_SRC)
    hook = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(hook)  # type: ignore[union-attr]
    return hook


@pytest.mark.parametrize(
    ("above", "inside"),
    [
        ([(9, "sh"), (8, "claude"), (7, "-zsh"), (6, "/x/bin/claude"), (5, "tmux")], True),
        ([(9, "sh"), (8, "claude"), (7, "tmux")], False),  # a member as the supervisor starts it
        ([(9, "claude"), (8, "node"), (7, "Claude"), (6, "claude-hub")], False),  # like names
        ([(9, "bash"), (8, "python3")], False),  # the supervisor's repair
        ([], False),  # ps failed
    ],
)
def test_a_claude_above_our_own_is_told_by_the_processes(monkeypatch, above, inside):
    hook = _hook()
    me = os.getpid()
    rows = [(me, above[0][0] if above else 1, "python3")]
    rows += [(pid, above[i + 1][0] if i + 1 < len(above) else 1, n) for i, (pid, n) in enumerate(above)]  # fmt: skip
    out = "".join(f"{a:5} {b:5} {n}\n" for a, b, n in rows) if above else ""
    monkeypatch.setattr(
        hook.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, "")
    )
    assert hook.inside_another_claude() is inside


def test_two_real_processes_called_claude(tmp_path):
    claude = tmp_path / "claude"
    claude.symlink_to(Path(sys.executable).resolve())
    ask = (
        f"import runpy; h = runpy.run_path({str(launcher.RULES_HOOK_SRC)!r}, run_name='hook'); "
        "print(h['inside_another_claude']())"
    )
    inner = f"import subprocess; subprocess.run([{sys.executable!r}, '-c', {ask!r}])"
    outer = f"import subprocess; subprocess.run([{str(claude)!r}, '-c', {inner!r}])"
    r = subprocess.run([str(claude), "-c", outer], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "True", r.stderr


def test_a_claude_started_from_a_members_shell_does_not_take_its_ring(tmp_path, monkeypatch):
    """31 Dec: `claude --cloud` from a lead's shell, in its home folder, ran the member's own start hook."""
    hook = _hook()
    sent: list[tuple] = []
    monkeypatch.setattr(hook, "call", lambda *a, **k: sent.append(a) or {"agent_id": E1})
    monkeypatch.setenv("HUB_SESSION_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("HUB_TOKEN", "ahk_x")
    monkeypatch.setenv("AGENT_TEAM_AGENT", E1)
    monkeypatch.setenv("TMUX_PANE", "%7")
    for name in ("CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_ENTRYPOINT", "HUB_NODE_RESUME", "HUB_OWN_WAKE", "HUB_WAKE_TYPE"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    sid = "33333333-3333-4333-8333-333333333333"
    start = {"session_id": sid, "cwd": str(tmp_path), "source": "startup"}
    monkeypatch.setattr(hook, "inside_another_claude", lambda: True)
    assert hook.cmd_member_wake(start) == 0
    assert hook.claim_own(sid, str(tmp_path), "ahk_x") == ("none", "")
    assert [c[:2] for c in sent] == [("GET", "/v1/agents/me")]  # asked who, changed nothing
    assert not list((tmp_path / "s").glob("*.session.json"))
    assert not list((tmp_path / "s").glob("*.lock"))
    monkeypatch.setattr(hook, "inside_another_claude", lambda: False)
    assert hook.cmd_member_wake(start) == 0
    assert (tmp_path / "s" / f"{sid}.session.json").exists()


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


BOX = "\n───\n❯ \n───\n  ⏵⏵ bypass permissions on\n"


@pytest.mark.parametrize(
    "line",
    [
        "∷ Login reached its time limit · Please run /login",
        "⎿ API Error: 401 authentication_error · Please run /login",
    ],
)
def test_the_real_login_screen_blocks(line):
    assert screen.blocker("❯ Check your hub inbox\n" + line + BOX) == "login_screen"


@pytest.mark.parametrize(
    "body",
    [
        "⏺ Login expired on eng1 earlier; fine now.",
        "⏺ They said the session belongs to another account",
        "∷ Login reached its time limit · Please run /login\n❯ /login\n⎿ Login successful",
    ],
)
def test_prose_and_a_login_already_redone_do_not_block(body):
    assert screen.blocker(body + BOX) == ""


# captured from the live panes on 2026-12-22 (librarian; the ulm lead), after the Mini's account was switched
CAPTURED = [
    "❯ You are the Brain librarian. Read CLAUDE.md in this folder and follow its startup checklist.\n\n"
    "∷ Login reached its time limit · Please run /login\n\n"
    "∷ Auto now compacts near 400k tokens · /autocompact 1m to opt out\n",
    "  ⎿  1 skill available\n\n⏺ Login reached its time limit · Please run /login\n\n"
    "⏺ Remote Control disconnected — OAuth token unavailable — run /login to\n  restore Remote Control\n",
]


@pytest.mark.parametrize("body", CAPTURED)
def test_captured_logged_out_panes_block(body):
    assert screen.blocker(body + BOX) == "login_screen"
    again = body + "❯ /login\n  ⎿  Login successful\n"
    assert screen.blocker(again + BOX) == ""  # the same screen once logged in again


@pytest.mark.parametrize(
    "when,live", [("2026-12-22T09:00:00Z", False), ("2026-12-22T11:00:00Z", True)]
)
def test_a_replayed_login_error_is_not_a_live_one(tmp_path, monkeypatch, when, live):
    """A resumed session shows the old error again above a healthy prompt: the transcript's time against the newest start decides."""
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    rig.host.claude(E1)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    tr = tmp_path / "t.jsonl"
    tr.write_text(
        json.dumps({"type": "assistant", "error": "authentication_failed", "timestamp": when})
        + "\n"
    )
    started = datetime(2026, 12, 22, 10, tzinfo=UTC).timestamp()
    assert identity.login_live(tr, started) is live
    monkeypatch.setattr(rig.sup, "_transcript", lambda _sid: tr)
    monkeypatch.setattr(identity, "read_record", lambda _d: {"session_id": "s", "at": started})
    rig.host.typed.clear()
    rig.host.panes[WIN[E1]] = CAPTURED[0] + BOX
    rig.sup._doorbells["agent-hub"] = {E1}
    rig.sup.ring_doorbells(spec, "running", {})
    assert (
        bool(rig.host.typed) is not live
    )  # replayed: rung (which is also the probe turn); live: not typed into


def test_with_no_transcript_nobody_can_tell(tmp_path):
    assert identity.login_live(None, 1.0) is None
    assert identity.login_live(tmp_path / "gone.jsonl", 1.0) is None


# the ulm lead's pane, 2026-12-23 (the request above the error replaced): Claude Code's notices follow the error with its glyph
ULM = (
    "❯ (the owner's request)\n  ⎿  1 skill available\n"
    "⏺ Login reached its time limit · Please run /login\n"
    "⏺ Remote Control disconnected — OAuth token unavailable — run /login to\n  restore Remote Control\n"
    '⏺ Stopped watching Artifact: "A report" (connection lost)\n'
    "  new task? /clear to save 162.7k to… · ✔ Update installed · /restart to apply\n"
    "─────────── ulm-lead-1 ─\n❯ \n───────────\n  ⏵⏵ bypass permissions on · 3 shells · ↓ to manage\n"
)


def test_notices_under_the_error_do_not_hide_it():
    assert screen.blocker(ULM) == "login_screen"
    assert screen.blocker(ULM, login_live=False) == ""  # the transcript says it was answered since


def test_a_proven_logout_blocks_even_when_the_screen_no_longer_shows_it():
    assert screen.blocker("⏺ Stopped watching" + BOX, login_live=True) == "login_screen"


def _turns(prompt_at: str, origin: str = "human", extra: list | None = None) -> str:
    user = {
        "type": "user",
        "uuid": "u1",
        "origin": {"kind": origin},
        "timestamp": prompt_at,
        "message": {"content": [{"type": "text", "text": "ship the report"}]},
    }
    fail = {"type": "assistant", "error": "authentication_failed", "timestamp": prompt_at}
    return "".join(json.dumps(x) + "\n" for x in [user, *(extra or []), fail])


def test_only_the_persons_own_untouched_failed_prompt_is_taken(tmp_path):
    tr = tmp_path / "t.jsonl"
    at = "2026-12-22T11:00:00Z"
    tr.write_text(_turns(at))
    assert identity.failed_prompt(tr)[:2] == ("u1", "ship the report")  # type: ignore[index]
    tr.write_text(_turns(at, origin="hook"))
    assert identity.failed_prompt(tr) is None
    worked = {"type": "assistant", "message": {"content": []}}
    tr.write_text(_turns(at, extra=[worked]))
    assert identity.failed_prompt(tr) is None  # it had already done something


@pytest.mark.parametrize("age,sent", [(60, True), (2 * 86400, False)])
def test_a_recent_failed_prompt_is_sent_once_after_the_relaunch_an_old_one_is_only_said(
    tmp_path, monkeypatch, age, sent
):
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    rig.host.claude(E1)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    m = next(x for x in spec.members if x.agent_id == E1)
    at = datetime(2026, 12, 22, 11, tzinfo=UTC).timestamp()
    tr = tmp_path / "t.jsonl"
    tr.write_text(_turns("2026-12-22T11:00:00Z"))
    said: list[str] = []
    monkeypatch.setattr(rig.sup, "_transcript", lambda _sid: tr)
    monkeypatch.setattr(rig.sup, "_login_live", lambda _s, _m: False)  # relaunched: logged in again
    monkeypatch.setattr(
        rig.sup.api, "send_dm", lambda to, text, data=None: said.append(text), raising=False
    )
    mem: dict = {}
    rig.sup._remember_failed(spec, m, mem, "s", at + age)
    rig.host.typed.clear()
    rig.host.panes[WIN[E1]] = PROMPT
    rig.sup.resubmit(spec, m, mem, at + age + 5)
    rig.sup.resubmit(spec, m, mem, at + age + 10)
    assert [t[2] for t in rig.host.typed] == (["ship the report"] if sent else [])
    assert bool(said) is not sent
    for text in said:  # a person reads it: how long ago, never a time as it is stored
        assert f"typed to {E1} {supervisor._span(age)} ago failed" in text
        assert "2026-12-22" not in text


def test_a_span_is_said_in_words():
    said = [supervisor._span(s) for s in (-5, 59 * 60, 119 * 60, 2 * 3600, 47 * 3600, 50 * 3600)]
    assert said == ["0 min", "59 min", "119 min", "2 hours", "47 hours", "2 days"]


def test_a_retyped_prompt_that_fails_again_is_not_typed_again_only_said(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0.0)
    rig = IdRig(tmp_path)
    rig.host.claude(E1)
    spec, _ = rig.reg.load("agent-hub")  # type: ignore[misc]
    m = next(x for x in spec.members if x.agent_id == E1)
    at = datetime(2026, 12, 22, 11, tzinfo=UTC).timestamp()
    tr = tmp_path / "t.jsonl"
    said: list[str] = []
    monkeypatch.setattr(rig.sup, "_transcript", lambda _sid: tr)
    monkeypatch.setattr(rig.sup, "_login_live", lambda _s, _m: False)
    monkeypatch.setattr(
        rig.sup.api, "send_dm", lambda to, text, data=None: said.append(text), raising=False
    )
    mem: dict = {}
    rig.host.typed.clear()
    rig.host.panes[WIN[E1]] = PROMPT
    for n, uid in enumerate(("u1", "u2", "u3")):  # each failure is a NEW turn with the same words
        tr.write_text(_turns("2026-12-22T11:00:00Z").replace('"u1"', f'"{uid}"'))
        rig.sup._remember_failed(spec, m, mem, "s", at + 60 + n * 1800)
        rig.sup.resubmit(spec, m, mem, at + 65 + n * 1800)
    assert [t[2] for t in rig.host.typed] == ["ship the report"]
    assert len(said) == 1 and "failed again" in said[0]
    tr.write_text(
        _turns("2026-12-22T11:00:00Z").replace("ship the report", supervisor.DOORBELL_TEXT)
    )
    rig.sup._remember_failed(spec, m, mem, "s", at + 60)
    assert not mem.get("resubmit") and len(said) == 1
