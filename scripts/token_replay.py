"""W2-10: what the comms and Brain output caps save, measured by running the real code on real data.

  uv run python scripts/token_replay.py hub --db <COPY of hub.db> [--days 7] --out <dir>
  uv run python scripts/token_replay.py brain --questions <yaml> --out <dir>     (live graph, read only; no Drive)

`hub` replays each agent's inbox, day by day, through fetch_inbox and the two result formats. It works on a copy only (it refuses
the production file) and writes nothing to it beyond opening it. `brain` asks every question with budgets off and on; a read is
served from synthetic text of the note's real size (no Drive, no note text). Output is numbers and agent ids: never message text,
titles or queries."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # hub and brain are imported below

PAGE = 20  # read_inbox's default
STEPS = ("before", "compact", "compact+admission", "+ get_message of every cut one")


def size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode())


def tokens(bytes_: int) -> int:
    return -(-bytes_ // 4)  # brain.usage.estimate_tokens: about 4 characters a token


async def inbox_pass(
    db: Any, agent: str, lo: int, hi: int, *, compact_on: bool, admission_on: bool
) -> dict[str, Any]:
    """Read everything of seq lo..hi addressed to `agent`'s rooms, as read_inbox would answer, page by page."""
    from hub.delivery import admission
    from hub.delivery.inbox import fetch_inbox
    from hub.mcp import compact, tools
    from hub.mcp.output import cap_envelopes

    admission.ON = admission_on
    since, out = lo - 1, {"bytes": 0, "calls": 0, "messages": [], "cut": []}
    while True:
        found = await fetch_inbox(
            db, agent, since=since, room=None, mentions_only=False, limit=PAGE
        )
        found = [e for e in found if e["seq"] <= hi]
        if not found:
            return out
        shown, truncated = cap_envelopes(found)
        rest = {"reactions": [], "more": truncated or len(found) >= PAGE, "marked_read": True}
        if compact_on:
            result = compact.result(shown, me=agent, **rest)
            for env, line in zip(shown, result["messages"], strict=True):
                header = line.split("\n", 1)[0].split(" ")
                if env.get("lite") or any(p.startswith(("body:", "data:")) for p in header):
                    out["cut"].append(env["seq"])
        else:
            result = {"note": tools.MSG_NOTE, "messages": shown, **rest}
        out["bytes"] += size(result)
        out["calls"] += 1
        out["messages"] += shown
        since = shown[-1]["seq"]


async def replay_hub(path: str, days: int) -> dict[str, Any]:
    from hub.db.conn import Database
    from hub.db.migrate import migrate
    from hub.mcp import compact, tools

    db = await Database.open(path)
    try:
        await migrate(db)  # the copy may be older than the code
        agents = [
            r["id"]
            for r in await db.fetchall(
                "SELECT id FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system') ORDER BY id"
            )
        ]
        readers = {
            r["agent_id"]
            for r in await db.fetchall(
                "SELECT DISTINCT agent_id FROM audit_log WHERE action IN"
                " ('mcp.read_inbox','mcp.wait_for_message','mcp.get_history')"
                " UNION SELECT DISTINCT agent_id FROM comms_stats"
            )
        }
        spans = await db.fetchall(
            "SELECT substr(created_at,1,10) AS day, MIN(seq) AS lo, MAX(seq) AS hi, COUNT(*) AS n FROM messages"
            " GROUP BY day ORDER BY day DESC LIMIT ?",
            (days,),
        )
        rows: list[dict[str, Any]] = []
        for span in reversed(spans):
            for agent in agents:
                compact.FORMAT = "full"
                before = await inbox_pass(
                    db, agent, span["lo"], span["hi"], compact_on=False, admission_on=False
                )
                if not before["messages"]:
                    continue
                compact.FORMAT = "compact"
                short = await inbox_pass(
                    db, agent, span["lo"], span["hi"], compact_on=True, admission_on=False
                )
                both = await inbox_pass(
                    db, agent, span["lo"], span["hi"], compact_on=True, admission_on=True
                )
                whole = {e["seq"]: e for e in before["messages"]}
                fetched = [
                    size({"note": tools.MSG_NOTE, "message": whole[s]})
                    for s in both["cut"]
                    if s in whole
                ]
                rows.append({
                    "day": span["day"], "agent": agent, "reads_in_log": agent in readers,
                    "messages": len(before["messages"]), "messages_after": len(both["messages"]), "cut": len(both["cut"]),
                    "calls": before["calls"], "calls_after": both["calls"],
                    STEPS[0]: before["bytes"], STEPS[1]: short["bytes"], STEPS[2]: both["bytes"],
                    STEPS[3]: both["bytes"] + sum(fetched),
                })  # fmt: skip
        measured = [
            dict(r)
            for r in await db.fetchall(
                "SELECT substr(at,1,10) AS day, tool, COUNT(*) AS calls, SUM(bytes) AS bytes, SUM(messages) AS messages"
                " FROM comms_stats GROUP BY day, tool ORDER BY day, tool"
            )
        ]
    finally:
        await db.close()
    compact.FORMAT = "full"
    empty_read = size(
        {
            "note": tools.MSG_NOTE,
            "messages": [],
            "reactions": [],
            "more": False,
            "marked_read": False,
        }
    )
    return {
        "days": [r["day"] for r in reversed(spans)],
        "messages_in_hub": sum(r["n"] for r in spans),
        "rows": rows,
        "fixed": {
            "empty read_inbox result, bytes": empty_read,
            "peek answer, bytes": size({"for_me": 0, "from_ayman": 0, "unread": 0}),
            "compact trust rule added once per session, bytes": len(compact.RULE.encode()),
        },
        "measured_by_the_live_hub (comms_stats, flags as in production)": measured,
    }


def hub_table(report: dict[str, Any]) -> str:
    def line(name: str, rows: list[dict[str, Any]]) -> str:
        sums = [sum(r[s] for r in rows) for s in STEPS]
        cells = " ".join(f"{tokens(v):>10,}" for v in sums)
        saved = " ".join(f"{100 - 100 * v / max(1, sums[0]):>5.0f}%" for v in sums[1:])
        counts = f"{sum(r['messages'] for r in rows):>6} {sum(r['messages_after'] for r in rows):>6} {sum(r['cut'] for r in rows):>6}"
        return f"{name:<34} {counts} {cells}  saved {saved}"

    head = (
        f"{'':<34} {'msgs':>6} {'after':>6} {'cut':>6} {'before':>10} {'compact':>10} {'+admiss.':>10} {'+fetches':>10}"
        "  (tokens ~ bytes/4)"
    )
    rows = report["rows"]
    readers = [r for r in rows if r["reads_in_log"]]
    out = [
        f"days {report['days'][0]}..{report['days'][-1]}: {report['messages_in_hub']} messages",
        "",
        head,
    ]
    out.append(line("ALL recipients, all days", rows))
    out.append(line("agents that read (log), all days", readers))
    out += ["", "per day (agents that read):"]
    out += [
        line(f"  {day}", [r for r in readers if r["day"] == day])
        for day in report["days"]
        if any(r["day"] == day for r in readers)
    ]
    by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in readers:
        by_agent[r["agent"]].append(r)
    out += ["", "per agent per day (agents that read; mean over the days it received anything):"]
    for agent, found in sorted(by_agent.items(), key=lambda kv: -sum(r[STEPS[0]] for r in kv[1])):
        mean = [tokens(sum(r[s] for r in found)) // len(found) for s in STEPS]
        out.append(f"  {agent[:40]:<40} days {len(found)}: " + " -> ".join(f"{v:,}" for v in mean))
    worse = [  # W2-14: fetching every cut message must never cost more than delivering everything whole
        day for day in report["days"]
        if sum(r[STEPS[3]] for r in rows if r["day"] == day) > sum(r[STEPS[0]] for r in rows if r["day"] == day)
    ]  # fmt: skip
    over = sum(r[STEPS[3]] > r[STEPS[0]] for r in rows)
    out += [
        "",
        f"days where fetching every cut message costs more than before: {', '.join(worse) or 'none'}; agent-days: {over} of {len(rows)}",
    ]
    out += ["", *(f"{k}: {v}" for k, v in report["fixed"].items())]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- the Brain


async def replay_brain(questions_file: Path) -> dict[str, Any]:
    from neo4j import AsyncGraphDatabase

    from brain.eval import bench, questions
    from brain.mcp import tools
    from brain.mcp.access import from_introspection
    from brain.mcp.config import BrainMcpSettings
    from brain.mcp.reader import Neo4jReader
    from brain.mcp.source import NullReindexer
    from brain.model import DriveFile
    from brain.usage import estimate_tokens

    s = BrainMcpSettings()
    driver = AsyncGraphDatabase.driver(
        s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_secret()), notifications_min_severity="OFF"
    )
    access = from_introspection(
        {"agent_id": "replay", "tier": "owner", "scopes": ["brain:read", "brain:read_content"]}
    )
    assert access is not None
    rng = random.Random(24)
    try:
        reader = Neo4jReader(driver, s.neo4j_database)
        ids = [n["drive_id"] for n in await reader.corpus(access)]
        notes = {
            i: await reader.pointer(access, i) or {} for i in ids
        }  # size, folder and type are only on the pointer
        known = sorted(int(n["size"]) for n in notes.values() if n.get("size"))
        median = int(statistics.median(known)) if known else 2000

        class Drive:  # what Drive would answer, with synthetic text of the note's real size (a Doc has none: the median)
            def __init__(self) -> None:
                self.texts: dict[str, bytes] = {}

            async def get_file(self, file_id: str) -> Any:
                note = notes[file_id]
                text = self.texts.setdefault(
                    file_id, bench.note_text(rng, int(note.get("size") or median)).encode()
                )
                return DriveFile(
                    drive_id=file_id, name=str(note.get("path") or "n.md").rsplit("/", 1)[-1], mime_type=str(note.get("mime_type") or ""),
                    modified_time=str(note.get("modified_time") or ""), parents=[str(note.get("folder_id"))], size=len(text),
                )  # fmt: skip

            async def download(self, file_id: str) -> bytes:
                return self.texts[file_id]

            async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
                return self.texts[file_id]

        source = Drive()

        def ctx(budgets: bool) -> Any:
            state = SimpleNamespace(reader=reader, source=source, limiter=None, usage=None, budgets=budgets,
                                    search="v1", reindexer=NullReindexer())  # fmt: skip
            request = SimpleNamespace(scope={"brain_access": access, "brain_state": state})
            return SimpleNamespace(request_context=SimpleNamespace(request=request))

        found: list[dict[str, Any]] = []
        failed: dict[str, int] = defaultdict(int)
        for q in questions.load(questions_file):
            row: dict[str, Any] = {}
            for label, budgets in (("v1", False), ("budgets", True)):
                got = await tools.REGISTRY["search_notes"].fn(ctx(budgets), query=q.query)
                row[f"search {label}"] = estimate_tokens(got)
                row[f"hits {label}"] = len(got["results"])
                if label == "v1" and got["results"]:
                    row["top"] = got["results"][0]["drive_id"]
            top = row.pop("top", None)
            for label, budgets in (("v1", False), ("budgets", True)):
                if top is None:
                    continue
                try:
                    got = await tools.REGISTRY["read_note"].fn(ctx(budgets), drive_id=top)
                    row[f"read {label}"] = estimate_tokens(got)
                except Exception as e:  # noqa: BLE001  count by class and status; no titles
                    failed[f"{type(e).__name__} {str(e)[:4].strip(': ')}"] += 1
            found.append(row)
    finally:
        await driver.close()
    return {
        "questions": len(found),
        "notes_in_graph": len(notes),
        "notes_with_a_size": len(known),
        "median_note_bytes": median,
        "reads_that_failed": dict(failed),
        "rows": found,
    }


def brain_table(report: dict[str, Any]) -> str:
    out = [
        f"{report['questions']} questions (eval set: there is no Brain usage log in production), {report['notes_in_graph']} notes, "
        f"median size {report['median_note_bytes']} bytes; reads of the top hit use synthetic text of that note's size",
        "",
        f"{'tokens per call':<16} {'n':>4} {'v1 mean':>8} {'budgets':>8} {'saved':>6}",
    ]  # fmt: skip
    for kind in ("search", "read"):
        pairs = [
            (r[f"{kind} v1"], r[f"{kind} budgets"])
            for r in report["rows"]
            if f"{kind} budgets" in r and f"{kind} v1" in r
        ]
        if pairs:
            a, b = (statistics.fmean(x) for x in zip(*pairs, strict=True))
            out.append(f"{kind:<16} {len(pairs):>4} {a:>8.0f} {b:>8.0f} {100 - 100 * b / a:>5.0f}%")
    for label in ("v1", "budgets"):
        out.append(
            f"hits per search, {label}: {statistics.fmean(r[f'hits {label}'] for r in report['rows']):.1f}"
        )
    out.append(f"reads that failed: {report['reads_that_failed'] or 'none'}")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="what", required=True)
    h = sub.add_parser("hub")
    h.add_argument("--db", type=Path, required=True)
    h.add_argument("--days", type=int, default=7)
    b = sub.add_parser("brain")
    b.add_argument("--questions", type=Path, required=True)
    for s in (h, b):
        s.add_argument("--out", type=Path, required=True)
    a = p.parse_args(argv)
    if a.what == "hub":
        data = Path(
            os.environ.get("AGENT_INFRA_DATA", "~/Library/Application Support/agent-infra")
        ).expanduser()
        if not a.db.is_file() or a.db.resolve().is_relative_to(data.resolve()):
            p.error("--db must be an existing COPY of hub.db, outside the production data folder")
        report = asyncio.run(replay_hub(str(a.db), a.days))
        text = hub_table(report)
    else:
        report = asyncio.run(replay_brain(a.questions))
        text = brain_table(report)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / f"{a.what}.json").write_text(json.dumps(report, indent=1) + "\n")
    (a.out / f"{a.what}.txt").write_text(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
