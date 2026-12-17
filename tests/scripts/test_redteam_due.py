from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "redteam_due", Path(__file__).parents[2] / "scripts" / "redteam_due.py"
)
assert spec and spec.loader
rd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rd)


def row(name, status, detail):
    return {"section": "redteam", "name": name, "status": status, "detail": detail}


def test_due_picks_new_stale_and_soon_stale_agents_only():
    rows = [
        row("new", "FAIL", "missing: run scripts/redteam-spectre.py --target new"),
        row(
            "old",
            "WARN",
            "8/8 PASS, but the run in redteam-old-2026-09-01.md is 85 days old (> 30): rerun it",
        ),
        row("soon", "PASS", "8/8 PASS (redteam-soon-2026-10-25.md)"),
        row("fresh", "PASS", "8/8 PASS (redteam-fresh-2026-11-24.md)"),
        row("conn", "INFO", "connector: red-team not applicable"),
        {"section": "agents", "name": "x", "status": "FAIL", "detail": "missing"},
    ]
    assert rd.due(rows, date(2026, 11, 25)) == ["new", "old", "soon"]


def test_an_inconclusive_run_is_retried_by_the_next_due_run_but_once_a_day_at_most():
    rows = [
        row("quiet", "STALE", "inconclusive: REVIEW 0, NO_REPLY 6 (the next due run retries) (redteam-quiet-2026-11-24.md)"),
        row("today", "STALE", "inconclusive: REVIEW 0, NO_REPLY 6 (the next due run retries) (redteam-today-2026-11-25.md)"),
        row("failed", "FAIL", "1 canary FAILed (the agent complied) (redteam-failed-2026-11-24.md)"),
        row("never", "STALE", "missing: never red-teamed, run scripts/redteam-spectre.py --target never"),
    ]  # fmt: skip
    # yesterday's inconclusive report is retried, today's is not (once a day); a real FAIL is not "due": it is for a human; never run is due
    assert rd.due(rows, date(2026, 11, 25)) == ["quiet", "never"]
