"""`brain doctor` (TASK-216): what the Brain costs and whether it is used, from the local usage log. Numbers and ids only."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

from hub_teams import librarian_gate_log

NOISY = 10


def _pct(values: list[int], q: float) -> int:
    v = sorted(values)
    return v[min(len(v) - 1, int(q * len(v)))] if v else 0


def report(path: str, days: int = 7, clock=time.time) -> dict[str, Any]:
    p = Path(path).expanduser()
    out: dict[str, Any] = {
        "days": days,
        "log": "present" if p.is_file() else "absent",
        "eval": "not present",
    }
    if gate := librarian_gate_log.last(10):  # TASK-227: why the librarian did or did not run
        out["librarian_gate"] = gate
    if not p.is_file():
        return {**out, "note": "no data yet (BRAIN_USAGE_LOG is off or nothing has been called)"}
    since = clock() - days * 86400
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
    try:
        calls = db.execute(
            "SELECT agent, tool, tokens, ts FROM calls WHERE ts>?", (since,)
        ).fetchall()
        searches = db.execute("SELECT ids, read FROM searches WHERE ts>?", (since,)).fetchall()
        reads = {r[0] for r in db.execute("SELECT drive_id FROM reads WHERE ts>?", (since,))}
        try:  # TASK-245; a log written before the table existed has none
            refused = dict(
                db.execute(
                    "SELECT reason, COUNT(*) FROM refusals WHERE ts>? GROUP BY reason ORDER BY reason",
                    (since,),
                ).fetchall()
            )
        except sqlite3.OperationalError:
            refused = {}
    finally:
        db.close()
    if refused:
        out["write_refusals"] = refused
    if not calls:
        return {**out, "note": "no data yet"}
    by_tool: dict[str, list[int]] = {}
    for _, tool, tokens, _ts in calls:
        by_tool.setdefault(tool, []).append(tokens)
    per_agent_day: Counter[tuple[str, str]] = Counter(
        (a, time.strftime("%Y-%m-%d", time.gmtime(ts))) for a, _, _, ts in calls
    )
    agents: dict[str, list[int]] = {}
    for (agent, _day), n in per_agent_day.items():
        agents.setdefault(agent, []).append(n)
    with_hits = [(json.loads(i), json.loads(r)) for i, r in searches]
    with_hits = [x for x in with_hits if x[0]]
    retrieved: Counter[str] = Counter(i for ids, _ in with_hits for i in ids if i)
    noisy = [{"drive_id": i, "retrieved": n} for i, n in retrieved.most_common() if i not in reads][
        :NOISY
    ]
    return {
        **out,
        "calls": len(calls),
        "tokens_per_call": {
            t: {"calls": len(v), "p50": _pct(v, 0.5), "p95": _pct(v, 0.95), "total": sum(v)}
            for t, v in sorted(by_tool.items())
        },
        "calls_per_agent_per_day": {
            a: round(sum(v) / len(v), 1) for a, v in sorted(agents.items())
        },
        "searches": len(searches),
        "search_then_read_rate": round(sum(bool(r) for _, r in with_hits) / len(with_hits), 2)
        if with_hits
        else None,
        "retrieved_never_read": noisy,
    }


def gate_lines(data: dict[str, Any]) -> list[str]:
    rows = data.get("librarian_gate") or []
    return (
        ["librarian gate, last decisions:"]
        + [
            f"  {r.get('at')} {r.get('decision')}: {r.get('reason')}"
            + (f" (x{r['times']}, last {r.get('last_at')})" if r.get("times", 1) > 1 else "")
            for r in rows
        ]
        if rows
        else []
    )


def refusal_lines(data: dict[str, Any]) -> list[str]:
    got = data.get("write_refusals")
    return (
        ["writes refused by the guards: " + ", ".join(f"{k} {n}" for k, n in got.items())]
        if got
        else []
    )


def table(data: dict[str, Any]) -> str:
    lines = [
        f"brain doctor: last {data['days']} days, usage log {data['log']}, eval {data['eval']}"
    ]
    if "calls" not in data:
        note = data.get("note", "no data yet")
        return "\n".join([*lines, note, *refusal_lines(data), *gate_lines(data)])
    lines.append(f"{'tool':<18}{'calls':>7}{'p50 tok':>9}{'p95 tok':>9}{'total':>10}")
    lines += [
        f"{t:<18}{v['calls']:>7}{v['p50']:>9}{v['p95']:>9}{v['total']:>10}"
        for t, v in data["tokens_per_call"].items()
    ]
    lines.append(
        "calls per agent per day: "
        + ", ".join(f"{a} {n}" for a, n in data["calls_per_agent_per_day"].items())
    )
    lines.append(
        f"searches {data['searches']}, followed by a read: {data['search_then_read_rate']}"
    )
    lines += [
        f"  retrieved {n['retrieved']}x, never read: {n['drive_id']}"
        for n in data["retrieved_never_read"]
    ]
    return "\n".join([*lines, *refusal_lines(data), *gate_lines(data)])
