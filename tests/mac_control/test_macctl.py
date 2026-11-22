"""macctl step grammar and output budget (no driver calls: the driver is stubbed)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[2] / "mac-control" / "bin" / "macctl"


def load():
    loader = importlib.machinery.SourceFileLoader("macctl", str(PATH))
    spec = importlib.util.spec_from_loader("macctl", loader)
    assert spec is not None
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def test_step_grammar_maps_to_driver_steps_with_post_action_wait_none():
    m = load()
    assert m.parse_step("click:button:7") == {
        "click": {"role": "AXButton", "name": "7", "post_action_wait": "none"}
    }
    assert m.parse_step("click:any:OK")["click"] == {"name": "OK", "post_action_wait": "none"}
    assert m.parse_step("type:textarea:a:b c") == {
        "type_text": {"role": "AXTextArea", "text": "a:b c"}
    }
    assert m.parse_step("set:textfield:Email:a@b.c") == {
        "set_value": {"role": "AXTextField", "name": "Email", "value": "a@b.c"}
    }
    assert m.parse_step("key:a:cmd+shift") == {
        "press_key": {"key": "a", "modifiers": ["cmd", "shift"]}
    }
    assert m.parse_step("hotkey:cmd+n") == {"hotkey": {"keys": ["cmd", "n"]}}
    assert m.parse_step("expect:Thanks") == {"expect": {"text": "Thanks"}}
    with pytest.raises(SystemExit):
        m.parse_step("shout:loudly")


def test_do_prints_a_compact_result_and_caps_the_diff(monkeypatch, capsys):
    m = load()
    seen = {}

    def fake_call(tool, args=None, timeout=90):
        seen[tool] = args
        if tool == "run_steps":
            return {
                "ok": True,
                "steps": [{"index": 0, "tool": "click", "ok": True, "message": "x" * 5000}],
                "observation": {"state": {"tree_diff": "~ row\n" * 2000}},
            }
        raise AssertionError(tool)

    monkeypatch.setattr(m, "call", fake_call)
    m.cmd_do(["Calculator", "click:button:7", "--fg"])
    out = capsys.readouterr().out
    assert len(out) < m.CAP + 200 and "x" * 50 not in out  # step messages only shown on failure
    a = seen["run_steps"]
    assert a["delivery_mode"] == "foreground" and a["observe"]["include_screenshot"] is False
    assert a["steps"][0]["click"]["post_action_wait"] == "none"


def test_apps_lists_only_running_apps(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(
        m,
        "call",
        lambda *a, **k: {
            "apps": [
                {"name": "Finder", "pid": 1, "running": True},
                {"name": "Pages", "pid": 0, "running": False},
            ]
        },
    )
    m.cmd_apps([])
    assert capsys.readouterr().out == "Finder 1\n"


def test_session_label_is_per_controller_and_sanitised(monkeypatch):
    monkeypatch.delenv("MACCTL_SESSION", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    assert load().SESSION == "macctl"
    monkeypatch.setenv("TMUX_PANE", "%12")
    assert load().SESSION == "macctl-12"  # one agent per tmux pane: no shared tokens
    monkeypatch.setenv("MACCTL_SESSION", "eng2 /../x;rm")
    assert load().SESSION == "eng2..xrm"


def test_a_second_controller_fails_clearly_instead_of_interleaving(monkeypatch, tmp_path, capsys):
    import fcntl
    import os

    monkeypatch.setenv("MACCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MACCTL_LOCK_WAIT_S", "0.3")
    monkeypatch.setenv("MACCTL_SESSION", "agent-b")
    m = load()
    (tmp_path / "owner.json").write_text('{"label": "agent-a", "at": 0}')
    fd = os.open(tmp_path / "desktop.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # agent-a is mid-action
    try:
        with pytest.raises(SystemExit) as e, m.Desktop():
            pass
        assert "desktop busy" in str(e.value) and "agent-a" in str(e.value)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    with m.Desktop():  # free again
        pass


def test_a_different_controller_acting_recently_is_noted(monkeypatch, tmp_path, capsys):
    import time

    monkeypatch.setenv("MACCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MACCTL_SESSION", "agent-b")
    m = load()
    (tmp_path / "owner.json").write_text(f'{{"label": "agent-a", "at": {time.time() - 5}}}')
    with m.Desktop():
        pass
    assert "controller agent-a acted" in capsys.readouterr().out
    with m.Desktop():  # now it is our own record: silent
        pass
    assert capsys.readouterr().out == ""


def _web_stub(m, monkeypatch, *, email_replace_works: bool, checked: str = "false"):
    """A fake browser: one email textbox and one checkbox, driven through the real helpers."""
    state = {"email": "", "checked": checked, "typed": []}

    def fake_call(tool, args=None, timeout=90):
        a = args or {}
        if tool == "get_browser_state":
            q = a.get("query", "")
            rows = []
            if "Email" in q:
                rows.append(
                    {
                        "ref": "p1:0",
                        "role": "textbox",
                        "name": "Email",
                        "value": state["email"] or None,
                    }
                )
            if "agree" in q:
                rows.append(
                    {
                        "ref": "p1:1",
                        "role": "checkbox",
                        "name": "I agree",
                        "states": {"checked": state["checked"]},
                    }
                )
            return {"status": "ok", "refs": rows}
        if tool == "browser_type":
            state["typed"].append(a["replace"])
            if a["replace"] and not email_replace_works:
                return {"status": "ok"}  # silently ignored: the measured type=email behaviour
            state["email"] = a["text"] if a["replace"] else state["email"] + a["text"]
            return {"status": "ok"}
        if tool == "browser_click":
            state["checked"] = "true" if state["checked"] == "false" else "false"
            return {"status": "ok"}
        raise AssertionError(tool)

    monkeypatch.setattr(m, "call", fake_call)
    return state


ST = {"pid": 1, "window_id": 2, "target_id": "t", "tab_id": "b"}


def test_web_type_falls_back_when_replace_is_silently_ignored(monkeypatch):
    m = load()
    state = _web_stub(m, monkeypatch, email_replace_works=False)
    r = {"ref": "p1:0", "role": "textbox", "name": "Email"}
    assert m.web_set_text(ST, r, "a@b.c") == "a@b.c"
    assert state["typed"] == [True, False]  # tried replace, saw it empty, inserted, verified


def test_web_type_fails_loudly_when_the_value_never_lands(monkeypatch):
    m = load()
    _web_stub(m, monkeypatch, email_replace_works=False)
    monkeypatch.setattr(
        m, "_read_back", lambda st, r: {"role": "textbox", "name": "Email", "value": "wrong"}
    )
    with pytest.raises(SystemExit, match="reads 'wrong'"):
        m.web_set_text(ST, {"ref": "p1:0", "role": "textbox", "name": "Email"}, "a@b.c")


def test_web_fill_checkbox_state_is_a_string_not_a_bool(monkeypatch, capsys):
    m = load()
    state = _web_stub(m, monkeypatch, email_replace_works=True, checked="false")
    monkeypatch.setattr(m, "web_state", lambda fresh=False: ST)
    m.cmd_web(["fill", "I agree=on"])
    assert state["checked"] == "true" and "I agree = on" in capsys.readouterr().out
    m.cmd_web(["fill", "I agree=on"])  # already on: must not toggle it off
    assert state["checked"] == "true"


def test_web_resolve_reports_ambiguity_with_candidates(monkeypatch):
    m = load()
    rows = [
        {"ref": f"p1:{i}", "role": "button", "name": f"Save {i}", "visibility": "in_viewport"}
        for i in range(3)
    ]
    monkeypatch.setattr(m, "call", lambda *a, **k: {"status": "ok", "refs": rows})
    with pytest.raises(SystemExit, match="3 matches"):
        m.web_resolve(ST, "Save")
    assert m.web_resolve(ST, "p9:1")["ref"] == "p9:1"  # a literal ref passes through
