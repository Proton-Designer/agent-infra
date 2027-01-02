"""The drill's working stand-in for `claude`: its login is the one it started with, and the rows that use it are there."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.breakit import __main__ as drill
from scripts.breakit import member, rows


@pytest.fixture
def made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("AGENT_TEAM_AGENT", "drill-1")
    (tmp_path / "config").mkdir()
    (tmp_path / "settings.json").write_text("{}")

    def make(how: str = "--session-id") -> member.Member:
        return member.Member([how, "s-1", "--settings", str(tmp_path / "settings.json")])

    return tmp_path / "config", make


def test_a_session_keeps_the_login_it_started_with(made) -> None:
    config, make = made
    (config / member.LOGIN).write_text(json.dumps({"id": "first"}))
    old = make()
    assert not old.signed_out()
    (config / member.ENDED).write_text("first\n")
    (config / member.LOGIN).write_text(json.dumps({"loggedIn": True}))  # signed in again
    assert old.signed_out()
    assert not make("--resume").signed_out()


def test_a_turn_without_a_login_answers_nothing_and_says_so(made, capsys) -> None:
    config, make = made
    (config / member.LOGIN).write_text(json.dumps({"id": "first"}))
    (config / member.ENDED).write_text("first\n")
    m = make()
    m._answer = lambda: pytest.fail("it read its inbox")  # type: ignore[method-assign]
    m.turn("hello")
    assert member.EXPIRED in capsys.readouterr().out
    assert json.loads(m.talk.read_text())["error"] == "authentication_failed"
    assert json.loads(m.log_file.read_text())["what"] == "failed"


def test_both_rows_have_a_planted_twin() -> None:
    assert drill.rows is rows
    for key in ("disk-full", "planted-disk-unnamed", "sign-in-expired", "planted-nobody-brought-back"):  # fmt: skip
        assert key in rows.ROWS
