"""SUPERVISOR-MEM: the supervisor swung by GBs because a context-% read loaded a whole transcript (up to 300 MB: 1.9 GB of Python memory per
read, per member, per pass). It reads the end of the file now; and it watches its own memory."""

from __future__ import annotations

import json
import tracemalloc
from pathlib import Path
from typing import Any

from hub_teams import policies, selfwatch
from hub_teams.supervisor import TeamSupervisor

MB = 1024 * 1024


def assistant(ctx: int, model: str = "claude-opus-5-5") -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "model": model,
                "usage": {"input_tokens": ctx, "cache_read_input_tokens": 0},
            },
        }
    )


def junk_line(i: int) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 900}, "i": i})


def big_transcript(path: Path, mb: int, tail: list[str]) -> Path:
    """`mb` MB of ordinary lines, then `tail`."""
    block = "\n".join(junk_line(i) for i in range(1000)) + "\n"  # about 1 MB
    with path.open("w") as f:
        for _ in range(mb):
            f.write(block)
        f.write("\n".join(tail) + "\n")
    return path


def peak_mb(fn) -> tuple[Any, float]:
    policies._memo.clear()
    tracemalloc.start()
    try:
        out = fn()
        return out, tracemalloc.get_traced_memory()[1] / MB
    finally:
        tracemalloc.stop()


def test_a_context_read_of_a_huge_transcript_stays_small_and_right(tmp_path):
    f = big_transcript(tmp_path / "t.jsonl", 150, [assistant(123_000), junk_line(1)])
    (tokens, model), peak = peak_mb(lambda: policies.context_tokens(f))
    assert (tokens, model) == (123_000, "claude-opus-5-5")
    assert peak < 20, (
        f"{peak:.0f} MB of Python memory for a 150 MB transcript (the whole-file read was ~12x the file)"
    )


def test_the_reply_is_found_even_when_it_is_far_from_the_end_and_a_file_without_one_is_bounded(
    tmp_path,
):
    far = tmp_path / "far.jsonl"
    with far.open("w") as f:
        f.write(assistant(77_000) + "\n")
        for i in range(3000):  # ~3 MB of non-replies after it: beyond the first tail
            f.write(junk_line(i) + "\n")
    (tokens, _), _ = peak_mb(lambda: policies.context_tokens(far))
    assert tokens == 77_000
    none = big_transcript(tmp_path / "none.jsonl", 40, [junk_line(1)])
    (answer, peak) = peak_mb(lambda: policies.context_tokens(none))
    assert answer[0] == (0, "")[0] and peak < 100  # capped at TAIL_MAX_BYTES, not 40 MB x 12


def test_an_unchanged_transcript_is_not_read_again_and_a_changed_one_is(tmp_path, monkeypatch):
    f = tmp_path / "m.jsonl"
    f.write_text(assistant(1000) + "\n")
    policies._memo.clear()
    reads = []
    real = policies._tail_lines
    monkeypatch.setattr(policies, "_tail_lines", lambda *a: reads.append(1) or real(*a))
    assert policies.context_tokens(f)[0] == 1000 and policies.context_tokens(f)[0] == 1000
    assert len(reads) == 1  # the second answer came from memory
    with f.open("a") as g:
        g.write(assistant(2000) + "\n")
    assert policies.context_tokens(f)[0] == 2000 and len(reads) == 2


def test_the_supervisor_records_every_pass_alerts_above_the_soft_limit_and_asks_to_leave_above_the_hard_one():
    sup: Any = object.__new__(TeamSupervisor)
    events: list[tuple[str, dict[str, Any]]] = []
    sup._log = lambda e, k: events.append((e, k))
    sup.alert = None
    sup.mem_watch = selfwatch.SelfWatch(
        soft_mb=500, hard_mb=1500, hard_passes=3, min_age_s=0
    )  # (the age guard has its own test)
    sizes = iter([300.0, 600.0, 2000.0, 2000.0, 400.0, 2000.0, 2000.0, 2000.0])
    answers = [sup.watch_self(0.0, rss=lambda: next(sizes)) for _ in range(8)]
    assert answers == [
        False,
        False,
        False,
        False,
        False,
        False,
        False,
        True,
    ]  # three hard passes in a row, not a swing that came back
    assert [k["rss_mb"] for e, k in events if e == "pass"][:3] == [
        300,
        600,
        2000,
    ]  # every pass is recorded
    # said when it crosses the soft limit, not on every pass over it (600 and 2000 are one crossing; back to 400 and up again is a second)
    assert sum(1 for e, _ in events if e == "supervisor_mem_high") == 2
    assert ("supervisor_restart_rss", {"rss_mb": 2000, "limit_mb": 1500}) in events
    assert "Team supervisor is using 2000 MB" in sup.guard_metrics()["alert"]
    sup.mem_watch = selfwatch.SelfWatch()
    sup.watch_self(0.0, rss=lambda: 100.0)
    assert sup.guard_metrics() == {}  # back under the limit: nothing to say


def test_the_rss_reading_is_this_processs_real_resident_memory():
    mb = selfwatch.rss_mb()
    assert 5 < mb < 4000


def test_a_young_process_only_alerts_it_never_restarts_so_a_big_state_cannot_loop():
    w = selfwatch.SelfWatch(soft_mb=500, hard_mb=1500, hard_passes=3, min_age_s=600, born=1000.0)
    for _ in range(10):  # way over the hard limit on every pass, 2 minutes old
        assert w.observe(3000.0, 10.0, now=1000.0 + 120) == "ok"
    assert w.alert and "3000 MB" in w.alert  # it still tells
    assert (
        w.observe(3000.0, 10.0, now=1000.0 + 600) == "restart"
    )  # at 10 minutes the same reading restarts it
    w2 = selfwatch.SelfWatch(soft_mb=500, hard_mb=1500, hard_passes=3, min_age_s=600, born=0.0)
    assert [w2.observe(3000.0, 10.0, now=900.0) for _ in range(3)] == [
        "ok",
        "ok",
        "restart",
    ]  # old enough: after 3 passes


def test_a_transcript_replaced_by_another_file_of_the_same_size_and_mtime_is_read_again(tmp_path):
    import os

    a, b = tmp_path / "a.jsonl", tmp_path / "t.jsonl"
    a.write_text(assistant(1000) + "\n")
    b.write_text(assistant(2000) + "\n")
    assert len(a.read_text()) == len(b.read_text())
    os.utime(a, ns=(10**18, 10**18))
    os.utime(b, ns=(10**18, 10**18))
    policies._memo.clear()
    link = tmp_path / "live.jsonl"
    a.rename(link)
    assert policies.context_tokens(link)[0] == 1000
    link.unlink()
    b.rename(link)  # same path, same size, same mtime: only the inode differs
    assert policies.context_tokens(link)[0] == 2000
