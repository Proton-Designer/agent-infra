"""W2-5 on a real Neo4j (same skip rules as test_graph_live.py): an agent without the Deen grant gets no Deen note, title, tag,
type or count out of ANY tool, and a removed note leaves its title nowhere a reader of another name can see it."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from brain.graph import Neo4jGraph
from brain.mcp import tools
from brain.mcp.access import Access, from_introspection
from brain.mcp.reader import Neo4jReader
from brain.model import DriveFile, GenericRelation, Link, ParsedNote
from tests.brain.mcp_fakes import FakeSource
from tests.brain.test_graph_live import connection, g, rows  # noqa: F401  (fixtures)

# everything that exists only in the Deen note (casefolded)
SECRETS = ("tahajjud", "zzsummary", "zztag", "zztype", "zzbody", "personal/deen", "deenid")
FINDERS = {"query": "tahajjud zzsummary night zztag"}


def agent(*domains: str) -> Access:
    scopes = [f"brain:read:{d}" for d in domains] + ["brain:read_content"]
    got = from_introspection({"agent_id": "cloud", "tier": "external", "scopes": scopes})
    assert got is not None
    return got


OWNER = from_introspection(
    {"agent_id": "own", "tier": "owner", "scopes": ["brain:read", "brain:read_content"]}
)


async def put(g: Neo4jGraph, did: str, path: str, domain: str, **kw: Any) -> None:  # noqa: F811
    title = path.rsplit("/", 1)[-1][:-3]
    await g.upsert_note(
        DriveFile(drive_id=did, name=title + ".md", mime_type="text/markdown", path=path, folder_id="fold-" + did,
                  modified_time="2026-11-02T00:00:00Z", md5="m", size=10),
        ParsedNote(title=title, slug=title.casefold().replace(" ", "-"), domain=domain, **kw),
    )  # fmt: skip


@pytest.fixture
async def world(g: Neo4jGraph):  # noqa: F811
    await put(g, "deenid1", "Personal/Deen/Tahajjud Log.md", "personal/deen", summary="zzsummary", tags=["zztag"],
              type="zztype", aliases=["night plan"], links=[Link("Garden", 1), Link("Zzbody Stub", 1)],
              relations={"PART_OF": ["Acme"]}, generic_relations=[GenericRelation("guides", "Garden")])  # fmt: skip
    # visible notes: Garden never writes the Deen note's title, only its alias
    await put(
        g, "per1", "Personal/Garden.md", "personal", summary="plants", links=[Link("night plan", 1)]
    )
    await put(
        g, "biz1", "Business/Acme.md", "business", summary="client", links=[Link("Garden", 1)]
    )
    await g.resolve_stubs()
    await rows(g, "CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
    reader = Neo4jReader(g._driver)  # noqa: SLF001
    source = FakeSource({"deenid1": "zzbody", "per1": "plants", "biz1": "client"})
    return g, reader, source


def ctx(reader: Neo4jReader, source: FakeSource, who: Access, **over: Any) -> Any:
    state = SimpleNamespace(reader=reader, source=source, limiter=None, usage=None, budgets=False, search="v1",
                            reindexer=None, proposals_db=None, state_path="", usage_db="", index_tokens=1500, ppr=False)  # fmt: skip
    for key, value in over.items():
        setattr(state, key, value)
    request = SimpleNamespace(scope={"brain_access": who, "brain_state": state})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def call(c: Any, name: str, **kw: Any) -> str:
    """The tool's answer or its error, as one casefolded string."""
    try:
        return json.dumps(await tools.REGISTRY[name].fn(c, **kw), ensure_ascii=False).casefold()
    except Exception as e:  # noqa: BLE001
        return f"error {e}".casefold()


# every tool a non-admin has, aimed at the Deen note wherever it takes a target
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("search_notes", dict(FINDERS)),
    ("search_notes", dict(FINDERS, type="zztype")),
    ("search_notes", dict(FINDERS, tags=["zztag"])),
    ("get_note", {"drive_id": "deenid1"}),
    ("get_note", {"title": "Tahajjud Log"}),
    ("get_note", {"drive_id": "per1"}),
    ("get_note", {"drive_id": "biz1"}),
    ("neighbors", {"drive_id": "deenid1", "depth": 3}),
    ("neighbors", {"drive_id": "per1", "depth": 3}),
    ("neighbors", {"drive_id": "biz1", "depth": 3}),
    ("backlinks", {"drive_id": "deenid1"}),
    ("backlinks", {"drive_id": "per1"}),
    ("backlinks", {"drive_id": "biz1"}),
    ("path_between", {"a": "per1", "b": "deenid1"}),
    ("path_between", {"a": "per1", "b": "biz1", "max_depth": 6}),
    ("list_notes", {}),
    ("list_notes", {"folder": "Personal/Deen"}),
    ("list_notes", {"type": "zztype"}),
    ("list_notes", {"tag": "zztag"}),
    ("list_tags", {}),
    ("list_types", {}),
    ("recent_changes", {}),
    ("unresolved_links", {}),
    ("graph_stats", {}),
    ("graph_snapshot", {}),
    ("graph_changes", {"since": "2000-01-01T00:00:00Z"}),
    ("read_note", {"drive_id": "deenid1"}),
    ("brain_index", {}),
    ("brain_index", {"domain": "personal/deen"}),
]  # fmt: skip


@pytest.mark.guard
def test_every_tool_a_caller_can_have_is_covered():
    covered = {name for name, _ in CALLS}
    optional = set(
        tools.PROPOSAL_TOOLS
    )  # propose/list need a store; test_proposals covers their pointer check
    every = {name for name, spec in tools.REGISTRY.items() if not spec.admin}
    assert every - covered - optional == set()


@pytest.mark.parametrize(
    "search,ppr", [("v1", False), ("hybrid", False), ("hybrid", True)], ids=["v1", "hybrid", "ppr"]
)
async def test_no_tool_gives_a_caller_without_the_grant_anything_of_a_deen_note(world, search, ppr):
    _, reader, source = world
    for who in (agent("personal", "business"), agent("business")):
        c = ctx(reader, source, who, search=search, ppr=ppr)
        for name, kw in CALLS:
            answer = await call(c, name, **kw)
            asked = json.dumps(kw).casefold()
            for secret in SECRETS:
                if secret not in asked:  # a refusal may repeat what the caller itself sent
                    assert secret not in answer, (name, kw, secret, answer[:300])
            assert "internal error" not in answer, (name, kw, answer)
    # counts: exactly the visible notes, tags and types
    both = ctx(reader, source, agent("personal", "business"), search=search, ppr=ppr)
    stats = json.loads(await call(both, "graph_stats"))["stats"]
    assert (stats["notes"], stats["domains"]) == (2, 2)
    assert json.loads(await call(both, "list_types"))["types"] == [{"name": "note", "count": 2}]
    snapshot = json.loads(await call(both, "graph_snapshot"))
    assert len(snapshot["nodes"]) == 2
    # positive control: the same calls do show it to the owner
    own = ctx(reader, source, OWNER, search=search)  # type: ignore[arg-type]
    for name, kw in (
        ("search_notes", FINDERS),
        ("get_note", {"drive_id": "deenid1"}),
        ("list_tags", {}),
    ):
        assert "zz" in await call(own, name, **kw), name


async def test_a_removed_note_leaves_no_title_behind_for_whoever_linked_it_by_another_name(world):
    graph, reader, source = world
    await graph.delete_note("deenid1")  # what turning private does
    stored = await rows(graph, "MATCH (s:Stub) RETURN s.name AS name, s.display AS display")
    assert all("tahajjud" not in (r["display"] or "").casefold() for r in stored), stored
    # a graph written before this change still holds it: the reader does not hand it out
    await rows(graph, "MATCH (s:Stub {name: 'night plan'}) SET s.display = 'Tahajjud Log'")
    for who in (agent("personal", "business"), OWNER):
        c = ctx(reader, source, who)  # type: ignore[arg-type]
        for name, kw in (("get_note", {"drive_id": "per1"}), ("neighbors", {"drive_id": "per1"}),
                         ("unresolved_links", {}), ("graph_snapshot", {})):  # fmt: skip
            answer = await call(c, name, **kw)
            assert "night plan" in answer and "tahajjud" not in answer, (name, answer)
