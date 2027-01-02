"""Who reads how much in team rooms and group chats that is not for them: one page of numbers from a READ-ONLY hub.db.

  uv run python scripts/room_reads.py [--db PATH] --admission on|off [--days 7]

A message is FOR an agent by the hub's own rule (admission.FULL_SQL: Ayman's words, a mention, its thread, a directive, a reply to it).
Everything else that the normal inbox read gives it (admission.ADMIT_SQL; with admission off all of it) is not for it. Counted is
what its read cursor has passed since it joined, its own messages left out. Direct messages are not in here.

  given    what the inbox handed it, for it and not, in the compact form: with admission on, what is not for it is a header
  whole    the same messages in full: what the ones not for it would cost if it opened them
  history  get_history calls on that room, and what their answers cost (audit log and comms_stats, paired by agent and moment).
           An answer can hold both kinds, so it stands apart and is in no share

Tokens are characters / 4. Limits: today's memberships and follow settings; a read by a cursor says "handed out", not "looked at";
what a session's hooks or push showed is not in comms_stats. Room and agent names stand in the output: it is for the hub's own people,
not for the repository."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run as a file: find `hub`

from hub.delivery import admission  # noqa: E402
from hub.mcp import compact  # noqa: E402

DEFAULT_DB = Path.home() / "Library/Application Support/agent-infra/hub/hub.db"
PAIR_S = 2.0  # a call's audit row and its size are written one after the other
FIELDS = ("for_n", "other_n", "for_chars", "other_chars", "other_whole", "calls", "call_chars")
SQL = f"""SELECT m.seq, m.id, m.kind, m.sender_id, m.body, m.data, m.thread_root, {admission.FULL_SQL} AS mine,
 {admission.ADMIT_SQL} AS admitted
 FROM messages m JOIN rooms r ON r.id=m.room_id JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me
 WHERE m.room_id=:room AND m.sender_id!=:me AND m.created_at>=:since AND m.created_at>=mem.joined_at AND m.seq<=mem.last_read_seq"""  # noqa: S608  (fixed text)


def envelope(row: sqlite3.Row, room: str) -> dict[str, Any]:
    return {
        "id": row["id"], "seq": row["seq"], "kind": row["kind"], "room": room, "from": {"id": row["sender_id"]},
        "trust": "owner_verified" if row["sender_id"] == "ayman" else "untrusted_peer_content",
        "content": row["body"] or "", "data": json.loads(row["data"]) if row["data"] else None, "thread_root": row["thread_root"],
    }  # fmt: skip


def _at(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def history_calls(db: sqlite3.Connection, since: str) -> dict[tuple[str, str], list[int]]:
    """(room, agent) -> the size of each get_history answer (0 where none was recorded)."""
    sizes: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for r in db.execute("SELECT at, agent_id, bytes FROM comms_stats WHERE tool='get_history' AND at>=? ORDER BY at", (since,)):  # fmt: skip
        sizes[r["agent_id"]].append((_at(r["at"]), r["bytes"]))
    rooms = {r["name"]: r["id"] for r in db.execute("SELECT id, name FROM rooms WHERE name IS NOT NULL")}  # fmt: skip
    out: dict[tuple[str, str], list[int]] = defaultdict(list)
    for r in db.execute("SELECT at, agent_id, target FROM audit_log WHERE action='mcp.get_history' AND at>=? ORDER BY at", (since,)):  # fmt: skip
        at, mine = _at(r["at"]), sizes[r["agent_id"]]
        while mine and mine[0][0] < at:
            mine.pop(0)
        size = mine.pop(0)[1] if mine and mine[0][0] - at <= PAIR_S else 0
        out[rooms.get(r["target"], r["target"]), r["agent_id"]].append(size)
    return out


def measure(db: sqlite3.Connection, since: str, admitted_only: bool) -> list[dict[str, Any]]:
    """One row per room and agent."""
    calls = history_calls(db, since)
    out = []
    members = db.execute(
        "SELECT r.id AS room, COALESCE(r.name, r.id) AS name, EXISTS(SELECT 1 FROM teams t WHERE t.room_id=r.id) AS team, mem.agent_id"
        " FROM rooms r JOIN members mem ON mem.room_id=r.id JOIN agents a ON a.id=mem.agent_id"
        " WHERE r.kind!='dm' AND a.kind NOT IN ('human','system') ORDER BY r.id, mem.agent_id"
    ).fetchall()
    for who in members:
        n: Counter[str] = Counter()
        for row in db.execute(SQL, {"me": who["agent_id"], "room": who["room"], "since": since}):
            if admitted_only and not row["admitted"]:
                continue
            env = envelope(row, who["name"])
            whole = len(compact.render(env, who["agent_id"], whole=True))
            if row["mine"]:
                n.update(for_n=1, for_chars=whole)
                continue
            sent = admission.header_only(env) if admitted_only else env
            n.update(other_n=1, other_chars=len(compact.render(sent, who["agent_id"])), other_whole=whole)  # fmt: skip
        mine = calls.get((who["room"], who["agent_id"]), [])
        n.update(calls=len(mine), call_chars=sum(mine))
        if n.total():
            out.append({"room": who["name"], "team": bool(who["team"]), "agent": who["agent_id"], **{f: n[f] for f in FIELDS}})  # fmt: skip
    return out


def _sum(rows: list[dict[str, Any]], key: str) -> list[tuple[str, Counter[str]]]:
    got: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        got[r[key]].update({f: r[f] for f in FIELDS})
    return sorted(got.items(), key=lambda kv: (-kv[1]["other_chars"], kv[0]))


def _k(chars: int) -> str:
    return f"{chars / 4000:.1f}k"


def _line(name: str, c: Counter[str]) -> str:
    given = c["for_chars"] + c["other_chars"]
    share = f"{100 * c['other_chars'] / given:.0f}%" if given else "-"
    return (f"{name[:34]:34} {c['for_n']:>6} {c['other_n']:>9} {_k(c['for_chars']):>8} {_k(c['other_chars']):>9} {share:>6}"
            f" {_k(c['other_whole']):>8} {c['calls']:>8} {_k(c['call_chars']):>8}")  # fmt: skip


def page(rows: list[dict[str, Any]], days: float, admitted_only: bool, top: int = 12) -> str:
    head = f"{'':34} {'for it':>6} {'not for':>9} {'tokens':>8} {'not for':>9} {'share':>6} {'whole':>8} {'history':>8} {'tokens':>8}"  # fmt: skip
    lines = [f"Reads of the last {days:g} days that were not for the reader (admission {'on' if admitted_only else 'off'})"]  # fmt: skip
    for title, some in (("TEAM ROOMS", [r for r in rows if r["team"]]), ("GROUP CHATS AND CHANNELS", [r for r in rows if not r["team"]])):  # fmt: skip
        by_room, by_agent = _sum(some, "room"), _sum(some, "agent")
        lines += ["", title, head, _line("all", sum((c for _, c in by_room), Counter()))]
        for what, got in (("room", by_room), ("agent", by_agent)):
            lines += [f"by {what}", *(_line(name, c) for name, c in got[:top])]
            if rest := got[top:]:
                lines.append(_line(f"{len(rest)} more", sum((c for _, c in rest), Counter())))
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--admission", choices=("on", "off"), required=True, help="as HUB_ADMISSION stands on the live hub")  # fmt: skip
    a = p.parse_args()
    if not a.db.is_file():
        sys.exit(f"no database at {a.db}")
    db = sqlite3.connect(f"{a.db.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    since = (datetime.now(UTC) - timedelta(days=a.days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip
    print(page(measure(db, since, a.admission == "on"), a.days, a.admission == "on"))


if __name__ == "__main__":
    main()
