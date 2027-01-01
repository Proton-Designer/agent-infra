"""The supervisor's own log (hub_teams/runtime.py): it grew by 32 MB in four weeks, 99 of 100 lines the same one."""

from __future__ import annotations

import json

import pytest

from hub_teams import runtime


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(runtime, "_last_pass", float("-inf"))
    return tmp_path / "supervisor.log"


def events(path) -> list[tuple[str, int | None]]:
    return [(r["event"], r.get("ms")) for r in map(json.loads, path.read_text().splitlines())]


def test_a_pass_is_a_line_once_a_minute_and_always_when_it_was_slow(log, monkeypatch, capsys):
    t = [1000.0]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: t[0])
    for i in range(21):  # two minutes, a turn every 6 s
        runtime._log("pass", {"rss_mb": 36, "ms": 2500 if i == 3 else 600 + i})
        t[0] += 6
    runtime._log("tick_error", {"error": "x"})  # everything else is always a line
    runtime._log("tick_error", {"error": "x"})
    want = [
        ("pass", 600),
        ("pass", 2500),
        ("pass", 613),
        ("tick_error", None),
        ("tick_error", None),
    ]
    assert events(log) == want
    assert len(capsys.readouterr().out.splitlines()) == len(want)  # the other log gets the same


def test_a_full_log_becomes_the_old_one_and_a_new_one_begins(log, monkeypatch):
    monkeypatch.setattr(runtime, "LOG_MAX_BYTES", 300)
    for i in range(12):
        runtime._log("note", {"ms": i})
    old = log.with_name("supervisor.log.1")
    kept = events(old) + (events(log) if log.exists() else [])
    assert kept[-1] == ("note", 11) and [n for _, n in kept] == list(range(12 - len(kept), 12))
    assert old.stat().st_size < 400
