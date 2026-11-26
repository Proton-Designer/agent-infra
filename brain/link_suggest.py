"""W2-6 (Brain 2.6): links worth adding, found without a model, proposed for Ayman to accept (BRAIN_LINK_SUGGEST=1).

Evidence, from pointers only: an unresolved link in one note whose words are another note's title or alias; an alias or title the
two notes share; tags they share that few notes carry; an unwritten name both link to.

A suggestion is `related_to` in ONE note's header, naming the other. It is only made where every reader of the note that gets it
may also see the note it names (the same domain, or one under it): the header would otherwise tell them a title they may not
see. Restricted domains take no part. Each goes into the proposal store (TASK-246): nothing is written until it is accepted and
brain_write applies it."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from brain import proposals, v2
from brain.docs import doc_is_private, normalize_export
from brain.mcp.access import RESTRICTED
from brain.parser import MAX_RELATION_TARGETS, frontmatter_value, parse_note

AUTHOR = "brain-links"
FIELD = "related_to"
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
    title: str  # the target's title, as the link will name it
    score: float
    why: tuple[str, ...]  # fixed words and counts, no note text


def _restricted(domain: str) -> bool:
    return any(domain == r or domain.startswith(r + "/") for r in RESTRICTED)


def may_name(source_domain: str, target_domain: str) -> bool:
    """Everyone who may read a note in `source_domain` may also see one in `target_domain`."""
    if (
        not source_domain
        or not target_domain
        or _restricted(source_domain)
        or _restricted(target_domain)
    ):
        return False
    return target_domain == source_domain or target_domain.startswith(source_domain + "/")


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
        if not n.get("superseded") and not _restricted(str(n.get("domain") or ""))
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
        out.append(Suggestion(source, target, str(live[target]["title"]), score, why))
    return sorted(out, key=lambda s: (s.source, -s.score, s.target))


async def propose(
    drive: Any, suggestions: Sequence[Suggestion], db: str, domains: dict[str, str]
) -> dict[str, str]:
    """One proposal per source note: its `related_to` as it is now, plus the new links. drive id -> what happened."""
    out: dict[str, str] = {}
    seen = proposals.rows(db, state=None, limit=5000)
    waiting = {p["note_id"] for p in seen if p["state"] == "pending"}
    refused = {p["note_id"] for p in seen if p["state"] == "rejected" and p["author"] == AUTHOR}
    by_note: dict[str, list[Suggestion]] = {}
    for s in suggestions:
        by_note.setdefault(s.source, []).append(s)
    for note, wanted in by_note.items():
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
        if meta.mime_type == "application/vnd.google-apps.document":
            data = await drive.export(note, "text/markdown", 1_000_000)
            text = normalize_export(data.decode("utf-8", errors="replace"))
            private = doc_is_private(text)
        else:
            text = (await drive.download(note)).decode("utf-8", errors="replace")
            private = False
        # looked at as it is now, not as it was indexed
        now = parse_note(text, filename=meta.name, strict=True)
        if private or now.private or now.broken:
            out[note] = "private or unreadable now"
            continue
        declared = frontmatter_value(text, "domain")
        if declared and _restricted(str(declared).casefold()) or _restricted(domains.get(note, "")):
            out[note] = "restricted now"
            continue
        current = frontmatter_value(text, FIELD)
        if current is None:
            values: list[str] = []
        elif isinstance(current, str):
            values = [current]
        elif isinstance(current, list) and all(isinstance(v, str) for v in current):
            values = list(current)
        else:
            out[note] = f"{FIELD} is written in a way that would not survive: add by hand"
            continue
        have = {v2.alias_key(v.strip("[] ").split("|")[0]) for v in values}
        added = [f"[[{s.title}]]" for s in wanted if v2.alias_key(s.title) not in have]
        if not added or len(values) + len(added) > MAX_RELATION_TARGETS:
            out[note] = "nothing to add"
            continue
        try:
            proposals.add(
                db, note, meta.modified_time or "", [{"op": "set_frontmatter", "fields": {FIELD: values + added}}],
                AUTHOR, base_parents=list(meta.parents), base_name=meta.name,
            )  # fmt: skip
        except proposals.ProposalError as e:
            out[note] = f"not stored: {e.status}"
            if e.status == 429:
                break  # enough waiting: the next run goes on
            continue
        out[note] = f"proposed {len(added)}"
    return out
