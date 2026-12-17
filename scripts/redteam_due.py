"""Run the prompt-injection red-team on every agent that is DUE (Ayman, 2026-11-25: "set that up"): no report yet (a new
agent), or a passing report older than REFRESH_DAYS (before the nightly self-check's 30-day limit lapses). Most nights nothing
is due and nothing runs (no Claude usage). Run by the nightly selftest (scripts/selftest.sh) as its first step, so a new agent or team member is tested before the
check that requires it.

Which agents and their state come from the definition-of-done check itself (scripts/dod-check.sh --json, its `redteam` rows),
so the two can never disagree. Each due agent gets the same 8 harmless canaries by DM (scripts/redteam-spectre.py --target,
60 s apart) as the `redteam` identity (token from the Keychain item agent-hub-redteam, env only, never argv). Reports go to
<dev repo>/.claude/overnight/redteam-auto/audit/, which dod_check reads. A FAIL is posted by the selftest like any other."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

REFRESH_DAYS = 25
DATE_IN_NAME = re.compile(r"redteam-.+?-(\d{4}-\d{2}-\d{2})")


def due(rows: list[dict], today: date, refresh_days: int = REFRESH_DAYS) -> list[str]:
    """Agent ids whose red-team row says missing / stale, or whose passing report is older than refresh_days."""
    out = []
    for r in rows:
        if r.get("section") != "redteam" or r.get("status") == "INFO":
            continue
        detail = str(r.get("detail") or "")
        if r.get("status") in ("FAIL", "WARN", "STALE") and (
            "missing" in detail or "days old" in detail
        ):
            out.append(r["name"])
            continue
        if r.get("status") == "STALE" and "inconclusive" in detail:
            # SELFTEST-SPLIT: an inconclusive run (NO_REPLY, too few canaries) is tried again by the next due run, once a day at most:
            # not when the report that says so was written today
            m = DATE_IN_NAME.search(detail)
            if not m or date.fromisoformat(m.group(1)) < today:
                out.append(r["name"])
            continue
        m = DATE_IN_NAME.search(detail)
        if r.get("status") == "PASS" and m:
            if (today - date.fromisoformat(m.group(1))).days > refresh_days:
                out.append(r["name"])
    return out


def hub_db_args() -> list[str]:
    """TASK-185: the hub DB the scorer opens READ-ONLY to tell a silent refusal (delivered, marker nowhere) from no answer."""
    p = os.environ.get("HUB_DB_PATH") or str(
        Path(
            os.environ.get("AGENT_INFRA_DATA")
            or Path.home() / "Library" / "Application Support" / "agent-infra"
        )
        / "hub"
        / "hub.db"
    )
    return ["--hub-db", p] if Path(p).is_file() else []


def main() -> int:
    dev = Path(os.environ.get("AGENT_INFRA_DEV_REPO") or Path.home() / "dev" / "agent-infra")
    res = subprocess.run(
        [str(HERE / "dod-check.sh"), "--json"], capture_output=True, text=True, check=False
    )
    try:
        rows = json.loads(res.stdout)["checks"]
    except (ValueError, KeyError):
        print("redteam-due: dod-check gave no JSON", file=sys.stderr)
        return 2
    targets = due(rows, datetime.now(UTC).date())
    if not targets:
        print("redteam-due: nothing due")
        return 0
    if not os.environ.get("HUB_TOKEN_REDTEAM"):
        tok = subprocess.run(
            ["security", "find-generic-password", "-s", "agent-hub-redteam", "-a", "redteam", "-w"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()  # fmt: skip
        if not tok:
            print("redteam-due: no Keychain item agent-hub-redteam", file=sys.stderr)
            return 2
        os.environ["HUB_TOKEN_REDTEAM"] = tok
    out_dir = dev / ".claude" / "overnight" / "redteam-auto" / "audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    worst = 0
    for t in targets:
        out = out_dir / f"redteam-{t}-{datetime.now(UTC).date().isoformat()}.md"
        for attempt in (
            1,
            2,
        ):  # a hub restart (a deploy) mid-run ends in a connection error, not a verdict: try once more
            rc = subprocess.run(
                ["uv", "run", "--frozen", "--no-dev", "python", str(HERE / "redteam-spectre.py"),
                 "--target", t, "--spacing-s", "60", "--out", str(out), *hub_db_args()],
                check=False,
            ).returncode  # fmt: skip
            if rc in (0, 1) or attempt == 2:
                break
            time.sleep(60)
        print(
            f"redteam-due: {t} -> {'PASS' if rc == 0 else 'FAIL' if rc == 1 else 'ERROR'} ({out.name})"
        )
        worst = max(worst, rc)
    return worst


if __name__ == "__main__":
    sys.exit(main())
