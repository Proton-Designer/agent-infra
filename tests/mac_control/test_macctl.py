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
