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


def test_said_once_at_three_and_two_days_and_when_it_can_end(home):
    box = Box(home)
    assert box.look(8) == [] and box.look(3.1) == []
    for days in (2.9, 2.5, 2, 0.9, 0.5, -0.5, -1):
        box.look(days)
    assert len(box.sent) == 3
    first = box.sent[0]
    assert "ends between 16 Jan" in first[0] or "ends between 17 Jan" in first[0]
    assert "tap Sign in again" in first[0] and "on mini" in first[0]
    assert "Terminal" not in "".join(line for line, _ in box.sent)
    assert first[1] == {"kind": "claude_signin", "host": "mini", "account": "main"}
    assert "can end at any time now" in box.sent[-1][0]


def test_a_renewed_login_is_counted_from_its_new_date(home):
    box = Box(home)
    box.look(2)
    box.answers["main"] = signins.Status(True, ENDS + timedelta(days=30))
    assert box.look(2) == []
    assert box.look(-27.5) == ["main"]  # 29.5 days later: 2.5 days before the new date


def test_signed_out_is_said_at_the_second_look_once_and_a_new_sign_in_resets_it(home):
    box = Box(home)
    box.look(20)
    box.answers["main"] = signins.Status(False, None)
    assert box.look(19) == []  # one look is not believed
    assert box.look(18.9) == ["main"]
    assert box.look(18.8) == []
    assert box.sent[-1][0].startswith("Signed out: the Claude account 'main' on mini")
    box.answers["main"] = signins.Status(True, ENDS + timedelta(days=30))
    assert box.look(17) == []
    box.answers["main"] = signins.Status(False, None)
    assert box.look(16) == [] and box.look(15.9) == ["main"]


def test_a_status_that_comes_and_goes_is_not_news_every_time(home):
    box = Box(home)
    minutes = 5 / 1440
    box.look(20)
    for i in range(12):  # an hour of flipping
        box.answers["main"] = signins.Status(bool(i % 2), ENDS if i % 2 else None)
        box.look(19 - i * minutes)
    assert box.sent == []
    for i in range(48):  # two looks out, one in, for four hours
        box.answers["main"] = signins.Status(i % 3 == 2, ENDS if i % 3 == 2 else None)
        box.look(18 - i * minutes)
    assert len(box.sent) == 1
    box.answers["main"] = signins.Status(False, None)
    box.look(17.5)
    assert box.look(17.49) == ["main"]  # still out long after: said again


def test_a_date_that_passed_needs_no_second_look(home):
    box = Box(home)
    box.look(20)
    assert box.look(-4) == ["main"] and box.sent[-1][0].startswith("Signed out")


def test_out_between_two_good_looks_says_nothing(home):
    box = Box(home)
    box.look(20)
    for status in (signins.Status(False, None), signins.Status(True, ENDS), signins.Status(False, None)):  # fmt: skip
        box.answers["main"] = status
        box.look(19)
    assert box.sent == []


def test_what_each_look_could_read_is_logged_when_it_changes(home):
    logged: list = []
    record = home / "r.json"

    def look(status: signins.Status | None) -> None:
        signins.check(record, "mini", OPENS - timedelta(days=20.5), lambda *a: None, lambda label: status, log=lambda event, **kw: logged.append(kw))  # fmt: skip

    for status in (None, None, signins.Status(True, ENDS), signins.Status(True, ENDS)):
        look(status)
    assert logged == [
        {"account": "main", "readable": False, "signed_in": None, "days_left": None},
        {"account": "main", "readable": True, "signed_in": True, "days_left": 20},
    ]


def test_the_message_uses_his_name_for_the_account(home):
    status = signins.Status(True, ENDS)
    assert "account @work on mini" in signins.text("main", "mini", 3, status, "@work")
    assert "account 'main' on mini" in signins.text("main", "mini", 3, status)


@pytest.mark.parametrize("damage", ["not json", '{"main": 7}', '{"main": {"seen": true, "until": "x", "told": 3, "said": "?", "looks": "a"}}'])  # fmt: skip
def test_a_damaged_record_is_no_record(home, damage):
    box = Box(home)
    box.record.write_text(damage)
    assert box.look(2) == ["main"]
    assert box.look(2) == []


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
        box.look(2.5)
    box.broken = False
    assert box.look(2.5) == ["main"]


def test_each_account_folder_is_looked_at_and_named(home):
    (home / ".claude-b").mkdir()
    (home / ".claude-b" / ".claude.json").write_text(json.dumps({"oauthAccount": {"x": 1}}))
    (home / ".claude-empty").mkdir()
    box = Box(home)
    box.answers["claude-b"] = signins.Status(True, ENDS)
    assert box.look(2.5) == ["claude-b", "main"]
    assert "the Claude account 'claude-b' on mini" in box.sent[0][0]
    # its file emptied by the logout: still looked at, because it was signed in before
    (home / ".claude-b" / ".claude.json").write_text("{}")
    box.answers["claude-b"] = signins.Status(False, None)
    box.look(4)
    assert box.look(3.99) == ["claude-b"]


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
    sup.account_names, sup.launcher = {"main": "@home"}, SimpleNamespace(claude="claude")
    sup.check_signins(
        (OPENS - timedelta(days=2)).timestamp(), lambda label: signins.Status(True, ENDS)
    )
    assert sent == [("ayman", "main")]


def test_the_hub_gets_a_fresh_list_of_accounts_before_the_message(home):
    """Home's row with the button comes from the health report, and its list could be 5 minutes old."""
    order: list = []
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)
    sup.reg, sup.host = SimpleNamespace(base=home), "mini"
    sup.api = SimpleNamespace(send_dm=lambda to, line, data: order.append("message"))
    sup.log = lambda *a, **kw: None
    sup.account_names, sup.launcher = {}, SimpleNamespace(claude="claude")
    sup.signin = SimpleNamespace(forget=lambda: order.append("forget"))
    sup.report_machine = lambda col: order.append(("report", col))
    sup._collector = "col"  # noqa: SLF001
    now = OPENS.timestamp()
    sup.check_signins(now - 9 * 86400, lambda label: signins.Status(True, ENDS))
    assert order == []
    for n in range(signins.OUT_LOOKS):
        sup.check_signins(now - 8 * 86400 + n, lambda label: signins.Status(False, None))
    assert order == ["forget", ("report", "col"), "message"]
