"""W2-6 (Brain 2.6): links worth adding, found without a model, proposed for Ayman to accept (BRAIN_LINK_SUGGEST=1).

Evidence, from pointers only: an unresolved link in one note whose words are another note's title or alias; an alias or title the
two notes share; tags they share that few notes carry; an unwritten name both link to.

A suggestion is `related_to` in ONE note's header, naming the other. It is only made where every reader of the note that gets it
may also see the note it names (the same domain, or one under it): the header would otherwise tell them a title they may not
see. Restricted domains take no part. Each goes into the proposal store (TASK-246) as drive ids only: the applier looks at BOTH
notes again, as they are then, and only then writes the other's title (brain/proposals.py, `link_notes`)."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from brain import proposals, v2
from brain.mcp.access import domain_visible, from_introspection
from brain.parser import MAX_RELATION_TARGETS
from brain.visibility import restricted

AUTHOR = "brain-links"
FIELD = "related_to"
OP = "link_notes"  # the proposal op: target drive ids, never titles
PER_NOTE = 3
MIN_SCORE = 2.0
COMMON_TAG = 8  # a tag on more notes than this says nothing about two of them
WEIGHT = {
    "unresolved link names it": 3.0,
    "shared name": 2.0,
    "shared tag": 1.0,
    "both link an unwritten name": 1.0,
}


def enabled() -> bool:
    return os.environ.get("BRAIN_LINK_SUGGEST", "") in ("1", "true", "on")


@dataclass(frozen=True)
class Suggestion:
    source: str  # drive id of the note that would get `related_to`
    target: str
    score: float
    why: tuple[str, ...]  # fixed words and counts, no note text


def may_name(source_domain: str, target_domain: str) -> bool:
    """Everyone who may read a note in `source_domain` may also see one in `target_domain`: asked of the rule readers are held
    to (access.domain_visible), for the NARROWEST grant that opens the source. Restricted domains take no part."""
    if (
        not source_domain
        or not target_domain
        or restricted(source_domain)
        or restricted(target_domain)
    ):
        return False
    narrowest = from_introspection(
        {"agent_id": "link", "tier": "external", "scopes": [f"brain:read:{source_domain}"]}
    )
    if (
        narrowest is None
    ):  # no grant can name it (`system:`): its readers see everything, keep to itself
        return target_domain == source_domain
    return domain_visible(narrowest, target_domain)


def suggest(
    notes: Sequence[dict[str, Any]],
    edges: Sequence[dict[str, Any]],
    stub_edges: Sequence[dict[str, Any]],
    per_note: int = PER_NOTE,
) -> list[Suggestion]:
    """Pure and deterministic: `notes` as reader.corpus gives them, `edges` {s, t}, `stub_edges` {s, key}."""
    live = {
        n["drive_id"]: n
        for n in notes
        if not n.get("superseded") and not restricted(str(n.get("domain") or ""))
    }
    names = {
        i: {v2.alias_key(x) for x in [n.get("title") or "", *(n.get("aliases") or [])] if x}
        for i, n in live.items()
    }
    titles = Counter(v2.alias_key(n.get("title") or "") for n in notes)
    tags = {i: {str(t) for t in n.get("tags") or []} for i, n in live.items()}
    used = Counter(t for ts in tags.values() for t in ts)
    stubs: dict[str, set[str]] = {i: set() for i in live}
    for e in stub_edges:
        if e["s"] in stubs and e.get("key"):
            stubs[e["s"]].add(v2.alias_key(str(e["key"])))
    linked = {frozenset((e["s"], e["t"])) for e in edges}

    found: list[tuple[str, str, float, tuple[str, ...]]] = []
    for a, b in combinations(sorted(live), 2):
        if frozenset((a, b)) in linked:
            continue
        evidence: Counter[str] = Counter()
        evidence["unresolved link names it"] = int(bool(stubs[a] & names[b])) + int(
            bool(stubs[b] & names[a])
        )
        evidence["shared name"] = len(names[a] & names[b])
        evidence["shared tag"] = sum(used[t] <= COMMON_TAG for t in tags[a] & tags[b])
        evidence["both link an unwritten name"] = len((stubs[a] & stubs[b]) - names[a] - names[b])
        score = sum(WEIGHT[k] * n for k, n in evidence.items())
        if score < MIN_SCORE:
            continue
        # which of the two gets the line: one whose readers all see the other (either, in one domain: the smaller id)
        for source, target in ((a, b), (b, a)):
            title = str(live[target].get("title") or "")
            if (
                may_name(
                    str(live[source].get("domain") or ""), str(live[target].get("domain") or "")
                )
                and title
                and not set("[]|#") & set(title)
                and titles[v2.alias_key(title)]
                == 1  # a link by a title two notes hold would be ambiguous
            ):
                why = tuple(f"{k} x{n}" for k, n in sorted(evidence.items()) if n)
                found.append((source, target, score, why))
                break

    out: list[Suggestion] = []
    taken: Counter[str] = Counter()
    for source, target, score, why in sorted(found, key=lambda f: (-f[2], f[0], f[1])):
        if taken[source] >= per_note:
            continue
        taken[source] += 1
        out.append(Suggestion(source, target, score, why))
    return sorted(out, key=lambda s: (s.source, -s.score, s.target))


def linkable(title: str) -> bool:
    return bool(title.strip()) and not set("[]|#\n\r") & set(title)


def merged(current: Any, titles: Sequence[str]) -> list[str] | None:
    """`related_to` with the titles added: what is there is kept as written. None = it is written in a way that would not
    survive a rewrite (an unquoted [[link]] is a YAML list inside a list)."""
    if current is None:
        values: list[str] = []
    elif isinstance(current, str):
        values = [current]
    elif isinstance(current, list) and all(isinstance(v, str) for v in current):
        values = list(current)
    else:
        return None
    have = {v2.alias_key(v.strip("[] ").split("|")[0]) for v in values}
    for title in titles:
        if v2.alias_key(title) not in have:
            have.add(v2.alias_key(title))
            values.append(f"[[{title}]]")
    return values if len(values) <= MAX_RELATION_TARGETS else None


async def propose(drive: Any, suggestions: Sequence[Suggestion], db: str) -> dict[str, str]:
    """One proposal per source note, holding the target ids. source id -> what happened. Nothing is read from the notes'
    text here: whether each note may still be named is decided when it is applied."""
    out: dict[str, str] = {}
    seen = proposals.rows(db, state=None, limit=5000)
    waiting = {p["note_id"] for p in seen if p["state"] == "pending"}
    refused = {p["note_id"] for p in seen if p["state"] == "rejected" and p["author"] == AUTHOR}
    by_note: dict[str, list[str]] = {}
    for s in suggestions:
        by_note.setdefault(s.source, []).append(s.target)
    for note, targets in by_note.items():
        if note in waiting:
            out[note] = "a proposal is already waiting"
            continue
        if note in refused:
            out[note] = "a suggestion was turned down before"
            continue
        meta = await drive.get_file(note)
        if meta is None or meta.trashed or not meta.parents:
            out[note] = "gone"
            continue
        try:
            proposals.add(
                db, note, meta.modified_time or "", [{"op": OP, "targets": targets}], AUTHOR,
                base_parents=list(meta.parents), base_name=meta.name,
            )  # fmt: skip
        except proposals.ProposalError as e:
            out[note] = f"not stored: {e.status}"
            if e.status == 429:
                break  # enough waiting: the next run goes on
            continue
        out[note] = f"proposed {len(targets)}"
    return out
