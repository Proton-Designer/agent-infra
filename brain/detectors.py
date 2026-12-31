"""Deterministic Brain health checks (TASK-226, BRAIN_DETECTORS=1, spec §8.1). Metadata only (properties and edges, never bodies),
no model calls, no note edits: each check yields findings; dismissed ones stay away until their evidence changes."""

from __future__ import annotations

import datetime as dt
import difflib
import re
from collections.abc import Iterable
from typing import Any, NamedTuple

from brain import v2

OVERSIZE_BYTES = 25 * 1024
ORPHAN_DAYS = 14
EXPORTER_DAYS = 30
DUPLICATE_RATIO = 0.9
CASCADE_EDGES = ("DEPENDS_ON", "DECIDED_IN", "PART_OF")
CHEAP = ("dead_link", "stale_marker", "cascade", "review_due", "oversize")
NIGHTLY = ("orphan", "exporter_only", "near_duplicate")
ALL = (*CHEAP, *NIGHTLY)
_STALE = re.compile(r"\b(superseded|deprecated|obsolete)\b", re.IGNORECASE)
# a note that says nothing about its status is as live as one that says "active" (most notes say nothing)
LIVE_STATUS = (None, "", "active", "draft")
_WORD = re.compile(r"[^\W_]+")
_FILLER = frozenset({"a", "an", "and", "about", "for", "in", "of", "on", "the", "to", "with"})
_MONTHS = frozenset(
    "january february march april may june july august september october november december"
    " jan feb mar apr jun jul aug sep sept oct nov dec".split()
)
Notes = dict[str, dict[str, Any]]
Edge = tuple[
    str, str, str | None, str | None
]  # (source id, type, target id or None, stub name or None)


class Finding(NamedTuple):
    kind: str
    notes: tuple[str, ...]  # every note the finding names: a viewer must see all of them
    evidence: str  # only its hash is stored


def _age_days(note: dict[str, Any], now: dt.datetime) -> float:
    try:
        then = dt.datetime.fromisoformat(
            str(note.get("modified_time") or "").replace("Z", "+00:00")
        )
        return (now - then).total_seconds() / 86400
    except (ValueError, TypeError):
        return 0.0


def dead_link(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    missing: dict[str, set[str]] = {}
    for src, _, dst, stub in edges:
        if dst is None and stub and src in notes:
            missing.setdefault(src, set()).add(stub)
    return [Finding("dead_link", (src,), " ".join(sorted(names))) for src, names in missing.items()]


def _degrees(notes: Notes, edges: list[Edge]) -> tuple[set[str], set[str]]:
    out = {src for src, _, _, _ in edges if src in notes}
    into = {dst for _, _, dst, _ in edges if dst in notes}
    return out, into


def orphan(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    out, into = _degrees(notes, edges)
    return [
        Finding("orphan", (i,), "orphan")
        for i, n in notes.items()
        if i not in out | into and _age_days(n, now) > ORPHAN_DAYS
    ]


def exporter_only(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    out, into = _degrees(notes, edges)
    return [
        Finding("exporter_only", (i,), "exporter_only")
        for i in out - into
        if _age_days(notes[i], now) > EXPORTER_DAYS
    ]


def stale_marker(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    found = []
    for i, n in notes.items():
        said = f"{n.get('title') or ''} {n.get('summary') or ''}"
        if n.get("status") in LIVE_STATUS and _STALE.search(said):
            found.append(Finding("stale_marker", (i,), said))
    return found


def cascade(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    gone = {i for i, n in notes.items() if n.get("status") in ("superseded", "archived")}
    gone |= {src for src, kind, _, _ in edges if kind == "SUPERSEDED_BY" and src in notes}
    needs: dict[str, set[str]] = {}  # note -> those that depend on it
    for src, kind, dst, _ in edges:
        if kind in CASCADE_EDGES and src in notes and dst in notes:
            needs.setdefault(dst, set()).add(src)  # type: ignore[arg-type]
    found = []
    for i in gone:
        near = needs.get(i, set())
        hit = (near | {d for n in near for d in needs.get(n, set())}) - gone
        if hit:
            found.append(
                Finding("cascade", (i, *sorted(hit)), f"{notes[i].get('status')} {sorted(hit)}")
            )
    return found


def review_due(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    today = now.date().isoformat()
    return [
        Finding("review_due", (i,), str(n["review_after"]))
        for i, n in notes.items()
        if n.get("review_after")
        and str(n["review_after"]) < today
        and n.get("volatility") != "stable"
    ]


def oversize(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    # the evidence is the size in 10 KB steps: a dismissed note does not come back for a small edit
    return [
        Finding("oversize", (i,), str(int(n["size"]) // 10240))
        for i, n in notes.items()
        if (n.get("size") or 0) > OVERSIZE_BYTES
    ]


def _one(word: str) -> str:
    """A plain English singular, enough to hold "strategies" and "strategy" equal."""
    if len(word) <= 3:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes", "zes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _words(name: str) -> tuple[str, str]:
    """(the name's words in one order and number, without filler; the numbers and months in it)."""
    words = [w for w in _WORD.findall(name) if w not in _FILLER]
    when = sorted(w for w in words if w in _MONTHS or any(c.isdigit() for c in w))
    return " ".join(sorted(_one(w) for w in words)), " ".join(when)


def _alike(first: tuple[str, str], second: tuple[str, str]) -> bool:
    (x, when_x), (y, when_y) = first, second
    if not x or not y or (when_x and when_y and when_x != when_y):  # two entries of a dated series
        return False
    return x == y or difflib.SequenceMatcher(None, x, y).ratio() >= DUPLICATE_RATIO


def near_duplicate(notes: Notes, edges: list[Edge], now: dt.datetime) -> Iterable[Finding]:
    """Across types and domains: the same thing filed twice is rarely filed the same way."""
    named = []
    for i, n in sorted(notes.items()):
        names = [v2.alias_key(x) for x in [n.get("title") or "", *(n.get("aliases") or [])] if x]
        named.append((i, names, [_words(x) for x in names]))
    found = []
    for pos, (a, first, one) in enumerate(named):
        for b, second, other in named[pos + 1 :]:
            if any(_alike(x, y) for x in one for y in other):
                found.append(Finding("near_duplicate", (a, b), f"{first} {second}"))
    return found


CHECKS = {
    f.__name__: f
    for f in (
        dead_link,
        orphan,
        exporter_only,
        stale_marker,
        cascade,
        review_due,
        oversize,
        near_duplicate,
    )
}


async def run(graph: Any, state: Any, kinds: Iterable[str], now: dt.datetime) -> dict[str, int]:
    """Run these checks on the graph as it is and make the findings table agree; returns open candidates per kind."""
    notes, edges = await graph.detector_view()
    stamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    counts = {}
    for kind in kinds:
        found = list(CHECKS[kind](notes, edges, now))
        await state.sync_findings(kind, [(" ".join(f.notes), f.evidence) for f in found], stamp)
        counts[kind] = len(found)
    return counts
