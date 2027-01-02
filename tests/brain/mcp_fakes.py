"""In-memory stand-ins for brain-mcp tests: a reader that applies the same domain rule in Python
(`domain_visible`), and a note source that counts downloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from brain.mcp.access import Access, domain_visible
from brain.mcp.reader import ensure_read_only
from brain.model import DriveFile


@dataclass
class N:
    drive_id: str
    title: str
    domain: str
    summary: str = ""
    type: str = "note"
    tags: list[str] = field(default_factory=list)
    path: str = ""
    md5: str = "m"
    mime_type: str = "text/markdown"
    metadata_only: bool = False
    modified_time: str = "2026-11-01T00:00:00Z"
    links: list[str] = field(default_factory=list)  # drive_ids of notes
    stubs: list[str] = field(default_factory=list)  # display names of unresolved links
    superseded: bool = False
    folder_id: str = ""
    indexed_at: str = "2026-11-01T00:00:00.000Z"
    rels: list[tuple[str, str]] = field(default_factory=list)  # (typed relation, target drive_id)


class FakeReader:
    def __init__(self, notes: list[N]) -> None:
        self.notes = {n.drive_id: n for n in notes}
        self.queries: list[str] = []

    def _ptr(self, n: N) -> dict[str, Any]:
        return {
            "drive_id": n.drive_id, "title": n.title, "type": n.type, "summary": n.summary,
            "tags": n.tags, "path": n.path or n.title + ".md", "web_url": f"https://d/{n.drive_id}",
            "modified_time": n.modified_time, "domain": n.domain, "superseded": n.superseded,
            "status": "superseded" if n.superseded else None,
        }  # fmt: skip

    def _vis(self, a: Access) -> list[N]:
        return [n for n in self.notes.values() if domain_visible(a, n.domain)]

    vector_enabled = False

    async def business_notes(self, a):
        return []

    async def search(self, a, query, k, type_, tags, mode="hybrid"):
        q = query.casefold()
        hits = [
            {**self._ptr(n), "score": 1.0}
            for n in self._vis(a)
            if q in (n.title + " " + n.summary).casefold()
            and (type_ is None or n.type == type_)
            and all(t in n.tags for t in tags)
        ]
        return sorted(hits, key=lambda h: h["superseded"])[:k]  # superseded ranked last

    async def corpus(self, a):
        visible = {n.drive_id for n in self._vis(a)}
        return [
            {**self._ptr(n), "aliases": [], "maturity": None, "verification": None,
             "successors": [t for r, t in n.rels if r == "SUPERSEDED_BY" and t in visible]}
            for n in self._vis(a)
        ]  # fmt: skip

    async def vector_candidates(self, a, query, type_, tags, limit):
        return []

    async def pointer(self, a, drive_id):
        n = self.notes.get(drive_id)
        if n is None or not domain_visible(a, n.domain):
            return None
        return {**self._ptr(n), "md5": n.md5, "size": 10, "mime_type": n.mime_type,
                "metadata_only": n.metadata_only, "folder_id": n.folder_id or "fold-" + n.drive_id}  # fmt: skip

    async def find(self, a, drive_id, title):
        for n in self._vis(a):
            if n.drive_id == drive_id or (
                drive_id is None and n.title.casefold() == (title or "").casefold()
            ):
                return self._ptr(n)
        return None

    async def relations(self, a, drive_id):
        n = self.notes[drive_id]
        out = [{"type": "LINKS_TO", "target": self.notes[t].title, "kind": "Note", "relation_kind": None}
               for t in n.links if domain_visible(a, self.notes[t].domain)]  # fmt: skip
        out += [{"type": "LINKS_TO", "target": s, "kind": "Stub", "relation_kind": None}
                for s in n.stubs if domain_visible(a, n.domain)]  # fmt: skip
        inc = sum(1 for m in self._vis(a) if drive_id in m.links)
        return {"outgoing": out, "incoming_count": inc}

    async def neighbors(self, a, drive_id, depth, rel_types, direction, limit):
        start = self.notes[drive_id]
        nodes = {drive_id: {"id": drive_id, "title": start.title, "kind": "Note"}}
        edges: list[dict[str, Any]] = []
        frontier = [drive_id]
        for _ in range(depth):
            nxt = []
            for fid in frontier:
                src = self.notes[fid]
                for t in src.links:
                    if domain_visible(a, self.notes[t].domain):
                        nodes.setdefault(t, {"id": t, "title": self.notes[t].title, "kind": "Note"})
                        edges.append({"from": fid, "to": t, "type": "LINKS_TO"})
                        nxt.append(t)
                for s in src.stubs:
                    if domain_visible(a, src.domain):  # the LINKING note's domain
                        nodes.setdefault("stub:" + s, {"id": s, "title": s, "kind": "Stub"})
            frontier = nxt
        return {"nodes": list(nodes.values()), "edges": edges}

    async def backlinks(self, a, drive_id, limit):
        return [
            self._ptr(m) | {"relation": "LINKS_TO"} for m in self._vis(a) if drive_id in m.links
        ][:limit]

    async def path(self, a, src, dst, max_depth):
        n = self.notes[src]
        if dst in n.links and domain_visible(a, self.notes[dst].domain):
            return {
                "nodes": [{"drive_id": src}, {"drive_id": dst}],
                "edges": [{"from": src, "to": dst, "type": "LINKS_TO"}],
            }
        return None

    async def list_notes(self, a, type_, tag, folder, since, limit):
        return [self._ptr(n) for n in self._vis(a) if (type_ is None or n.type == type_)][:limit]

    async def index_rows(self, a, domain, limit):
        return [
            self._ptr(n)
            for n in self._vis(a)
            if not n.superseded
            and (domain is None or n.domain == domain or (n.domain or "").startswith(domain + "/"))
        ][:limit]

    async def tags(self, a, limit):
        counts: dict[str, int] = {}
        for n in self._vis(a):
            for t in n.tags:
                counts[t] = counts.get(t, 0) + 1
        return [{"name": k, "count": v} for k, v in sorted(counts.items())][:limit]

    async def types(self, a):
        counts: dict[str, int] = {}
        for n in self._vis(a):
            counts[n.type] = counts.get(n.type, 0) + 1
        return [{"name": k, "count": v} for k, v in sorted(counts.items())]

    async def recent(self, a, since, limit):
        rows = [self._ptr(n) for n in self._vis(a)]
        if since:  # like the Cypher: text compare on modified_time
            rows = [r for r in rows if (r.get("modified_time") or "") > since]
        return rows[:limit]

    async def unresolved(self, a, limit):
        out: dict[str, list[str]] = {}
        for n in self._vis(a):  # filtered by the LINKING note's domain
            for s in n.stubs:
                out.setdefault(s, []).append(n.title)
        return [{"name": k, "referrers": len(v), "linked_from": v} for k, v in out.items()][:limit]

    async def stats(self, a):
        vis = self._vis(a)
        out: dict[str, Any] = {"notes": len(vis), "domains": len({n.domain for n in vis})}
        if a.all_domains:
            out["last_run"] = None
        return out

    # ---- the live graph view (TASK-131): same domain rule as the Cypher, columns are pointer fields only
    def _gcols(self, n: N) -> dict[str, Any]:
        return {  # NO summary: the real query does not select it, so the fake must not either
            "id": n.drive_id, "title": n.title, "type": n.type, "domain": n.domain, "tags": n.tags,
            "modified": n.modified_time, "url": f"https://d/{n.drive_id}",
            "status": "superseded" if n.superseded else None, "path": n.path,
        }  # fmt: skip

    async def graph_nodes(self, a, limit):
        rows = [self._gcols(n) for n in sorted(self._vis(a), key=lambda n: n.drive_id)]
        return rows[:limit], len(rows) > limit

    async def graph_edges(self, a, limit):
        rows = []
        for n in sorted(self._vis(a), key=lambda n: n.drive_id):
            for t in n.links:
                if t in self.notes and domain_visible(a, self.notes[t].domain):
                    rows.append({"s": n.drive_id, "t": t, "rel": "LINKS_TO", "kind": None})
            for rel, t in n.rels:
                if t in self.notes and domain_visible(a, self.notes[t].domain):
                    rows.append({"s": n.drive_id, "t": t, "rel": rel, "kind": None})
        return rows[:limit], len(rows) > limit

    async def graph_stub_edges(self, a, limit):
        rows = [
            {"s": n.drive_id, "key": s.casefold(), "title": s, "rel": "LINKS_TO"}
            for n in sorted(self._vis(a), key=lambda n: n.drive_id)  # the LINKING note's domain
            for s in n.stubs
        ]
        return rows[:limit], len(rows) > limit

    async def graph_totals(self, a):
        vis = self._vis(a)
        edges = sum(
            1
            for n in vis
            for t in n.links
            if t in self.notes and domain_visible(a, self.notes[t].domain)
        )
        stubs = {s for n in vis for s in n.stubs}
        return {"notes": len(vis), "edges": edges, "stubs": len(stubs), "cursor": max((n.indexed_at for n in vis), default=None)}  # fmt: skip

    async def graph_changed(self, a, since, limit):
        rows = sorted(
            (n for n in self._vis(a) if n.indexed_at > since),
            key=lambda n: (n.indexed_at, n.drive_id),
        )
        out = [{**self._gcols(n), "indexed_at": n.indexed_at} for n in rows]
        return out[:limit], len(out) > limit

    async def cypher(self, query, params):
        ensure_read_only(query)
        self.queries.append(query)
        return [{"ok": 1}], False

    index_age = 42.0

    async def index_age_s(self):
        return self.index_age

    async def ping(self):
        return True


class FakeSource:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts, self.downloads = texts, 0
        self.docs, self.exports = {}, []
        self.parents: dict[str, list[str]] = {}  # override to simulate a move in Drive
        self.sizes: dict[str, int] = {}

    async def get_file(self, file_id: str) -> DriveFile | None:
        if file_id not in self.texts:
            return None
        is_doc = file_id in self.docs
        return DriveFile(drive_id=file_id, name=file_id + ".md",
                         mime_type="application/vnd.google-apps.document" if is_doc else "text/markdown",
                         md5=None if is_doc else "m", modified_time="2026-11-02T00:00:00Z",
                         parents=self.parents.get(file_id, ["fold-" + file_id]),
                         size=self.sizes.get(file_id))  # fmt: skip

    async def download(self, file_id: str) -> bytes:
        self.downloads += 1
        return self.texts[file_id].encode()

    # Google Docs: ids in `docs` are Docs (no md5/size); value = (markdown export, text/plain export)
    docs: dict[str, tuple[str | None, str]] = {}
    exports: list[tuple[str, str]] = []

    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        from brain.drive import DriveError

        self.exports.append((file_id, mime_type))
        md, plain = self.docs[file_id]
        data = md if mime_type == "text/markdown" else plain
        if data is None:
            raise DriveError(400, "invalid", "export format not supported")
        if len(data.encode()) > max_bytes:
            raise DriveError(413, "exportTooLarge", "too large")
        return data.encode()
