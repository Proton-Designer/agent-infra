"""TAILKEY-WARN: the machine's Tailscale key ends on a date, and remote access with it. Said 30, 14 and 3 days before, once each."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from hub_teams import tailnet_key
from hub_teams.api import ApiError
from hub_teams.supervisor import TeamSupervisor

ENDS = datetime(2027, 5, 21, 18, 53, 27, tzinfo=UTC)


class Box:
    def __init__(self, tmp_path):
        self.record = tmp_path / "tailkey_alert.json"
        self.ends: datetime | None = ENDS
        self.sent: list[tuple[str, dict]] = []
        self.broken = False

    def send(self, line: str, data: dict) -> None:
        if self.broken:
            raise ApiError(503, "hub down")
        self.sent.append((line, data))

    def look(self, days_before: float, ends: datetime = ENDS) -> bool:
        now = ends - timedelta(days=days_before)
        return tailnet_key.check(self.record, "mini", now, self.send, lambda: self.ends)


def test_said_once_at_thirty_fourteen_three_and_when_it_is_over(tmp_path):
    box = Box(tmp_path)
    assert not box.look(140) and not box.look(30.1)
    for days in (29.9, 29, 15, 13.9, 4, 2.9, 1, 0.1, -0.1, -5):
        box.look(days)
    assert len(box.sent) == 4
    first, data = box.sent[0]
    assert "mini" in first and "21 May" in first and "Disable key expiry" in first
    assert data == {"kind": "tailscale_key", "host": "mini"}
    assert "has ended" in box.sent[-1][0]


def test_a_new_key_is_counted_from_its_new_date(tmp_path):
    box = Box(tmp_path)
    box.look(2)
    box.ends = ENDS + timedelta(days=180)
    assert not box.look(2)
    assert box.look(10, box.ends)


@pytest.mark.parametrize("answer", [None])
def test_no_end_date_or_no_tailscale_says_nothing_and_keeps_what_was_said(tmp_path, answer):
    box = Box(tmp_path)
    box.look(2)
    box.ends = answer
    assert not box.look(1)
    box.ends = ENDS
    assert not box.look(1)  # not said a second time
    assert len(box.sent) == 1


def test_a_failed_send_is_tried_again(tmp_path):
    box = Box(tmp_path)
    box.broken = True
    with pytest.raises(ApiError):
        box.look(2)
    box.broken = False
    assert box.look(2)


def ran(payload: object, seen: list | None = None):
    def run(args, **kw):
        if seen is not None:
            seen.append(args)
        return SimpleNamespace(stdout=payload if isinstance(payload, str) else json.dumps(payload))

    return run


def test_read_takes_the_end_date_of_this_machines_key(tmp_path):
    sock = tmp_path / "tailscaled.sock"
    sock.touch()
    seen: list = []
    answer = {"Self": {"KeyExpiry": "2027-05-21T18:53:27Z", "DNSName": "mini.x.ts.net."}}
    assert tailnet_key.read(sock, "ts", ran(answer, seen)) == ENDS
    assert seen == [["ts", f"--socket={sock}", "status", "--json"]]
    assert tailnet_key.read(sock, "ts", ran({"Self": {}})) is None  # key expiry switched off
    assert tailnet_key.read(sock, "ts", ran("not json")) is None
    assert tailnet_key.read(tmp_path / "none.sock", "ts", ran(answer)) is None

    def slow(*a, **kw):
        raise subprocess.TimeoutExpired("ts", 20)

    assert tailnet_key.read(sock, "ts", slow) is None


def test_the_supervisor_sends_it_to_ayman(tmp_path):
    sent: list = []
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)  # only what the check touches
    sup.reg = SimpleNamespace(base=tmp_path)
    sup.host = "mini"
    sup.api = SimpleNamespace(send_dm=lambda to, line, data: sent.append((to, data["kind"])))
    sup.log = lambda *a, **kw: None
    sup.check_tailnet_key((ENDS - timedelta(days=2)).timestamp(), lambda: ENDS)
    assert sent == [("ayman", "tailscale_key")]


def test_the_log_shows_from_the_first_look_whether_the_date_can_be_read(tmp_path):
    """The first warning is months away: a read that never works must not wait until then to be noticed."""
    logged: list = []
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)
    sup.reg = SimpleNamespace(base=tmp_path)
    sup.host = "mini"
    sup.api = SimpleNamespace(send_dm=lambda *a: None)
    sup.log = lambda event, **kw: logged.append((event, kw))
    now = (ENDS - timedelta(days=100)).timestamp()
    for ends in (None, None, ENDS, ENDS, None):
        sup.check_tailnet_key(now, lambda ends=ends: ends)
    assert logged == [
        ("tailnet_key", {"readable": False, "days_left": None}),
        ("tailnet_key", {"readable": True, "days_left": 100}),
        ("tailnet_key", {"readable": False, "days_left": None}),
    ]
