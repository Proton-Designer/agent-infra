"""`brain nightly` (TASK-239, spec §4 nightly and §8.6), only with BRAIN_NIGHTLY=1: compare a from-Drive rebuild (in memory) with
the live graph, run every detector, keep one row of health numbers per day, and tell Ayman when a trend crosses a line.

Reads Drive (readonly) and the graph; writes only findings and the scorecard row in the indexer's state db. Numbers and drive ids
only: no titles, no text, no model."""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from typing import Any

from brain import detectors, doctor, findings, index_note, rebuild_diff
from brain.state import IndexerState

log = logging.getLogger("brain.nightly")

ORPHAN_RISE = 5.0  # percentage points in a week
DEAD_LIMIT = 5.0  # percent
FINDINGS_LIMIT = 40
TOKEN_WEEKS = 4  # weekly rises in a row
IDS_IN_NOTICE = 10


def _pct(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def graph_numbers(notes: dict[str, dict[str, Any]], edges: list[Any]) -> dict[str, Any]:
    """The same definitions as the console's health card; `edges` = (source, type, target id | None, stub name | None)."""
    real = [(s, t) for s, _, t, _ in edges if s in notes and t in notes]
    dead = sum(1 for s, _, t, stub in edges if s in notes and t is None and stub)
    linked = {i for pair in real for i in pair}
    status = Counter(str(n.get("status") or "none") for n in notes.values())
    rows: dict[str, list[dict[str, Any]]] = {}
    for drive_id, n in notes.items():
        rows.setdefault(str(n.get("domain") or "(no domain)"), []).append(
            {**n, "drive_id": drive_id}
        )
    tokens = {
        domain: index_note.render(found, index_note.MAX_TOKENS)["tokens"]
        for domain, found in sorted(rows.items())
    }
    return {
        "notes": len(notes),
        "by_status": dict(sorted(status.items())),
        "links": len(real),
        "links_per_note": round(len(real) / len(notes), 2) if notes else 0.0,
        "orphan_pct": _pct(len(notes.keys() - linked), len(notes)),
        "dead_link_pct": _pct(dead, dead + len(real)),
        "with_sources_pct": None,  # `sources:` is not stored in the graph yet
        "index_tokens": tokens,
        "index_tokens_total": sum(tokens.values()),
    }


def _before(history: list[dict[str, Any]], day: str, days: int) -> dict[str, Any] | None:
    """The newest row at least `days` older than `day` (history is oldest first)."""
    limit = (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat()
    older = [r for r in history if r["day"] <= limit]
    return older[-1] if older else None


def alarms(
    history: list[dict[str, Any]], today: dict[str, Any]
) -> list[tuple[str, dict[str, float]]]:
    """(kind, numbers) for every line today's row crosses. `history` holds earlier days, oldest first."""
    out: list[tuple[str, dict[str, float]]] = []
    week_ago = _before(history, today["day"], 7)
    if week_ago and today["orphan_pct"] - week_ago["orphan_pct"] >= ORPHAN_RISE:
        out.append(("orphans", {"value": today["orphan_pct"], "was": week_ago["orphan_pct"]}))
    if today["dead_link_pct"] > DEAD_LIMIT:
        out.append(("dead_links", {"value": today["dead_link_pct"]}))
    open_now = sum((today.get("open_findings") or {}).values())
    if open_now > FINDINGS_LIMIT:
        out.append(("findings", {"value": open_now}))
    weekly = [today] + [_before(history, today["day"], 7 * n) for n in range(1, TOKEN_WEEKS + 1)]
    sizes = [r["index_tokens_total"] for r in weekly if r]
    if len(sizes) == TOKEN_WEEKS + 1 and all(a > b for a, b in zip(sizes, sizes[1:], strict=False)):
        out.append(("index_tokens", {"value": sizes[0], "was": sizes[-1]}))
    return out


def _ids(lines: list[str]) -> list[str]:
    """The drive ids named by rebuild-diff lines (each line is `what: <id>...`)."""
    found = [line.split(": ", 1)[1].split()[0].rstrip(":") for line in lines if ": " in line]
    return list(dict.fromkeys(found))[:IDS_IN_NOTICE]


async def run(
    *,
    drive: Any,
    graph: Any,
    state: IndexerState,
    root_id: str,
    strict: bool,
    abstract: bool = False,
    state_path: str,
    usage_db: str,
    notify: Any,  # async (kind, numbers, ids) -> bool
    now: dt.datetime,
) -> dict[str, Any]:
    """One night. Returns the stored row. A step that fails is recorded in the row (class name only); the others still run."""
    day, errors = now.date().isoformat(), []
    differences: int | None = None
    notices: list[tuple[str, dict[str, float], list[str]]] = []
    try:
        built = await rebuild_diff.build_in_memory(drive, root_id, strict, abstract)
        lines = rebuild_diff.diff(await graph.snapshot(), built)
        differences = len(lines)
        if lines:
            notices.append(("rebuild_diff", {"value": len(lines)}, _ids(lines)))
    except Exception as e:  # noqa: BLE001
        errors.append(f"rebuild_diff:{type(e).__name__}")
    try:
        await detectors.run(graph, state, detectors.ALL, now)
    except Exception as e:  # noqa: BLE001
        errors.append(f"detectors:{type(e).__name__}")
    notes, edges = await graph.detector_view()
    row = {"day": day, **graph_numbers(notes, edges)}
    row["open_findings"] = findings.counts(state_path)
    row["tokens_per_call"] = doctor.report(usage_db, 1).get("tokens_per_call") or {}
    row["rebuild_differences"] = differences
    row["errors"] = errors
    history = [r for r in await state.scorecards(60) if r["day"] < day]
    await state.put_scorecard(day, row)
    notices += [(kind, numbers, []) for kind, numbers in alarms(history, row)]
    if errors:  # a step that fails every night must not only sit in a log
        notices.append(("nightly_failed", {"value": len(errors)}, []))
    for kind, numbers, ids in notices:
        if not await notify(kind, numbers, ids):
            log.warning("notice not delivered: %s", kind)  # tried again by the next night
    return row


async def run_live(settings: Any, usage_db: str, now: dt.datetime | None = None) -> dict[str, Any]:
    from brain.events import HubEvents
    from brain.service import build

    hub = (
        HubEvents(settings.hub_url, settings.hub_token_file)
        if settings.hub_url and settings.hub_token_file
        else None
    )

    async def notify(kind: str, numbers: dict[str, float], ids: list[str]) -> bool:
        return hub is not None and await hub.notice(kind, numbers, ids)

    graph = state = None
    try:
        _indexer, graph, state, _events, drive = await build(settings)
        return await run(
            drive=drive,
            graph=graph,
            state=state,
            root_id=settings.root_folder_id,
            strict=settings.indexer_v2,
            abstract=settings.abstract,
            state_path=settings.state_path,
            usage_db=usage_db,
            notify=notify,
            now=now or dt.datetime.now().astimezone(),
        )
    except Exception:  # the whole night failed (no Drive, no graph): Ayman hears of that too
        await notify("nightly_failed", {"value": 1}, [])
        raise
    finally:
        if state is not None:
            await state.close()
        if graph is not None:
            await graph.close()
        if hub is not None:
            await hub.close()
