"""The one door to the graph for brain-mcp (W2-5, Brain 2.9): the storage layer decides who sees which note, not each query.

The reader can only run a `Query`, and a Query is only made here:
- `scoped(access, text)`: the text marks every note it touches with `SEE(var)`, which becomes the caller's domain predicate
  (brain/mcp/access.py). A text that binds a node without one is refused before anything runs, so a forgotten filter fails
  closed instead of leaking.
- `meta(name)`: a fixed list of queries that read no note (health, the embedding model, counts for a caller who sees all).
- `admin(text, params)`: the ADMIN cypher_read tool, which already sees everything.

What it does not prove: that SEE(var) is ANDed rather than ORed. The leak tests do (tests/brain/test_scope.py)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, LiteralString

from brain import cypher as c
from brain.mcp.access import Access, domain_clause

_SEE = re.compile(r"\bSEE\(([A-Za-z_]\w*)\)")
# a node pattern: "(" not belonging to a function call, then an optional variable and label, closed or carrying a map/predicate
_NODE = re.compile(
    r"(?<![A-Za-z0-9_$])\(\s*(?P<var>[A-Za-z_]\w*)?\s*(?P<label>:\s*\w+)?(?=\s*(?P<next>[){])|\s+(?:AND|OR|WHERE)\b)"
)
_EDGE_VAR = re.compile(r"\[\s*([A-Za-z_]\w*)\s*[\]:{]")
_YIELDED = re.compile(r"\bYIELD\s+node\b(?:\s+AS\s+([A-Za-z_]\w*))?", re.IGNORECASE)
_VAR_LENGTH = re.compile(r"\[[^\]]*\*[^\]]*\]")
_EVERY_STEP = re.compile(r"\ball\(\s*(\w+) IN nodes\(\w+\) WHERE [^)]*\bSEE\(\1\)")

# the other ways to a node than binding it in a pattern: through its relationship, or through a path
_END_OF = re.compile(r"\b(?:startNode|endNode)\s*\(\s*\w+\s*\)", re.IGNORECASE)
_COMPARED_AFTER = re.compile(r"\s*(?:=|<>)\s*[A-Za-z_]\w*(?![\w.(\[])")
_COMPARED_BEFORE = re.compile(r"(?<![\w.])[A-Za-z_]\w*\s*(?:=|<>)\s*$")
_PATH_PARTS = re.compile(r"\b(?:nodes|relationships)\s*\(", re.IGNORECASE)
_NAMED_PATH = re.compile(r"(?:\bMATCH|,)\s*[A-Za-z_]\w*\s*=\s*(?:\w+\s*\()?\s*\(", re.IGNORECASE)

_MAKE = object()  # only this module builds a Query

META: dict[str, LiteralString] = {
    "ping": "RETURN 1 AS ok",
    "embed_meta": c.EMBED_META_GET,
    "index_age": "MATCH (r:IndexerRun) WHERE r.finished_at IS NOT NULL RETURN max(r.finished_at) AS at",
    # the three below are for a caller who sees every domain (reader.stats asks first)
    "last_run": "MATCH (r:IndexerRun) RETURN r.id AS id, r.kind AS kind, r.started_at AS started_at, "
    "r.finished_at AS finished_at, r.changes AS changes, r.errors AS errors ORDER BY r.started_at DESC LIMIT 1",
    "folders": "MATCH (x:Folder) RETURN count(x) AS c",
    "tags": "MATCH (x:Tag) RETURN count(x) AS c",
    "stubs": "MATCH (x:Stub) RETURN count(x) AS c",
}


class UnscopedRead(Exception):
    """A query that would read a note without asking who may see it. A bug in the caller, never a caller's input."""


@dataclass(frozen=True)
class Query:
    text: str
    params: dict[str, Any] = field(default_factory=dict)
    token: object = None

    def __post_init__(self) -> None:
        if self.token is not _MAKE:
            raise UnscopedRead("a Query is made by brain.mcp.scope only")


def check(template: str) -> None:
    """Refuse a read template that binds a note (or an unlabelled node, which may be one) without SEE()."""
    seen = set(_SEE.findall(template))
    bare = _SEE.sub("true", template)
    edge_seen = bool(seen & set(_EDGE_VAR.findall(bare)))
    for m in _NODE.finditer(bare):
        var, label = m["var"], (m["label"] or "").replace(" ", "")
        if var is None:
            if label or m["next"] == "{":
                raise UnscopedRead("an anonymous node may carry no label or properties")
        elif var not in seen and not (label == ":Stub" and edge_seen):
            # a stub holds no note: it is visible through the edge of a note the caller may see
            raise UnscopedRead(f"({var}) is read without SEE({var})")
    for m in _YIELDED.finditer(bare):
        if m[1] not in seen:
            raise UnscopedRead("an index lookup yields notes: name them and SEE() them")
    every_step = bool(_EVERY_STEP.search(template))
    if _VAR_LENGTH.search(bare) and not every_step:
        raise UnscopedRead("a path of any length must SEE() every node on it")
    # a node nobody SEE()'d must not be reached sideways: only a path whose every node is SEE()'d may be taken apart
    if not every_step:
        if _NAMED_PATH.search(bare) or _PATH_PARTS.search(bare):
            raise UnscopedRead("a path carries nodes: SEE() every node on it")
        for m in _END_OF.finditer(bare):
            if not (
                _COMPARED_AFTER.match(bare, m.end()) or _COMPARED_BEFORE.search(bare[: m.start()])
            ):
                raise UnscopedRead(
                    "startNode/endNode may only be compared with a node that was SEE()'d"
                )


def scoped(access: Access, template: str, params: dict[str, Any] | None = None) -> Query:
    check(template)
    out = dict(params or {})

    def predicate(m: re.Match[str]) -> str:
        clause, extra = domain_clause(access, m[1])
        out.update(extra)
        return clause

    return Query(_SEE.sub(predicate, template), out, _MAKE)


def meta(name: str) -> Query:
    return Query(META[name], {}, _MAKE)


def admin(text: str, params: dict[str, Any]) -> Query:
    """For the ADMIN cypher_read tool only (a test pins the one caller)."""
    return Query(text, params, _MAKE)


def stub_title(alias: str) -> str:
    """What a stub may be called. Its stored `display` can be the title of the note that used to sit there (deleted, turned
    private, or in a domain the caller cannot read) while the caller's own note linked it by another name: show `display`
    only when it is the same words as the name the edge was written with."""
    return f"CASE WHEN toLower(coalesce({alias}.display, '')) = {alias}.name THEN {alias}.display ELSE {alias}.name END"
