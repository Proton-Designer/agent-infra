"""The list of what went wrong (ops/incidents.py, phase 7): one writer, kept 90 days and never over 5 MB."""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path

from ops import incidents


def lines(run: Path) -> list[dict]:
    return [json.loads(x) for x in (run / incidents.FILE).read_text().splitlines()]


def old(run: Path, n: int, days: int, what: str = "x") -> None:
    at = incidents.stamp(time.time() - days * 86400)
    row = {"id": "o", "at": at, "key": "a:b", "what": what, "did": "d", "held": None, "by": "t"}
    with (run / incidents.FILE).open("a") as f:
        f.writelines(json.dumps(row) + "\n" for _ in range(n))


def test_a_line_has_its_seven_fields_and_the_file_is_private(tmp_path):
    run = tmp_path / "run"
    line = incidents.add(run.as_posix(), "hub:keeper", "it has not answered", "restarted", True, "keeper")  # fmt: skip
    assert lines(run) == [line]
    assert sorted(line) == ["at", "by", "did", "held", "id", "key", "what"]
    assert (run / incidents.FILE).stat().st_mode & 0o777 == 0o600


def test_lines_over_ninety_days_go_but_the_last_ones_stay_whatever_their_age(tmp_path, monkeypatch):  # fmt: skip
    monkeypatch.setattr(incidents, "KEEP_LAST", 3)
    old(tmp_path, 10, days=91)
    old(tmp_path, 2, days=1, what="new enough")
    incidents.add(str(tmp_path), "a:b", "now", "d", True, "t")
    assert [x["what"] for x in lines(tmp_path)] == ["new enough", "new enough", "now"]


def test_a_clock_a_year_ahead_does_not_empty_the_list(tmp_path, monkeypatch):
    old(tmp_path, 20, days=1)
    real = time.time()
    monkeypatch.setattr(incidents.time, "time", lambda: real + 365 * 86400)
    incidents.add(str(tmp_path), "a:b", "after the jump", "d", True, "t")
    assert len(lines(tmp_path)) == 21  # all of them are among the last KEEP_LAST


def test_a_file_that_is_too_big_keeps_the_newest_and_is_a_new_file(tmp_path, monkeypatch):
    monkeypatch.setattr(incidents, "MAX_BYTES", 3000)
    monkeypatch.setattr(incidents, "TRIM_TO", 2000)
    old(tmp_path, 40, days=0)
    before = (tmp_path / incidents.FILE).stat().st_ino
    incidents.add(str(tmp_path), "a:b", "the newest", "d", True, "t")
    path = tmp_path / incidents.FILE
    assert path.stat().st_size <= 2000 and lines(tmp_path)[-1]["what"] == "the newest"
    assert path.stat().st_ino != before  # a reader sees it and starts over


def test_a_torn_line_does_not_stop_the_writer(tmp_path):
    (tmp_path / incidents.FILE).write_text('{"id": "half')
    incidents.add(str(tmp_path), "a:b", "w", "d", None, "t")
    assert "w" in (tmp_path / incidents.FILE).read_text()


def test_a_writer_frozen_with_the_lock_holds_nobody_up_and_nothing_is_trimmed(tmp_path, monkeypatch):  # fmt: skip
    monkeypatch.setattr(incidents, "KEEP_LAST", 1)
    old(tmp_path, 5, days=91)
    held = os.open(tmp_path / f"{incidents.FILE}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)  # another open file: it conflicts as another program's would
    try:
        t0 = time.monotonic()
        incidents.add(str(tmp_path), "a:b", "written all the same", "d", True, "t")
        assert time.monotonic() - t0 < 3
    finally:
        os.close(held)
    got = lines(tmp_path)
    assert len(got) == 6 and got[-1]["what"] == "written all the same"
    incidents.add(str(tmp_path), "a:b", "now alone", "d", True, "t")  # with the lock again it trims
    assert [x["what"] for x in lines(tmp_path)] == ["written all the same", "now alone"]
