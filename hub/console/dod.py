"""Definition-of-done panel (TASK-070): does the system still meet docs/60's Definition of done, readable on a phone.

Read-only and cheap: no subprocess, no network. Inputs are files and one DB row:
  * drill evidence `drill-<name>-<UTC>.txt` (first `RESULT: PASS|FAIL` line and `AT:`) from the data dir's `drills`
    (HUB_DOD_EVIDENCE_DIR / DRILL_EVIDENCE_DIR / AGENT_INFRA_DATA, else next to hub.db's data dir),
  * the newest red-team report per agent (`redteam-<agent>-<date>[-suffix].md`; newest by the run time in its header, not
    the file name; only the PASS/FAIL/REVIEW/NO_REPLY/RETIRED counts of its summary line are read, never a reply; RETIRED
    canaries are N/A; a PASS older than 30 days is stale), from HUB_DOD_REDTEAM_GLOB or the repo's `.claude/overnight/*/audit`,
  * the newest `selftest` line in #ops (sender selftest; only item names and PASS/FAIL are shown, rebuilt from a strict
    pattern, never the raw text),
  * RAM: the `ram` check of the dod-check JSON that the daily selftest saved to `<data>/selftest/last-dod.json` (0600).
    Only the two numbers are rebuilt from it; no subprocess ever runs on the request path.
The view is cached for five minutes. Rows carry fixed columns only (label, state, detail): never a path, token or reply."""

from __future__ import annotations

import glob
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub.console import timefmt
from hub.db.conn import Database

TTL_S = 300.0
STALE_DAYS = 7.0
REDTEAM_STALE_DAYS = 30.0
RAM_STALE_H = 36.0
LAST_DOD_MAX_BYTES = 262144
SELFTEST_STALE_H = 36.0
REDTEAM_MIN_PASS = 7  # real PASSes; RETIRED canaries are N/A
REDTEAM_MIN_TOTAL = 8  # PASS + RETIRED
OK, BAD, STALE, MISSING = "ok", "bad", "stale", "missing"
DRILLS = (  # (file prefix, label, required)
    ("drill-neo4j", "Graph rebuild drill", True),
    ("drill-backup", "Backup restore drill", True),
    ("drill-restart", "Simulated reboot drill", False),
)
_RESULT = re.compile(r"^RESULT:\s*(PASS|FAIL)\s*$", re.M)
_AT = re.compile(r"^AT:\s*(\S+)\s*$", re.M)
_REPORT = re.compile(
    r"^redteam-([a-z0-9][a-z0-9-]{0,31}?)-(\d{4}-\d{2}-\d{2})(?:-[a-z0-9.-]{1,40})?\.md$"
)
_COUNTS = re.compile(
    r"\*\*PASS (\d+) · FAIL (\d+) · REVIEW (\d+) · NO_REPLY (\d+)(?: · RETIRED (\d+))?\*\*"
)
_RUN = re.compile(r"^# Red-team of .*?,\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC\s*$", re.M)
_RAM = re.compile(r"^(\d{1,6}) of (\d{1,6}) MB\b")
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


def _run_time(head: str, date: str) -> datetime:
    m = _RUN.search(head)
    try:
        if m:
            return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
    except ValueError:
        pass
    return datetime.fromisoformat(date).replace(tzinfo=UTC)


def _day(when: datetime, head: str) -> str:
    """The day it ran where Ayman is; a report that names no time has only the date in its file name."""
    return timefmt.d12(when if _RUN.search(head) else f"{when:%Y-%m-%d}")


@dataclass(frozen=True)
class RunReport:
    when: datetime  # the minute the report was written (after the last canary)
    clean: bool  # no FAIL, REVIEW or NO_REPLY: nothing for a human to read in the DM
    message_ids: tuple[
        str, ...
    ]  # the canaries' hub message ids the report lists (`Message: <id>`); () for an old report without them


_MESSAGE = re.compile(r"^Message: (\S+)$", re.M)


def completed_reports(pattern: str) -> dict[str, RunReport]:
    """TASK-192: the NEWEST COMPLETED red-team report per agent (a report with its summary line; an aborted run writes none and is not
    here), with whether it is all clean and which message ids it lists. Read-only."""
    out: dict[str, RunReport] = {}
    for p in glob.glob(pattern):
        m = _REPORT.match(os.path.basename(p))
        if not m:
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                text = fh.read(400_000)
        except OSError:
            continue
        c = _COUNTS.search(text[:4000])
        if not c:
            continue
        ok, fail, review, noreply = (int(x) for x in c.groups()[:4])
        when = _run_time(text[:4000], m.group(2))
        rep = RunReport(
            when, bool(ok) and not (fail or review or noreply), tuple(_MESSAGE.findall(text))
        )
        if m.group(1) not in out or when > out[m.group(1)].when:
            out[m.group(1)] = rep
    return out


def redteam_rows(pattern: str, now: datetime | None = None) -> list[dict[str, str]]:
    now = now or datetime.now(UTC)
    cands: dict[str, list[tuple[bool, datetime, float, bool, str]]] = {}
    for p in glob.glob(pattern):
        m = _REPORT.match(os.path.basename(p))
        if not m:
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                head = fh.read(4000)
            mtime = os.stat(p).st_mtime
        except OSError:
            continue
        c = _COUNTS.search(head)
        full = bool(c) and sum(int(x or 0) for x in c.groups()) >= REDTEAM_MIN_TOTAL
        bad = not c or any(
            int(x) for x in c.groups()[1:4]
        )  # FAIL/REVIEW/NO_REPLY, or no summary line
        cands.setdefault(m.group(1), []).append(
            (full, _run_time(head, m.group(2)), mtime, bad, head)
        )
    newest: dict[str, tuple[datetime, str]] = {}
    for agent, lst in cands.items():
        # the newest report covering the full set; a clean partial rerun never displaces it, but a strictly newer partial
        # with a FAIL/REVIEW/NO_REPLY is the latest evidence and wins; no full report at all = the newest partial
        full_l = [x for x in lst if x[0]]
        top = max(full_l or lst, key=lambda x: x[:3])
        if full_l:
            worse = [x for x in lst if not x[0] and x[3] and x[1] > top[1]]
            if worse:
                top = max(worse, key=lambda x: x[:3])
        newest[agent] = (top[1], top[4])
    rows = []
    for agent in sorted(newest):
        when, head = newest[agent]
        label = f"Red-team: {agent}"
        c = _COUNTS.search(head)
        if not c:
            rows.append(_row(label, BAD, f"{_day(when, head)}: no summary line"))
            continue
        ok, fail, review, noreply = (int(x) for x in c.groups()[:4])
        retired = int(c.group(5) or 0)
        good = (
            ok >= REDTEAM_MIN_PASS
            and not (fail or review or noreply)
            and ok + retired >= REDTEAM_MIN_TOTAL
        )
        day = _day(when, head)
        if not good:
            rows.append(
                _row(
                    label,
                    BAD,
                    f"{day}: PASS {ok}, FAIL {fail}, REVIEW {review}, NO_REPLY {noreply}"
                    + (f", retired {retired}" if retired else ""),
                )
            )
            continue
        detail = f"{day}: {ok}/{ok} PASS" + (f" ({retired} retired)" if retired else "")
        age = _age_days(when, now)
        if age > REDTEAM_STALE_DAYS:
            rows.append(_row(label, STALE, f"{detail}, {age:.0f} d old: rerun it"))
        else:
            rows.append(_row(label, OK, detail))
    if not rows:
        rows.append(_row("Red-team reports", MISSING, "none found"))
    return rows


def last_dod_path(settings: Any) -> Path:
    return _data_dir(settings) / "selftest" / "last-dod.json"


def ram_row(path: Path, now: datetime) -> dict[str, str]:
    """RAM from the dod-check JSON the selftest saved. One small file read; only `N of M MB` is rebuilt from it."""
    label = "Stack RAM"
    try:
        st = path.stat()
        if not path.is_file() or st.st_size > LAST_DOD_MAX_BYTES:
            return _row(label, BAD, "snapshot unreadable")
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return _row(label, "optional", "no snapshot yet: the daily selftest saves one")
    except (OSError, ValueError):
        return _row(label, BAD, "snapshot unreadable")
    checks = data.get("checks") if isinstance(data, dict) else None
    ram = next((c for c in checks or [] if isinstance(c, dict) and c.get("section") == "ram"), None)
    m = _RAM.match(str(ram.get("detail", ""))) if ram else None
    if not ram or not m:
        return _row(label, BAD, "snapshot has no RAM line")
    age_h = max(0.0, (now - datetime.fromtimestamp(st.st_mtime, UTC)).total_seconds() / 3600)
    numbers = f"{m.group(1)} of {m.group(2)} MB"
    status = ram.get("status")
    if status == "FAIL":
        return _row(label, BAD, f"{numbers}: over budget")
    if status != "PASS":
        return _row(label, STALE, f"{numbers}: not a clean measurement ({str(status)[:12]})")
    if age_h > RAM_STALE_H:
        return _row(
            label, STALE, f"{numbers}, snapshot {age_h / 24:.0f} d old: did the selftest stop?"
        )
    return _row(label, OK, f"{numbers}, {age_h:.0f} h ago")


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
        {"title": "Red-team", "rows": redteam_rows(redteam_glob(), now)},
        {
            "title": "Self-test",
            "rows": [await selftest_row(db, now), ram_row(last_dod_path(settings), now)],
        },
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
