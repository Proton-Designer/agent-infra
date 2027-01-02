"""`brain nightly` (TASK-239, spec §4 nightly and §8.6), only with BRAIN_NIGHTLY=1: compare a from-Drive rebuild (in memory) with
the live graph, run every detector, keep one row of health numbers per day, and tell Ayman when a trend crosses a line.

Reads Drive (readonly) and the graph; writes only findings and the scorecard row in the indexer's state db. Numbers and drive ids
only: no titles, no text, no model."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from brain import detectors, doctor, findings, index_note, rebuild_diff
from brain.state import IndexerState

log = logging.getLogger("brain.nightly")

ORPHAN_RISE = 5.0  # percentage points in a week
DEAD_LIMIT = 5.0  # percent
FINDINGS_LIMIT = 40
TOKEN_WEEKS = 4  # weekly rises in a row
IDS_IN_NOTICE = 10
REBUILD_TRIES = 2  # a Mac that dozes mid-run leaves a Drive socket to time out: one more try
CAFFEINATE = "/usr/bin/caffeinate"
SLEPT_S = 30.0  # more sleep than this inside a run and its timeouts are the sleep's
SLEEP_SHAPED = (TimeoutError, ConnectionError)  # what a socket does across a sleep, subclasses too


def slept_total() -> float:
    """Seconds this Mac has spent asleep since boot: the clock that counts sleep minus the one that does not (macOS). 0 elsewhere."""
    raw, up = getattr(time, "CLOCK_MONOTONIC_RAW", None), getattr(time, "CLOCK_UPTIME_RAW", None)
    if raw is None or up is None:
        return 0.0
    return time.clock_gettime(raw) - time.clock_gettime(up)


def stay_awake() -> subprocess.Popen[bytes] | None:
    """Keep the Mac from sleeping while this process lives (it runs in a 03:30 maintenance wake of a few seconds otherwise).
    caffeinate ends by itself when we do (-w). None where there is no caffeinate."""
    if sys.platform != "darwin" or not os.path.exists(CAFFEINATE):
        return None
    try:
        return subprocess.Popen(  # noqa: S603 (fixed argv)
            [CAFFEINATE, "-i", "-s", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        log.warning("caffeinate did not start")
        return None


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


def _full(path: str) -> Path:
    return Path(path).expanduser()


def _there(path: str) -> bool:
    return _full(path).is_file()


def _write_report(path: str, report: dict[str, Any]) -> None:
    out = Path(path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")


async def score(questions_path: str, report_path: str, reader: Any, config: str) -> str:
    """The owner's fixed questions against the search brain-mcp serves; the report is what the console's Brain tab shows.
    No question file = off. A question that has no answering note yet must name an id that does not exist, or it is skipped."""
    from brain.eval import questions, runner

    if not _there(questions_path):
        return "no question file"
    asked = questions.load(_full(questions_path))
    report = await runner.evaluate(reader, runner.caller(), asked, config)
    _write_report(report_path, report)
    return f"{report['configs'][config]['overall']['questions']} questions asked"


async def ask_live(config: Any) -> str:
    """`score` on the live graph with brain-mcp's own settings (`config` = BrainMcpSettings)."""
    if not _there(config.eval_questions):
        return "no question file"  # off: nothing is connected to, and no password is read
    from neo4j import AsyncGraphDatabase

    from brain.mcp.reader import Neo4jReader

    embedder = None
    if config.embeddings == "ollama":
        from brain.embed import OllamaEmbedder

        embedder = OllamaEmbedder(config.ollama_url, config.embed_model)
    async with AsyncGraphDatabase.driver(
        config.neo4j_uri,
        auth=(config.neo4j_user, config.neo4j_secret()),
        notifications_min_severity="OFF",
    ) as driver:
        reader = Neo4jReader(driver, config.neo4j_database, embedder)
        served = "v2" if config.search == "hybrid" else "hybrid"
        return await score(config.eval_questions, config.eval_report, reader, served)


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
    can_tell: bool = True,  # False: no hub is configured, so no notice can ever leave
    ask: Any = None,  # async () -> str: the nightly questions
) -> dict[str, Any]:
    """One night. Returns the stored row. A step that fails is recorded in the row (class name only); the others still run."""
    day, errors = now.date().isoformat(), []
    differences: int | None = None
    unexplained = False  # a step failed in a way sleep does not explain
    notices: list[tuple[str, dict[str, float], list[str]]] = []
    if not can_tell:
        errors.append("notices:not_configured")
    asleep_before = slept_total()
    try:
        for attempt in range(1, REBUILD_TRIES + 1):
            try:
                built = await rebuild_diff.build_in_memory(drive, root_id, strict, abstract)
                break
            except SLEEP_SHAPED as e:
                if attempt == REBUILD_TRIES:
                    raise
                log.warning("rebuild_diff: %s, trying again", type(e).__name__)
        lines = rebuild_diff.diff(await graph.snapshot(), built)
        differences = len(lines)
        if lines:
            notices.append(("rebuild_diff", {"value": len(lines)}, _ids(lines)))
    except Exception as e:  # noqa: BLE001
        errors.append(f"rebuild_diff:{type(e).__name__}")
        unexplained = unexplained or not isinstance(e, SLEEP_SHAPED)
    try:
        await detectors.run(graph, state, detectors.ALL, now)
    except Exception as e:  # noqa: BLE001
        errors.append(f"detectors:{type(e).__name__}")
        unexplained = unexplained or not isinstance(e, SLEEP_SHAPED)
    asked = None
    if ask is not None:
        try:
            asked = await ask()
            log.info("nightly questions: %s", asked)
        except Exception as e:  # noqa: BLE001  (a broken question file is said, the night goes on)
            errors.append(f"eval:{type(e).__name__}")
            unexplained = unexplained or not isinstance(e, SLEEP_SHAPED)
    notes, edges = await graph.detector_view()
    row = {"day": day, **graph_numbers(notes, edges)}
    row["open_findings"] = findings.counts(state_path)
    row["tokens_per_call"] = doctor.report(usage_db, 1).get("tokens_per_call") or {}
    row["rebuild_differences"] = differences
    if (slept := slept_total() - asleep_before) > SLEPT_S:  # said as sleep, never as an error
        row["slept_s"] = int(slept)
        log.warning("ran during sleep/DarkWake: the Mac slept %d s inside this run", slept)
    if asked is not None:
        row["eval"] = asked
    row["errors"] = errors
    history = [r for r in await state.scorecards(60) if r["day"] < day]
    await state.put_scorecard(day, row)
    notices += [(kind, numbers, []) for kind, numbers in alarms(history, row)]
    if errors:  # a step that fails every night must not only sit in a log
        # timeouts in a night the Mac slept are told as sleep, under their own weekly key: they never use up "nightly_failed"
        kind = "nightly_slept" if "slept_s" in row and not unexplained else "nightly_failed"
        notices.append((kind, {"value": len(errors)}, []))
    for kind, numbers, ids in notices:
        if not await notify(kind, numbers, ids):
            log.warning("notice not delivered: %s", kind)  # tried again by the next night
    return row


async def run_live(settings: Any, usage_db: str, now: dt.datetime | None = None) -> dict[str, Any]:
    from brain.events import HubEvents
    from brain.mcp.config import BrainMcpSettings
    from brain.service import build

    hub = (
        HubEvents(settings.hub_url, settings.hub_token_file)
        if settings.hub_url and settings.hub_token_file
        else None
    )

    if hub is None:
        log.error(
            "NO NOTICES CAN BE SENT: BRAIN_HUB_URL and BRAIN_HUB_TOKEN_FILE are not both set; Ayman will hear nothing"
        )

    async def notify(kind: str, numbers: dict[str, float], ids: list[str]) -> bool:
        return hub is not None and await hub.notice(kind, numbers, ids)

    awake = stay_awake()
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
            can_tell=hub is not None,
            ask=lambda: ask_live(BrainMcpSettings()),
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
        if awake is not None:
            awake.terminate()
            awake.wait()
