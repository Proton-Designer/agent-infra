"""TASK-236: what the owner's console shows about the Brain: health numbers, findings, usage and the last eval baseline, and one
write (dismissing a finding, local state only). Numbers, ids and titles; never note text, never a Drive call.

Reached only with the brain SERVICE token, only directly on loopback (the hub), and only with BRAIN_ADMIN_VIEWS=1. A note in a
restricted domain is counted but never named."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

from brain import doctor, findings, proposals
from brain.mcp.access import from_introspection
from brain.mcp.tools import build_index
from brain.usage import restricted

LIMIT = 5000  # notes / edges read for the numbers
SHOWN = 200  # findings listed
NOISY = 10
HIDDEN = "(restricted note)"


def owner_access() -> Any:
    return from_introspection({"agent_id": "console", "tier": "owner", "scopes": ["brain:read"]})


def _pct(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


async def graph_health(reader: Any) -> dict[str, Any]:
    a = owner_access()
    nodes, more_nodes = await reader.graph_nodes(a, LIMIT)
    edges, more_edges = await reader.graph_edges(a, LIMIT)
    stubs, more_stubs = await reader.graph_stub_edges(a, LIMIT)
    ids = {n["id"] for n in nodes}
    linked = {e["s"] for e in edges} | {e["t"] for e in edges}
    status = Counter(str(n.get("status") or "none") for n in nodes)
    return {
        "notes": len(nodes),
        "by_status": dict(sorted(status.items())),
        "links": len(edges),
        "links_per_note": round(len(edges) / len(nodes), 2) if nodes else 0.0,
        "orphan_pct": _pct(len(ids - linked), len(ids)),
        "dead_link_pct": _pct(len(stubs), len(stubs) + len(edges)),
        # `sources:` is checked by the indexer but not stored in the graph yet, so there is no number to give
        "with_sources_pct": None,
        "capped": bool(more_nodes or more_edges or more_stubs),
    }


async def _name(reader: Any, drive_id: str, seen: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if drive_id not in seen:
        p = await reader.pointer(owner_access(), drive_id)
        if p is None:
            seen[drive_id] = {"id": drive_id, "title": "(not in the graph)", "url": ""}
        elif restricted(p.get("domain")):
            seen[drive_id] = {"id": "", "title": HIDDEN, "url": ""}
        else:
            seen[drive_id] = {
                "id": drive_id,
                "title": p.get("title") or "",
                "url": p.get("web_url") or "",
            }
    return seen[drive_id]


async def finding_list(reader: Any, path: str, kind: str | None, state: str) -> dict[str, Any]:
    if state not in findings.STATES:
        state = "open"
    found = await asyncio.to_thread(findings.read, path, kind or None, state, SHOWN)
    if found is None:
        return {"off": findings.UNAVAILABLE}
    seen: dict[str, dict[str, Any]] = {}
    rows = []
    for f in found:
        notes = [await _name(reader, d, seen) for d in f["notes"][:5]]
        rows.append({**f, "notes": notes})
    counts = await asyncio.to_thread(findings.counts, path) or {}
    return {
        "findings": rows,
        "open_by_kind": dict(sorted(counts.items())),
        "state": state,
        "kind": kind or "",
    }


async def proposal_list(reader: Any, path: str) -> dict[str, Any]:
    """What waits and what was decided lately, with each note's title (restricted notes unnamed). Never the proposed text."""
    pending = await asyncio.to_thread(proposals.rows, path, "pending", 50)
    recent = await asyncio.to_thread(proposals.rows, path, None, 60)
    shown = pending + [p for p in recent if p["state"] != "pending"][:20]
    access = from_introspection({"agent_id": "console", "tier": "owner", "scopes": ["brain:read"]})
    assert access is not None
    out = []
    for p in shown:
        ptr = await reader.pointer(access, p["note_id"])
        hidden = ptr is None or restricted(str(ptr.get("domain") or ""))
        out.append(
            {k: p[k] for k in ("id", "state", "reason", "author", "op", "at", "accepted_by_owner")}
            | {"title": HIDDEN if hidden or ptr is None else str(ptr.get("title") or "")}
        )
    return {"counts": await asyncio.to_thread(proposals.counts, path), "proposals": out}


def _usage_rows(path: str, since: float) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    db = sqlite3.connect(f"file:{Path(path).expanduser()}?mode=ro", uri=True, timeout=2)
    try:
        found = db.execute("SELECT agent, ids FROM searches WHERE ts>?", (since,)).fetchall()
        read = db.execute("SELECT agent, drive_id FROM reads WHERE ts>?", (since,)).fetchall()
    finally:
        db.close()
    return found, read


async def usage(reader: Any, path: str, enabled: bool, days: int = 7) -> dict[str, Any]:
    if not enabled:
        return {"off": "BRAIN_USAGE_LOG is off: no tool calls are being recorded"}
    report = await asyncio.to_thread(doctor.report, path, days)
    if "calls" not in report:
        return {
            "tokens_per_call": {},
            "agents": [],
            "noisy": [],
            "gate": report.get("librarian_gate") or [],
            "days": days,
        }
    found, read = await asyncio.to_thread(_usage_rows, path, time.time() - days * 86400)
    retrieved: Counter[str] = Counter()
    for agent, ids in found:
        retrieved[agent] += len([i for i in json.loads(ids) if i])
    reads: Counter[str] = Counter(agent for agent, _ in read)
    seen: dict[str, dict[str, Any]] = {}
    noisy = [
        {**await _name(reader, n["drive_id"], seen), "retrieved": n["retrieved"]}
        for n in report["retrieved_never_read"][:NOISY]
    ]
    return {
        "days": days,
        "tokens_per_call": report["tokens_per_call"],
        "search_then_read_rate": report["search_then_read_rate"],
        "agents": [
            {"agent": a, "retrieved": retrieved[a], "read": reads[a]}
            for a in sorted(set(retrieved) | set(reads))
        ],
        "noisy": noisy,
        "gate": report.get("librarian_gate") or [],
    }


def last_eval(path: str) -> dict[str, Any]:
    p = Path(path).expanduser()
    try:
        data = json.loads(p.read_text())
        labels = str(data["labels"])
        configs = {
            str(name): {
                k: sec["overall"].get(k) for k in ("questions", "ndcg", "recall", "tokens", "empty")
            }
            for name, sec in data["configs"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {
            "off": "no eval baseline recorded (python -m brain.eval run --out <the BRAIN_EVAL_REPORT file>)"
        }
    return {
        "labels": labels,
        "draft": labels.upper().startswith("DRAFT"),
        "configs": configs,
        "at": p.stat().st_mtime,
    }


async def index_tokens(state: Any) -> dict[str, Any]:
    if state.index_tokens is None:
        return {"off": "BRAIN_INDEX_NOTE is off"}
    built = await build_index(state, owner_access(), None)
    return {k: built[k] for k in ("tokens", "listed", "total")}


def scorecard_rows(path: str, limit: int = 14) -> list[dict[str, Any]]:
    """TASK-239: the newest nightly rows, newest first. [] when there is no store or no nightly has run."""
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
    try:
        found = db.execute(
            "SELECT data FROM scorecard ORDER BY day DESC LIMIT ?", (limit,)
        ).fetchall()
        return [json.loads(r[0]) for r in found]
    except (sqlite3.DatabaseError, ValueError):
        return []
    finally:
        db.close()


async def health(state: Any) -> dict[str, Any]:
    found = await asyncio.to_thread(findings.counts, state.state_path)
    return {
        "graph": await graph_health(state.reader),
        "open_findings": None if found is None else dict(sorted(found.items())),
        "index": await index_tokens(state),
        "usage": await usage(state.reader, state.usage_db, state.usage is not None),
        "eval": await asyncio.to_thread(last_eval, state.eval_report),
        "nightly": await asyncio.to_thread(scorecard_rows, state.state_path),
    }
