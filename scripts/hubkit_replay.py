#!/usr/bin/env python3
"""SCRIPTS P1 proof: tokens of "what is waiting, and where does the team stand" on 10 real cases, MCP tools against the two
foundry scripts. Reads a COPY it makes of hub.db (the source is opened read-only); nothing is marked read or written back.

    python scripts/hubkit_replay.py --db <hub.db> --team agent-hub --out <report.md>

What is counted: the text that lands in the model's context (the tool call and its answer), as characters / 4: an estimate, the
same on both sides. Not counted: the cost of the extra model turn each separate call takes."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.delivery.inbox import fetch_inbox
from hub.mcp import compact
from hub.mcp.output import cap_envelopes
from hub.mcp.teams_tools import STAGE_CAP, STAGE_ORDER
from hub.teams import pipeline

ROOT = Path(__file__).resolve().parents[1]
CASES = 10


def script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), ROOT / "foundry" / name / "run.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tokens(*texts: str) -> int:
    return sum(len(t) for t in texts) // 4


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


async def cases(db: Database, team: str) -> list[tuple[str, int]]:
    """Real moments: each member's inbox as it stood some messages ago (the newest 20 after that point), spread over members."""
    members = [
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL ORDER BY 1",
            (team,),
        )
    ]
    out: list[tuple[str, int]] = []
    for back in (20, 80, 200, 400):
        for me in members:
            r = await db.fetchone(
                "SELECT m.seq FROM members x JOIN messages m ON m.room_id=x.room_id WHERE x.agent_id=? AND m.sender_id!=?"
                " ORDER BY m.seq DESC LIMIT 1 OFFSET ?",
                (me, me, back),
            )
            if r and len(out) < CASES:
                out.append((me, r["seq"]))
    return out


async def replay(path: Path, team: str) -> str:
    triage, standup = script("inbox-triage"), script("standup")
    db = await Database.open(str(path))
    rows = []
    try:
        for me, since in await cases(db, team):
            who = AuthContext(
                me, "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "replay"
            )
            msgs = await fetch_inbox(db, me, since=since, room=None, mentions_only=False, limit=20)
            shown, _ = cap_envelopes(msgs)
            board = await pipeline.list_pipeline(db, who, team)
            listed = [c for st in STAGE_ORDER for c in board["stages"][st][: STAGE_CAP[st]]]
            mcp = tokens(
                dumps({}), dumps(compact.result(shown, me, reactions=[], more=False)),
                dumps({"team": team}), dumps({"counts": board["counts"], "tasks": listed, "truncated": {}}),
            )  # fmt: skip
            full = await pipeline.list_pipeline(db, who, team, include_complete="all")
            short = tokens(
                "scripts/foundry run inbox-triage; scripts/foundry run standup --json "
                + dumps({"team": team}),
                json.dumps(
                    {"ok": True, "unread": len(msgs), "summary": triage.summarize(msgs, me)},
                    indent=1,
                ),
                json.dumps(
                    {"ok": True, "team": team, "lines": standup.lines(full, datetime.now(UTC))},
                    indent=1,
                ),
            )
            rows.append((me, len(msgs), mcp, short))
    finally:
        await db.close()
    total_mcp, total = sum(r[2] for r in rows), sum(r[3] for r in rows)
    lines = [
        f"# hubkit replay: {len(rows)} real cases (team {team}), inbox + pipeline",
        "",
        "Estimated tokens (characters / 4) of the calls and answers that enter the context. MCP = read_inbox (compact) +",
        "list_pipeline; script = inbox-triage + standup. Extra model turns saved are not counted.",
        "",
        "| case | agent | unread | MCP tokens | script tokens |",
        "|---:|---|---:|---:|---:|",
        *(f"| {i} | {r[0]} | {r[1]} | {r[2]} | {r[3]} |" for i, r in enumerate(rows, 1)),
        f"| | **total** | {sum(r[1] for r in rows)} | **{total_mcp}** | **{total}** |",
        "",
        f"Script output is {total * 100 // max(total_mcp, 1)} % of the MCP path. It is a summary: a message that needs its whole"
        " text still costs one more read.",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--team", default="agent-hub")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "hub.db"
        source = sqlite3.connect(f"{Path(a.db).resolve().as_uri()}?mode=ro", uri=True)
        target = sqlite3.connect(copy)
        with target:
            source.backup(target)
        source.close()
        target.close()
        report = asyncio.run(replay(copy, a.team))
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(report)
    print(report)


if __name__ == "__main__":
    main()
