"""Shaping for the graph tools (`graph_snapshot`, `graph_changes`): the console's live knowledge-graph view (TASK-131).

The reader returns RAW ROWS from fixed, domain-scoped Cypher; this module turns them into the tool results. Everything here is
allow-list based: a node carries ONLY pointer fields (id, title, type, domain, tags, modified time, Drive link, status flag) plus
its degree. A row's other keys (a summary, a body, anything a future query might add by mistake) are never copied, so the tool can
never return note text (ADR 0001). Sizes are capped and reported (`truncated`); an edge whose endpoint was cut is dropped.

Unresolved links (wikilinks to a name that has no note yet) appear as stub nodes `stub:<key>` listed under `stubs`, with the notes
that link to them; their edges are in `edges` like any other (target `stub:<key>`)."""

from __future__ import annotations

from typing import Any

MAX_NODES = 3000  # hard cap of notes in one snapshot (the caller may ask for fewer)
DEFAULT_NODES = 2000
MAX_EDGES = 12000
MAX_STUBS = 500
MAX_CHANGES = 500
STUB_PREFIX = "stub:"
STUB_REFERRERS = 5  # note ids listed per stub

NODE_FIELDS = (
    "id", "title", "type", "domain", "tags", "modified", "url", "status", "path", "aliases",
)  # fmt: skip
HUB_TYPES = (
    "area",
    "concept",
    "person",
    "company",
)  # a note of these types is a hub candidate (docs/brain-structure.md)
ENTITY_TYPES = (
    "concept",
    "person",
    "company",
)  # concept / entity hubs (layer 3); `area` is a domain or subdomain hub
INDEX_SUFFIX = " - Index"
MAX_PATH_PARTS = 6


def folder_path(path: Any) -> list[str]:
    """The Drive folder chain of a note, names only, WITHOUT the file name (`Business/Advisory/X.md` -> [Business, Advisory])."""
    if not isinstance(path, str):
        return []
    parts = [p.strip() for p in path.replace("\\", "/").split("/") if p.strip()]
    return [p[:80] for p in parts[:-1][:MAX_PATH_PARTS]]


def hub_info(title: str, type_: str, domain: str, folders: list[str]) -> tuple[bool, str | None]:
    """(is_hub, hub_level): a hub is a note of type area/concept/person/company or one titled `<X> - Index`. Level: `concept` for
    concept/person/company, else `domain` / `subdomain` by how deep the note's domain (or, without one, its folder) goes."""
    is_hub = type_ in HUB_TYPES or title.endswith(INDEX_SUFFIX)
    if not is_hub:
        return False, None
    if type_ in ENTITY_TYPES:
        return True, "concept"
    depth = (
        len([s for s in domain.split("/") if s])
        if domain and not domain.startswith("system:")
        else len(folders)
    )
    return True, "domain" if depth <= 1 else "subdomain"


def node(row: dict[str, Any]) -> dict[str, Any]:
    """One note as a pointer. Only the allow-listed fields are read from the row."""
    tags = row.get("tags")
    title = str(row.get("title") or "(untitled)")[:200]
    type_ = str(row.get("type") or "note")[:40]
    domain = str(row.get("domain") or "")[:80]
    folders = folder_path(row.get("path"))
    is_hub, level = hub_info(title, type_, domain, folders)
    return {
        "id": str(row["id"]),
        "title": title,
        "type": type_,
        "domain": domain,
        "folder_path": folders,
        "is_hub": is_hub,
        "hub_level": level,
        "tags": [str(t)[:60] for t in tags[:20]] if isinstance(tags, list) else [],
        # the other names a note answers to: how "Agent Hub 2" finds the note of "Agent Hub" (hub/brain/gaps.py)
        "aliases": [str(a)[:80] for a in row["aliases"][:10]]
        if isinstance(row.get("aliases"), list)
        else [],
        "modified": row.get("modified") if isinstance(row.get("modified"), str) else None,
        "url": row.get("url") if isinstance(row.get("url"), str) else None,
        "superseded": row.get("status") == "superseded",
    }


def snapshot(
    node_rows: list[dict[str, Any]],
    edge_rows: list[dict[str, Any]],
    stub_rows: list[dict[str, Any]],
    *,
    cursor: str | None,
    max_nodes: int,
    nodes_cut: bool,
    edges_cut: bool,
    stubs_cut: bool,
) -> dict[str, Any]:
    """The `graph_snapshot` payload from raw rows (already domain-filtered by the reader)."""
    nodes = {r["id"]: node(r) for r in node_rows[:max_nodes]}
    nodes_cut = nodes_cut or len(node_rows) > max_nodes
    edges: dict[tuple[str, str, str, str | None], dict[str, Any]] = {}
    dropped = 0
    for r in edge_rows[:MAX_EDGES]:
        s, t = r["s"], r["t"]
        if s not in nodes or t not in nodes:
            dropped += 1  # an endpoint was cut by the node cap
            continue
        kind = r.get("kind") if isinstance(r.get("kind"), str) else None
        key = (s, t, str(r["rel"]), kind)
        if key not in edges:
            e: dict[str, Any] = {"s": s, "t": t, "rel": str(r["rel"])}
            if kind:
                e["kind"] = kind[:60]
            edges[key] = e
    stubs: dict[str, dict[str, Any]] = {}
    for r in stub_rows[:MAX_EDGES]:
        s = r["s"]
        if s not in nodes:
            dropped += 1
            continue
        sid = STUB_PREFIX + str(r["key"])
        st = stubs.setdefault(
            sid,
            {"id": sid, "title": str(r.get("title") or r["key"])[:120], "referrers": 0, "from": []},
        )
        if s not in st["from"]:
            st["referrers"] += 1
            if len(st["from"]) < STUB_REFERRERS:
                st["from"].append(s)
        edges.setdefault((s, sid, str(r["rel"]), None), {"s": s, "t": sid, "rel": str(r["rel"])})
    stub_list = sorted(stubs.values(), key=lambda x: (-x["referrers"], x["title"].casefold()))
    kept_stubs = {x["id"] for x in stub_list[:MAX_STUBS]}
    stubs_cut = stubs_cut or len(stub_list) > MAX_STUBS
    stub_list = stub_list[:MAX_STUBS]
    edge_list = [
        e for e in edges.values() if not e["t"].startswith(STUB_PREFIX) or e["t"] in kept_stubs
    ]
    degree: dict[str, int] = {}
    for e in edge_list:
        degree[e["s"]] = degree.get(e["s"], 0) + 1
        if not e["t"].startswith(STUB_PREFIX):
            degree[e["t"]] = degree.get(e["t"], 0) + 1
    out_nodes = []
    for n in nodes.values():
        n["degree"] = degree.get(n["id"], 0)
        out_nodes.append(n)
    out_nodes.sort(key=lambda n: n["id"])
    return {
        "nodes": out_nodes,
        "edges": edge_list,
        "stubs": stub_list,
        "counts": {
            "notes": len(out_nodes),
            "edges": len(edge_list),
            "stubs": len(stub_list),
            "domains": len({n["domain"] for n in out_nodes}),
        },  # fmt: skip
        "truncated": {"nodes": nodes_cut, "edges": edges_cut or dropped > 0, "stubs": stubs_cut},
        "limits": {
            "max_nodes": max_nodes,
            "hard_max_nodes": MAX_NODES,
            "max_edges": MAX_EDGES,
            "max_stubs": MAX_STUBS,
        },
        "cursor": cursor,
    }


def changes(
    rows: list[dict[str, Any]], totals: dict[str, Any], *, since: str, limit: int, cut: bool
) -> dict[str, Any]:
    """The `graph_changes` payload: notes (re)indexed after `since`, the totals the caller can see (so removals show up as a lower
    count), and the cursor to pass next time (the newest `indexed_at` returned, else `since` unchanged: nothing is ever skipped)."""
    changed = []
    newest = since
    for r in rows[:limit]:
        n = node(r)
        n["indexed_at"] = r.get("indexed_at") if isinstance(r.get("indexed_at"), str) else None
        changed.append(n)
        if n["indexed_at"] and n["indexed_at"] > newest:
            newest = n["indexed_at"]
    return {
        "since": since,
        "cursor": newest,
        "changed": changed,
        "totals": {k: int(totals.get(k) or 0) for k in ("notes", "edges", "stubs")},
        "truncated": cut or len(rows) > limit,
    }
