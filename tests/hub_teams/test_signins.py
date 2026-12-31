"""SIGNIN-WARN: Ayman hears that a Claude login ends before it does, once per step, and hears when an account is signed out."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub_teams import signins
from hub_teams.api import ApiError
from hub_teams.supervisor import TeamSupervisor

ENDS = datetime(2027, 1, 20, 2, 55, tzinfo=UTC)
OPENS = ENDS - signins.WINDOW


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


class Box:
    """What the command would answer per account, and what was sent."""

    def __init__(self, home: Path):
        self.record = home / "signin_alert.json"
        self.answers: dict[str, signins.Status | None] = {"main": signins.Status(True, ENDS)}
        self.sent: list[tuple[str, dict]] = []
        self.broken = False

    def send(self, line: str, data: dict) -> None:
        if self.broken:
            raise ApiError(503, "hub down")
        self.sent.append((line, data))

    def look(self, days_before: float) -> list[str]:
        now = OPENS - timedelta(days=days_before)
        return signins.check(self.record, "mini", now, self.send, lambda label: self.answers.get(label))  # fmt: skip


def test_said_once_at_seven_three_one_and_when_it_can_end(home):
    box = Box(home)
    assert box.look(8) == []
    for days in (6.9, 6, 4, 2.9, 2, 0.9, 0.5, -0.5, -1):
        box.look(days)
    assert len(box.sent) == 4
    first = box.sent[0]
    assert "ends between 16 Jan" in first[0] or "ends between 17 Jan" in first[0]
    assert "`claude auth login`" in first[0] and "on mini" in first[0]
    assert first[1] == {"kind": "claude_signin", "host": "mini", "account": "main"}
    assert "can end at any time now" in box.sent[-1][0]


def test_a_renewed_login_is_counted_from_its_new_date(home):
    box = Box(home)
    box.look(2)
    box.answers["main"] = signins.Status(True, ENDS + timedelta(days=30))
    assert box.look(2) == []
    assert box.look(-25) == ["main"]  # 25 days later: 5 days before the new date


def test_signed_out_is_said_once_and_a_new_sign_in_resets_it(home):
    box = Box(home)
    box.look(20)
    box.answers["main"] = signins.Status(False, None)
    assert box.look(19) == ["main"]
    assert box.look(18) == []
    assert box.sent[-1][0].startswith("Signed out: the Claude account 'main' on mini")
    box.answers["main"] = signins.Status(True, ENDS + timedelta(days=30))
    assert box.look(17) == []
    box.answers["main"] = signins.Status(False, None)
    assert box.look(16) == ["main"]


def test_a_date_that_passed_counts_as_signed_out(home):
    box = Box(home)
    box.look(20)
    assert box.look(-4) == ["main"] and box.sent[-1][0].startswith("Signed out")


def test_nothing_is_said_about_an_account_that_was_never_signed_in_or_cannot_be_read(home):
    box = Box(home)
    box.answers["main"] = signins.Status(False, None)
    assert box.look(5) == []
    box.answers["main"] = None
    assert box.look(5) == [] and box.sent == []


def test_a_failed_send_is_tried_again(home):
    box = Box(home)
    box.broken = True
    with pytest.raises(ApiError):
        box.look(5)
    box.broken = False
    assert box.look(5) == ["main"]


def test_each_account_folder_is_looked_at_and_named_in_its_command(home):
    (home / ".claude-b").mkdir()
    (home / ".claude-b" / ".claude.json").write_text(json.dumps({"oauthAccount": {"x": 1}}))
    (home / ".claude-empty").mkdir()
    box = Box(home)
    box.answers["claude-b"] = signins.Status(True, ENDS)
    assert box.look(5) == ["claude-b", "main"]
    assert "`CLAUDE_CONFIG_DIR=~/.claude-b claude auth login`" in box.sent[0][0]
    # its file emptied by the logout: still looked at, because it was signed in before
    (home / ".claude-b" / ".claude.json").write_text("{}")
    box.answers["claude-b"] = signins.Status(False, None)
    assert box.look(4) == ["claude-b"]


def ran(payload: object, seen: list | None = None):
    def run(args, **kw):
        if seen is not None:
            seen.append((args, kw["env"]))
        return SimpleNamespace(stdout=payload if isinstance(payload, str) else json.dumps(payload))

    return run


def test_read_takes_three_fields_and_asks_the_folders_own_login(home, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    answer = {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": "2027-01-20T02:55:00.000Z", "email": "a@b"}  # fmt: skip
    seen: list = []
    assert signins.read("main", "cl", ran(answer, seen)) == signins.Status(True, ENDS)
    assert signins.read("claude-b", "cl", ran(answer, seen)) == signins.Status(True, ENDS)
    assert seen[0][0] == ["cl", "auth", "status", "--json"]
    assert "CLAUDE_CONFIG_DIR" not in seen[0][1] and "ANTHROPIC_API_KEY" not in seen[0][1]
    assert seen[1][1]["CLAUDE_CONFIG_DIR"] == str(home / ".claude-b")


def test_read_says_nothing_when_it_cannot_tell(home):
    assert signins.read("main", "cl", ran("not json")) is None
    assert signins.read("main", "cl", ran({"email": "a@b"})) is None

    def missing(*a, **kw):
        raise FileNotFoundError("cl")

    def slow(*a, **kw):
        raise subprocess.TimeoutExpired("cl", 30)

    assert signins.read("main", "cl", missing) is None
    assert signins.read("main", "cl", slow) is None
    key = {"loggedIn": True, "authMethod": "apiKey", "loginExpiresAt": "2027-01-20T02:55:00Z"}
    assert signins.read("main", "cl", ran(key)) == signins.Status(True, None)


def test_the_supervisor_sends_it_to_ayman(home):
    sent: list = []
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)  # only what the check touches
    sup.reg = SimpleNamespace(base=home)
    sup.host = "mini"
    sup.api = SimpleNamespace(send_dm=lambda to, line, data: sent.append((to, data["account"])))
    sup.log = lambda *a, **kw: None
    sup.check_signins(
        (OPENS - timedelta(days=2)).timestamp(), lambda label: signins.Status(True, ENDS)
    )
    assert sent == [("ayman", "main")]
