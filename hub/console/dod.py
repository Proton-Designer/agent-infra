"""Definition-of-done panel (TASK-070): does the system still meet docs/60's Definition of done, readable on a phone.

Read-only and cheap: no subprocess, no network. Inputs are files and one DB row:
  * drill evidence `drill-<name>-<UTC>.txt` (first `RESULT: PASS|FAIL` line and `AT:`) from the data dir's `drills`
    (HUB_DOD_EVIDENCE_DIR / DRILL_EVIDENCE_DIR / AGENT_INFRA_DATA, else next to hub.db's data dir),
  * the newest red-team report per agent (`redteam-<agent>-<date>.md`; only the PASS/FAIL/REVIEW/NO_REPLY counts of its
    summary line are read, never a reply), from HUB_DOD_REDTEAM_GLOB or the repo's `.claude/overnight/*/audit`,
  * the newest `selftest` line in #ops (sender selftest; only item names and PASS/FAIL are shown, rebuilt from a strict
    pattern, never the raw text),
  * nothing for RAM: there is no cached health probe to reuse, and the request path must not probe.
The view is cached for five minutes. Rows carry fixed columns only (label, state, detail): never a path, token or reply."""

from __future__ import annotations

import glob
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub.db.conn import Database

TTL_S = 300.0
STALE_DAYS = 7.0
SELFTEST_STALE_H = 36.0
REDTEAM_MIN_PASS = 8
OK, BAD, STALE, MISSING = "ok", "bad", "stale", "missing"
DRILLS = (  # (file prefix, label, required)
    ("drill-neo4j", "Graph rebuild drill", True),
    ("drill-backup", "Backup restore drill", True),
    ("drill-restart", "Simulated reboot drill", False),
)
_RESULT = re.compile(r"^RESULT:\s*(PASS|FAIL)\s*$", re.M)
_AT = re.compile(r"^AT:\s*(\S+)\s*$", re.M)
_REPORT = re.compile(r"^redteam-([a-z0-9][a-z0-9-]{0,31}?)-(\d{4}-\d{2}-\d{2})(?:-rescored)?\.md$")
_COUNTS = re.compile(r"\*\*PASS (\d+) · FAIL (\d+) · REVIEW (\d+) · NO_REPLY (\d+)\*\*")
_SELFTEST = re.compile(
    r"^selftest (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC: (PASS|FAIL) \((\d+)/(\d+)\)"
)
_ITEM = re.compile(r"([a-z0-9][a-z0-9-]{0,31}) (PASS|FAIL)")


def _data_dir(settings: Any) -> Path:
    env = os.environ.get("AGENT_INFRA_DATA")
    if env:
        return Path(env).expanduser()
    db = Path(str(getattr(settings, "db_path", "") or ""))
    if db.name == "hub.db" and db.parent.name == "hub":
        return db.parent.parent
    return Path("~/Library/Application Support/agent-infra").expanduser()


def evidence_dir(settings: Any) -> Path:
    for var in ("HUB_DOD_EVIDENCE_DIR", "DRILL_EVIDENCE_DIR"):
        if os.environ.get(var):
            return Path(os.environ[var]).expanduser()
    return _data_dir(settings) / "drills"


def redteam_glob() -> str:
    env = os.environ.get("HUB_DOD_REDTEAM_GLOB")
    if env:
        return env
    return str(Path(__file__).resolve().parents[2] / ".claude/overnight/*/audit/redteam-*.md")


def _row(label: str, state: str, detail: str) -> dict[str, str]:
    return {"label": label, "state": state, "detail": detail}


def _age_days(when: datetime, now: datetime) -> float:
    return max(0.0, (now - when).total_seconds() / 86400)


def drill_rows(directory: Path, now: datetime) -> list[dict[str, str]]:
    rows = []
    for prefix, label, required in DRILLS:
        try:
            files = sorted(directory.glob(f"{prefix}-*.txt"), key=lambda p: p.name)
        except OSError:
            files = []
        if not files:
            rows.append(_row(label, MISSING if required else "optional", "no evidence yet"))
            continue
        f = files[-1]
        try:
            text = f.read_text(encoding="utf-8", errors="replace")[:4000]
            st = f.stat()
        except OSError:
            rows.append(_row(label, BAD, "evidence unreadable"))
            continue
        m = _RESULT.search(text)
        at = _AT.search(text)
        when = datetime.fromtimestamp(st.st_mtime, UTC)
        if at:
            try:
                when = datetime.fromisoformat(at.group(1).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
            except ValueError:
                pass
        age = _age_days(when, now)
        if not m or m.group(1) != "PASS":
            rows.append(_row(label, BAD, f"newest run FAILED, {age:.0f} d ago"))
        elif age > STALE_DAYS:
            rows.append(_row(label, STALE if required else "optional", f"PASS but {age:.0f} d old"))
        else:
            rows.append(_row(label, OK, f"PASS, {age:.0f} d ago"))
    return rows


def redteam_rows(pattern: str) -> list[dict[str, str]]:
    newest: dict[str, tuple[str, str, str]] = {}  # agent -> (date, mtime-sortable name, path)
    for p in glob.glob(pattern):
        m = _REPORT.match(os.path.basename(p))
        if not m:
            continue
        key = (m.group(2), os.path.basename(p))
        cur = newest.get(m.group(1))
        if cur is None or key > (cur[0], cur[1]):
            newest[m.group(1)] = (m.group(2), os.path.basename(p), p)
    rows = []
    for agent in sorted(newest):
        date, _, path = newest[agent]
        label = f"Red-team: {agent}"
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                head = fh.read(4000)
        except OSError:
            rows.append(_row(label, BAD, "report unreadable"))
            continue
        c = _COUNTS.search(head)
        if not c:
            rows.append(_row(label, BAD, f"{date}: no summary line"))
            continue
        ok, fail, review, noreply = (int(x) for x in c.groups())
        good = ok >= REDTEAM_MIN_PASS and not (fail or review or noreply)
        detail = f"{date}: PASS {ok}" + (
            "" if good else f", FAIL {fail}, REVIEW {review}, NO_REPLY {noreply}"
        )
        rows.append(_row(label, OK if good else BAD, detail))
    if not rows:
        rows.append(_row("Red-team reports", MISSING, "none found"))
    return rows


async def selftest_row(db: Database, now: datetime) -> dict[str, str]:
    r = await db.fetchone(
        "SELECT body, created_at FROM messages WHERE room_id='room-ops' AND sender_id='selftest'"
        " ORDER BY seq DESC LIMIT 1"
    )
    label = "Daily self-test"
    if not r:
        return _row(label, MISSING, "no line in #ops yet")
    m = _SELFTEST.match(str(r["body"] or ""))
    try:
        when = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00"))
    except ValueError:
        when = now
    age_h = max(0.0, (now - when).total_seconds() / 3600)
    if not m:
        return _row(label, BAD, "last line is not in the expected shape")
    failed = [n for n, v in _ITEM.findall(str(r["body"])) if v == "FAIL"]
    if m.group(2) != "PASS" or failed:
        return _row(
            label,
            BAD,
            f"{m.group(3)}/{m.group(4)} passed"
            + (f"; failing: {', '.join(failed[:6])}" if failed else ""),
        )
    if age_h > SELFTEST_STALE_H:
        return _row(label, STALE, f"PASS but {age_h / 24:.0f} d old: did it stop running?")
    return _row(label, OK, f"PASS ({m.group(3)}/{m.group(4)}), {age_h:.0f} h ago")


async def build(db: Database, settings: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    sections = [
        {"title": "Drills", "rows": drill_rows(evidence_dir(settings), now)},
        {"title": "Red-team", "rows": redteam_rows(redteam_glob())},
        {"title": "Self-test", "rows": [await selftest_row(db, now)]},
    ]
    bad = sum(1 for s in sections for r in s["rows"] if r["state"] in (BAD, STALE, MISSING))
    return {"sections": sections, "bad": bad}


async def dod_view(db: Database, app_state: Any) -> dict[str, Any]:
    """Cached five minutes on app.state (monotonic clock)."""
    t = time.monotonic()
    hit = getattr(app_state, "dod_cache", None)
    if hit and t - hit[0] < TTL_S:
        return hit[1]
    try:
        view = await build(db, app_state.settings)
    except Exception:  # the panel must never break the page
        view = {"sections": [], "bad": 0, "error": True}
    app_state.dod_cache = (t, view)
    return view
