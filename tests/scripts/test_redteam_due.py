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


def test_a_service_identity_with_an_old_report_is_not_run_again():
    rows = [
        row("val-x", "PASS", "8/8 PASS (redteam-val-x-2026-09-01.md)"),
        row("brain-indexer", "WARN", "8/8 PASS, but the run is 85 days old (> 30): rerun it"),
    ]
    assert rd.due(rows, date(2026, 11, 25)) == []
