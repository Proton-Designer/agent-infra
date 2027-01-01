"""MEMORY-HISTORY: every sample is kept (capped); a warning only when a figure stayed over its line for 15 minutes, once a day."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hub_teams import history
from hub_teams.supervisor import TeamSupervisor

GIB = history.GIB
T0 = datetime(2027, 1, 1, tzinfo=UTC)


def calm(at: datetime, **kw: Any) -> dict[str, Any]:
    s = {"at": at.isoformat(), "mem_total": 16 * GIB, "swap_used": 4 * GIB, "compressor": 4 * GIB,
         "pressure": 1, "procs": 700, "top": [{"name": "Microsoft Edge", "bytes": 4 * GIB}]}  # fmt: skip
    return s | kw


class Run:
    def __init__(self, folder: Path):
        self.folder, self.sent, self.at = folder, [], T0

    def look(self, gap_s: float = 300, **kw: Any) -> bool:
        self.at += timedelta(seconds=gap_s)
        return history.check(self.folder, "mini", calm(self.at, **kw), self.at.timestamp(), lambda line, data: self.sent.append((line, data)))  # fmt: skip


def test_a_line_crossed_for_15_minutes_is_said_once_a_day(tmp_path):
    run = Run(tmp_path)
    for _ in range(2):
        assert not run.look(swap_used=9 * GIB)
    assert run.look(swap_used=9 * GIB)
    assert not run.look(swap_used=9 * GIB)
    line, data = run.sent[0]
    assert "mini" in line and "swap 9.0 GB" in line and "Microsoft Edge 4.0 GB" in line
    assert data == {"kind": "memory_high", "host": "mini"}
    assert run.look(gap_s=86400, swap_used=9 * GIB) is False  # one sample after a day's gap
    run.look(swap_used=9 * GIB)
    assert run.look(swap_used=9 * GIB) and len(run.sent) == 2


def test_a_spike_or_a_figure_that_moves_from_one_to_another_says_nothing(tmp_path):
    run = Run(tmp_path)
    run.look(swap_used=9 * GIB)
    run.look()
    run.look(swap_used=9 * GIB)
    run.look(pressure=2)
    run.look(procs=2000)
    assert run.sent == []


def test_a_figure_that_hovers_on_its_line_is_one_warning_a_day(tmp_path):
    run = Run(tmp_path)
    for i in range(288):  # a day: three samples over, one just under
        run.look(swap_used=int((7.9 if i % 4 == 3 else 8.1) * GIB))
    assert len(run.sent) == 1
    for _ in range(3):  # the next day, still hovering
        run.look(swap_used=9 * GIB)
    assert len(run.sent) == 2


def test_an_hour_of_calm_does_not_make_it_news_again(tmp_path):
    run = Run(tmp_path)
    for _ in range(3):
        run.look(compressor=7 * GIB)
    for _ in range(12):
        run.look()
    for _ in range(3):
        run.look(compressor=7 * GIB)
    assert len(run.sent) == 1


def test_samples_from_before_a_stop_do_not_count(tmp_path):
    run = Run(tmp_path)
    run.look(pressure=4)
    run.look(pressure=4)
    assert not run.look(gap_s=3600, pressure=4)


def test_the_history_keeps_every_line_two_days_then_one_in_five_minutes_for_a_month(tmp_path):
    path = tmp_path / history.FILE
    now = T0 + timedelta(days=40)
    old = [now - timedelta(days=31)]
    thinned = [now - timedelta(days=3) + timedelta(minutes=i) for i in range(10)]
    raw = [now - timedelta(hours=1) + timedelta(minutes=i) for i in range(10)]
    path.write_text(
        "".join(json.dumps(calm(at)) + "\n" for at in old + thinned + raw) + '{"at": "20\n'
    )
    history.thin(path, now)
    kept = [
        datetime.fromisoformat(json.loads(line)["at"]) for line in path.read_text().splitlines()
    ]
    assert kept == [thinned[0], thinned[5], *raw]


def test_a_line_cut_short_is_passed_over(tmp_path):
    run = Run(tmp_path)
    run.look(pressure=4)
    with (tmp_path / history.FILE).open("a") as f:
        f.write('{"at": "20')
    run.look(pressure=4)
    assert run.look(pressure=4) and len(history.tail(tmp_path / history.FILE)) == 3


def test_one_minute_lines_are_said_only_after_ten_minutes_over(tmp_path):
    run = Run(tmp_path)
    said = [run.look(gap_s=60, pressure=4) for _ in range(15)]
    assert said.index(True) == 9  # the tenth line is 9 minutes after the first


def test_lines_that_stopped_coming_are_not_news(tmp_path):
    lines = [calm(T0 + timedelta(minutes=5 * i), pressure=4) for i in range(3)]
    sent: list = []
    assert not history.warn(
        tmp_path, "mini", lines, (T0 + timedelta(hours=2)).timestamp(), lambda *a: sent.append(a)
    )
    assert history.warn(
        tmp_path, "mini", lines, (T0 + timedelta(minutes=11)).timestamp(), lambda *a: sent.append(a)
    )


def test_a_sample_holds_numbers_and_names_only(tmp_path):
    collector: Any = SimpleNamespace(
        collect=lambda: {
            "mem_total": 16 * GIB,
            "memory": {"compressed": GIB},
            "swap": {"used": 2 * GIB},
            "disk": {"free": 3 * GIB},
            "load": [1.5, 1, 1],
            "pressure": 1,
        },  # fmt: skip
        run=lambda args: "1 100 /usr/bin/thing --secret=abc\n",
    )
    s = history.sample(collector, T0, count=lambda: 42)
    assert (s["compressor"], s["swap_used"], s["disk_free"], s["load"], s["procs"]) == (GIB, 2 * GIB, 3 * GIB, 1.5, 42)  # fmt: skip
    assert "secret" not in json.dumps(s)


def test_the_supervisor_keeps_a_sample_of_this_machine(tmp_path):
    sent: list = []
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)  # only what the check touches
    sup.reg = SimpleNamespace(base=tmp_path)
    sup.host, sup.clock = "mini", lambda: T0.timestamp()
    sup.api = SimpleNamespace(send_dm=lambda to, line, data: sent.append(to))
    sup.log = lambda *a, **kw: None
    collector: Any = SimpleNamespace(collect=lambda: {}, run=lambda args: "")
    sup.check_memory(collector)
    assert json.loads((tmp_path / history.FILE).read_text())["at"].startswith("2027-01-01")
