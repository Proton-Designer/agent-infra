"""Speed and size on the System page: the nightly line of numbers as a person reads it; what was not measured is "not known"."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hub.console import speed
from ops import measure
from tests.console.test_console import fake_probe, login

FULL = {
    "day": "2026-12-31",
    "delivery_s": {"n": 1231, "half": 8.1, "nine_of_ten": 451.4, "unread": 14},
    "refusals": {"n": 2902, "why": {"revoked": 2902}},
    "stood_still": {"longest_ms": 1240, "over_1s": 2},
    "answers_ms": {"ready": 1.5, "agents": 42.4, "rooms": None},
    "sizes_mb": {"database": 88.9},
    "memory_mb": {"hub+brain": 361},
    "memory_each_mb": {"hub": 154, "neo4j": 96, "<b>": 900},
    "supervisor_ms": {"half": 514.0},
    "slow_database": {"n": 3},
    "hub_start_s": {"longest_s": 4.2},
}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    return tmp_path / "data" / "measures.jsonl"


def view():
    return speed.speed_view(SimpleNamespace(db_path="x"))


def test_a_day_reads_in_plain_numbers_and_gaps_say_not_known(data):
    assert view() == []
    measure.keep(data, {"day": "2026-12-30", "delivery_s": None, "answers_ms": {"ready": None}})
    measure.keep(data, FULL)  # the writer and the reader agree on the file
    new, old = view()
    assert new == {
        "day": speed.timefmt.md12("2026-12-31"), "half": "8 s", "most": "8 min", "unread": "14", "answer": "42 ms",
        "still": "1.2 s", "refused": "2,902", "database": "89 MB", "memory": "361 MB",
        "start": "4 s", "turn": "514 ms", "slow": "3", "largest": "hub 154 MB",
    }  # fmt: skip
    assert set(old.values()) == {speed.timefmt.md12("2026-12-30"), "not known"}


def test_wrong_lines_are_left_out_and_wrong_values_are_not_shown(data):
    wrong = [
        "{", "[]", "3", '{"day": 5}', '{"day": "<b>x</b>"}', '{"day": "2027-1-5"}',
        json.dumps({**FULL, "sizes_mb": {"database": "<script>"}, "refusals": [1], "stood_still": {"longest_ms": True}, "memory_mb": {"hub+brain": -4}}),
    ]  # fmt: skip
    data.write_text("\n".join(wrong))
    (only,) = view()
    assert {only[k] for k in ("database", "refused", "still", "memory")} == {"not known"}
    data.write_text("x" * (speed.MAX_BYTES + 1))
    assert view() == []


def test_the_last_two_weeks_newest_first(data):
    for d in range(1, 31):
        measure.keep(data, {"day": f"2026-11-{d:02}"})
    got = [r["day"] for r in view()]
    assert got == [speed.timefmt.md12(f"2026-11-{d:02}") for d in range(30, 16, -1)]


@pytest.mark.parametrize(
    ("value", "said"), [(0, "0 s"), (89, "89 s"), (90, "2 min"), (5400, "1.5 h"), (None, "not known")]
)  # fmt: skip
def test_seconds(value, said):
    assert speed.seconds(value) == said


async def test_the_system_page_shows_it(hub, data):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    assert "Nothing measured yet" in (await c.get("/dashboard/security")).text
    measure.keep(data, FULL)
    html = (await c.get("/dashboard/security")).text
    block = html.split('id="speed"', 1)[1].split("</section>", 1)[0]
    assert "<td>2,902</td>" in block and "<td>8 min</td>" in block
