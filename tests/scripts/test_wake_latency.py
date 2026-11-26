"""W2-9: the latency measurement's report and its limits (the measurement itself takes minutes and is not part of the suite; its
results are recorded in the run folder)."""

from __future__ import annotations

import pytest

from scripts import wake_latency as w


def row(read: int, p50: float | None) -> dict:
    return {
        "sent": 4,
        "read": read,
        "p50_s": p50,
        "p95_s": p50,
        "reached_doorbell_rung": 0,
        "reached_home_card": 0,
    }


def test_the_table_has_each_kind_off_and_on_and_says_never_for_unread():
    off = {k: row(0, None) for k in w.KINDS}
    on = {k: row(4, 12.5) for k in w.KINDS}
    text = w.table(off, on, 20, 4)
    assert "compressed 20x" in text and "4 messages per kind" in text
    for kind in w.KINDS:
        assert f"| {kind} | off | 0/4 | never | never | 0 | 0 |" in text
        assert f"| {kind} | on | 4/4 | 12.5 | 12.5 | 0 | 0 |" in text


@pytest.mark.parametrize(
    "args", [["--scale", "0"], ["--scale", "500"], ["--messages", "0"], ["--messages", "26"]]
)
def test_values_that_would_spoil_the_measurement_are_refused(args):
    with pytest.raises(SystemExit):
        w.main(args)
