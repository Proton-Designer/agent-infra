"""End to end: Drive change -> indexer -> graph -> brain-mcp, and token revocation -> brain-mcp.

FakeDrive + the real Indexer + (an in-memory graph, or a real Neo4j when NEO4J_TEST_URI is set) +
the real brain-mcp app and official MCP client + a real hub app for token introspection.
A deleted / private / moved-out note must be gone from the graph, search, neighbors and read_note;
a revoked token must stop working in brain-mcp at once.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.brain.fakes import FakeGraph

pytest.importorskip("brain.mcp.app", reason="brain-mcp (TASK-014) is not on this branch yet")

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from brain.drive import FakeDrive  # noqa: E402
from brain.indexer import Indexer  # noqa: E402
from brain.mcp.access import Access, domain_visible  # noqa: E402
from brain.mcp.app import create_app as create_brain_app  # noqa: E402
from brain.mcp.auth import HubAuth  # noqa: E402
from brain.state import IndexerState  # noqa: E402
from hub.agents.brain_hook import BrainCacheClearer  # noqa: E402
from hub.agents.service import create_permanent  # noqa: E402
from hub.app import create_app as create_hub_app  # noqa: E402
from hub.auth import scopes as sc  # noqa: E402
from hub.config import Settings  # noqa: E402

URL = "http://127.0.0.1:8710/mcp"
ACME = "---\nsummary: ZZAcmeSummary client\n---\nWorks with [[Kareem]] and [[Roadmap]]."
KAREEM = "---\ntype: person\nsummary: ZZKareemSummary partner\n---\nPartner of [[Acme]]."
ROADMAP = "---\nsummary: ZZRoadmapSummary plan\n---\nPlan for [[Acme]]."


# ------------------------------------------------------------------ an in-memory reader
class GraphReader:
    """BrainReader over FakeGraph, applying brain-mcp's own domain rule. Only what the e2e
    scenarios call is implemented."""

    def __init__(self, graph: FakeGraph) -> None:
        self.g = graph

    def _ptr(self, f: Any, n: Any) -> dict[str, Any]:
        return {
            "drive_id": f.drive_id, "title": n.title, "type": n.type, "summary": n.summary,
            "tags": n.tags, "path": f.path, "web_url": f.web_url, "modified_time": f.modified_time,
            "domain": n.domain, "status": n.status, "superseded": False,
        }  # fmt: skip

    def _vis(self, a: Access) -> list[tuple[Any, Any]]:
        return [(f, n) for f, n in self.g.notes.values() if domain_visible(a, n.domain)]

    vector_enabled = False

    async def search(self, a, query, k, type_, tags, mode="hybrid"):
        q = query.casefold()
        hits = [
            {**self._ptr(f, n), "score": 1.0}
            for f, n in self._vis(a)
            if q in " ".join([n.title, n.summary, *n.aliases, *n.tags]).casefold()
        ]
        return hits[:k]

    async def pointer(self, a, drive_id):
        for f, n in self._vis(a):
            if f.drive_id == drive_id:
                return {**self._ptr(f, n), "md5": f.md5, "size": f.size, "mime_type": f.mime_type,
                        "metadata_only": n.metadata_only, "folder_id": f.folder_id}  # fmt: skip
        return None

    async def find(self, a, drive_id, title):
        for f, n in self._vis(a):
            if f.drive_id == drive_id or (
                drive_id is None and n.title.casefold() == (title or "").casefold()
            ):
                return self._ptr(f, n)
        return None

    def _targets(self, a, note):
        titles = {n.title.casefold(): (f, n) for f, n in self._vis(a)}
        out = []
        for link in note.links:
            hit = titles.get(link.target.casefold())
            out.append(
                ("Note", hit[0].drive_id, hit[1].title) if hit else ("Stub", None, link.target)
            )
        return out

    async def relations(self, a, drive_id):
        f, n = self.g.notes[drive_id]
        out = [{"type": "LINKS_TO", "target": t, "kind": kind, "relation_kind": None}
               for kind, _id, t in self._targets(a, n)]  # fmt: skip
        inc = sum(
            1 for f2, n2 in self._vis(a) if any(x[1] == drive_id for x in self._targets(a, n2))
        )
        return {"outgoing": out, "incoming_count": inc}

    async def neighbors(self, a, drive_id, depth, rel_types, direction, limit):
        f, n = self.g.notes[drive_id]
        nodes = {drive_id: {"id": drive_id, "title": n.title, "kind": "Note"}}
        edges = []
        for kind, tid, t in self._targets(a, n):
            key = tid or "stub:" + t
            nodes.setdefault(key, {"id": key, "title": t, "kind": kind})
            edges.append({"from": drive_id, "to": key, "type": "LINKS_TO"})
        for f2, n2 in self._vis(a):
            if any(x[1] == drive_id for x in self._targets(a, n2)):
                nodes.setdefault(
                    f2.drive_id, {"id": f2.drive_id, "title": n2.title, "kind": "Note"}
                )
                edges.append({"from": f2.drive_id, "to": drive_id, "type": "LINKS_TO"})
        return {"nodes": list(nodes.values()), "edges": edges}

    async def backlinks(self, a, drive_id, limit):
        return [self._ptr(f, n) | {"relation": "LINKS_TO"} for f, n in self._vis(a)
                if any(x[1] == drive_id for x in self._targets(a, n))]  # fmt: skip

    async def unresolved(self, a, limit):
        names: dict[str, set[str]] = {}
        for _f, n in self._vis(a):
            for kind, _id, t in self._targets(a, n):
                if kind == "Stub":
                    names.setdefault(t, set()).add(n.title)
        return [
            {"name": k, "referrers": len(v), "linked_from": sorted(v)} for k, v in names.items()
        ]

    async def index_age_s(self):
        return 1.0

    async def ping(self):
        return True


# ------------------------------------------------------------------ the stack
@dataclass
class World:
    drive: FakeDrive
    root: str
    area: str
    graph: Any
    indexer: Indexer
    hub: Any
    brain: Any
    hub_admin: str
    ids: dict[str, str]

    def agent_token(self, token: str) -> Any:
        @contextlib.asynccontextmanager
        async def session() -> AsyncIterator[ClientSession]:
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=self.brain), base_url="http://127.0.0.1:8710",
                headers={"authorization": f"Bearer {token}"},
            )  # fmt: skip
            async with http, streamable_http_client(URL, http_client=http) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    yield s

        return session()

    async def make_agent(self, id: str, tier: str, scopes: list[str]) -> str:
        made = await create_permanent(
            self.hub.state.db, None, id=id, kind="claude_code", tier=tier, scopes=scopes
        )
        return made.token

    async def revoke(self, agent_id: str) -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.hub), base_url="http://hub"
        ) as c:
            r = await c.delete(
                f"/v1/agents/{agent_id}", headers={"Authorization": f"Bearer {self.hub_admin}"}
            )
        return r.status_code


def parse(res: Any) -> Any:
    text = res.content[0].text if res.content else ""
    try:
        return json.loads(text)
    except ValueError:
        return text


@contextlib.asynccontextmanager
async def world(tmp_path, backend: str, hook_url: bool = True) -> AsyncIterator[World]:
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    biz = drive.add_folder("Business", root)
    area = drive.add_folder("MHB", biz)
    ids = {
        "Acme": drive.add_file("Acme.md", ACME, area),
        "Kareem": drive.add_file("Kareem.md", KAREEM, area),
        "Roadmap": drive.add_file("Roadmap.md", ROADMAP, area),
    }
    if backend == "neo4j":
        from neo4j import AsyncGraphDatabase

        from brain.graph import Neo4jGraph
        from brain.mcp.reader import Neo4jReader

        uri, pw = os.environ["NEO4J_TEST_URI"], os.environ["NEO4J_TEST_PASSWORD"]
        user = os.environ.get("NEO4J_TEST_USER", "neo4j")
        graph: Any = Neo4jGraph.connect(uri, user, pw)
        await graph.ensure_schema()
        await graph.clear_all()
        driver = AsyncGraphDatabase.driver(uri, auth=(user, pw))
        reader: Any = Neo4jReader(driver)
    else:
        graph = FakeGraph()
        reader = GraphReader(graph)
    state = await IndexerState.open(":memory:")
    indexer = Indexer(drive, graph, state, root)
    await indexer.bootstrap()

    hub = create_hub_app(Settings(db_path=str(tmp_path / "hub.db"), reaper_interval_s=0))
    async with hub.router.lifespan_context(hub):
        admin = await create_permanent(
            hub.state.db, None, id="ayman", kind="human", tier="owner",
            scopes=sorted(sc.ALL_SCOPES), allow_owner=True,
        )  # fmt: skip
        svc = await create_permanent(
            hub.state.db,
            None,
            id="brain-svc",
            kind="sdk_worker",
            tier="local",
            scopes=["auth:introspect"],
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=hub), base_url="http://hub")
        brain = create_brain_app(reader, drive, HubAuth(client, svc.token))
        if hook_url:  # the hub tells brain-mcp to forget cached tokens on revoke
            token_file = tmp_path / "brain-service-token"
            token_file.write_text(svc.token)
            token_file.chmod(0o600)
            hub.state.brain_cache = BrainCacheClearer(
                "http://127.0.0.1:8710", str(token_file),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=brain)),
            )  # fmt: skip
        async with brain.router.lifespan_context(brain):
            try:
                yield World(drive, root, area, graph, indexer, hub, brain, admin.token, ids)
            finally:
                if backend == "neo4j":
                    await graph.clear_all()
                    await graph.close()
                    await driver.close()
                await state.close()


BACKENDS = ["fake"] + (["neo4j"] if os.environ.get("NEO4J_TEST_URI") else [])
LOCAL = ["brain:read", "brain:read_content", "hub:read"]


async def snapshot(w: World, token: str) -> dict[str, Any]:
    """What an agent can learn about Kareem through every tool."""
    out: dict[str, Any] = {}
    async with w.agent_token(token) as s:
        out["search_title"] = parse(await s.call_tool("search_notes", {"query": "Kareem"}))
        out["search_text"] = parse(await s.call_tool("search_notes", {"query": "ZZKareemSummary"}))
        out["get_by_id"] = await s.call_tool("get_note", {"drive_id": w.ids["Kareem"]})
        out["get_by_title"] = await s.call_tool("get_note", {"title": "Kareem"})
        out["neighbors"] = parse(
            await s.call_tool("neighbors", {"drive_id": w.ids["Acme"], "depth": 2})
        )
        out["backlinks"] = parse(await s.call_tool("backlinks", {"drive_id": w.ids["Acme"]}))
        out["unresolved"] = parse(await s.call_tool("unresolved_links", {}))
    return out


def assert_kareem_is_gone(snap: dict[str, Any], w: World) -> None:
    kid = w.ids["Kareem"]
    assert snap["search_text"]["results"] == []  # full text: its summary is not findable
    assert not [r for r in snap["search_title"]["results"] if r["drive_id"] == kid]
    assert snap["get_by_id"].is_error and snap["get_by_title"].is_error
    flat = json.dumps({k: v for k, v in snap.items() if not hasattr(v, "is_error")})
    for needle in (kid, "ZZKareemSummary", "Kareem.md"):
        assert needle not in flat, needle
    # what remains of the name is only the dangling link text written in Acme itself (a stub)
    assert all(n["id"] != kid for n in snap["neighbors"]["nodes"])
    assert all(r["drive_id"] != kid for r in snap["backlinks"]["results"])


@pytest.mark.parametrize("backend", BACKENDS)
async def test_baseline_everything_is_visible(tmp_path, backend):
    async with world(tmp_path, backend) as w:
        tok = await w.make_agent("alice", "local", LOCAL)
        snap = await snapshot(w, tok)
        assert [r["drive_id"] for r in snap["search_title"]["results"]] == [w.ids["Kareem"]]
        assert snap["search_text"]["results"], "full-text finds the summary"
        assert not snap["get_by_id"].is_error
        assert {n["id"] for n in snap["neighbors"]["nodes"]} >= {
            w.ids["Acme"],
            w.ids["Kareem"],
            w.ids["Roadmap"],
        }
        async with w.agent_token(tok) as s:
            body = parse(await s.call_tool("read_note", {"drive_id": w.ids["Kareem"]}))
            assert "Partner of [[Acme]]" in body["content"]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("mode", ["delete", "trash", "private", "move_out", "private_folder"])
async def test_a_removed_note_disappears_everywhere(tmp_path, backend, mode):
    async with world(tmp_path, backend) as w:
        local = await w.make_agent("alice", "local", LOCAL)
        public = await w.make_agent("pub", "public", ["hub:read", "brain:read:business"])
        kid = w.ids["Kareem"]
        if mode == "delete":
            w.drive.remove(kid)
        elif mode == "trash":
            w.drive.trash(kid)
        elif mode == "private":
            w.drive.edit(
                kid,
                "---\nvisibility: private\nsummary: ZZKareemSummary partner\n---\nPartner of [[Acme]].",
            )
        elif mode == "move_out":
            w.drive.move(kid, w.drive.add_folder("Elsewhere"))
        elif mode == "private_folder":
            w.drive.move(kid, w.drive.add_folder("_Private", w.root))
        # BEFORE the next index run read_note is already refused (live re-check, fail closed)
        async with w.agent_token(local) as s:
            assert (await s.call_tool("read_note", {"drive_id": kid})).is_error
        await w.indexer.poll_once()
        for token in (local, public):
            assert_kareem_is_gone(await snapshot(w, token), w)
        async with w.agent_token(local) as s:
            assert (await s.call_tool("read_note", {"drive_id": kid})).is_error
        assert kid not in {f.drive_id for f, _ in getattr(w.graph, "notes", {}).values()}


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_note_moved_between_areas_changes_who_can_see_it(tmp_path, backend):
    async with world(tmp_path, backend) as w:
        local = await w.make_agent("alice", "local", LOCAL)
        biz_only = await w.make_agent("pub", "public", ["hub:read", "brain:read:business"])
        kid = w.ids["Kareem"]
        personal = w.drive.add_folder("Personal", w.root)
        w.drive.move(kid, personal)  # out of business/*
        await w.indexer.poll_once()
        assert_kareem_is_gone(await snapshot(w, biz_only), w)
        snap = await snapshot(w, local)  # the all-domains reader still sees it, in its new domain
        assert [r["domain"] for r in snap["search_title"]["results"]] == ["personal"]


# ------------------------------------------------------------------ revocation
@pytest.mark.parametrize("backend", ["fake"])
async def test_revoking_a_token_stops_it_in_brain_mcp_at_once(tmp_path, backend):
    async with world(tmp_path, backend) as w:
        tok = await w.make_agent("alice", "local", LOCAL)
        async with w.agent_token(tok) as s:
            assert not (
                await s.call_tool("search_notes", {"query": "Acme"})
            ).is_error  # cached 60 s
        assert await w.revoke("alice") == 200  # the hub POSTs /internal/cache/clear
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=w.brain), base_url="http://127.0.0.1:8710"
        )
        async with http:
            r = await http.post("/mcp", json={}, headers={"authorization": f"Bearer {tok}"})
        assert r.status_code == 401


@pytest.mark.parametrize("backend", ["fake"])
async def test_without_the_hook_a_revoked_token_works_until_the_cache_expires(tmp_path, backend):
    """Control for the test above: the cache clear is what makes revocation immediate."""
    async with world(tmp_path, backend, hook_url=False) as w:
        tok = await w.make_agent("alice", "local", LOCAL)
        async with w.agent_token(tok) as s:
            await s.call_tool("search_notes", {"query": "Acme"})
        assert await w.revoke("alice") == 200
        async with w.agent_token(tok) as s:  # still accepted: cached for up to 60 s
            assert not (await s.call_tool("search_notes", {"query": "Acme"})).is_error
