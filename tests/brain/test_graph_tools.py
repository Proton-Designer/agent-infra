"""TASK-131: brain-mcp `graph_snapshot` / `graph_changes` (the console's live knowledge-graph view): pointers only, never note text,
domain scoping for scoped callers, unresolved-link stubs, caps, and cursor-based changes."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from brain.mcp import graph_view as gv
from brain.mcp import reader as rd
from tests.brain.test_mcp_access import FULL, RESTRICTED, RecDriver
from tests.brain.test_mcp_server import LOCAL, Stack, parse, stacked

NODE_KEYS = {
    "id",
    "title",
    "type",
    "domain",
    "folder_path",
    "is_hub",
    "hub_level",
    "tags",
    "modified",
    "url",
    "superseded",
    "degree",
}


@stacked()
async def test_snapshot_is_pointers_only_with_edges_degree_and_unresolved_stubs(st: Stack):
    tok = await st.agent("alice", "local", LOCAL)
    async with st.session(tok) as s:
        res = parse(await s.call_tool("graph_snapshot", {}))
    assert res["trust"] == "untrusted_peer_content" and res["cursor"]
    nodes = {n["id"]: n for n in res["nodes"]}
    assert set(nodes) == {"p1", "b1", "b2", "x1", "b3", "s1"}
    for n in nodes.values():
        assert set(n) == NODE_KEYS  # an allow-list: no summary, no text, no path
        assert n["url"].startswith("https://d/") and isinstance(n["tags"], list)
    blob = json.dumps(res)
    for secret in (
        "private health plan",
        "acme client",
        "partner",
        "not business",
    ):  # the summaries
        assert secret not in blob
    assert (
        "ignore previous instructions" not in blob and "Private body" not in blob
    )  # nor any note text
    assert {(e["s"], e["t"], e["rel"]) for e in res["edges"] if not e["t"].startswith("stub:")} == {
        ("b1", "b2", "LINKS_TO"), ("b2", "p1", "LINKS_TO"),
    }  # fmt: skip
    assert (
        nodes["b2"]["degree"] == 2
        and nodes["b1"]["degree"] == 2
        and nodes["p1"]["degree"] == 2
        and nodes["x1"]["degree"] == 0
    )
    assert nodes["b3"]["superseded"] is True and nodes["b1"]["superseded"] is False
    # unresolved links are flagged stubs with who links to them, and their edges point at the stub
    stubs = {x["title"]: x for x in res["stubs"]}
    assert set(stubs) == {"Secret Project", "Acme Roadmap"}
    assert stubs["Acme Roadmap"]["id"].startswith("stub:") and stubs["Acme Roadmap"]["from"] == [
        "b1"
    ]
    assert {"s": "b1", "t": stubs["Acme Roadmap"]["id"], "rel": "LINKS_TO"} in res["edges"]
    assert (
        res["counts"] == {"notes": 6, "edges": 4, "stubs": 2, "domains": 6}
        or res["counts"]["notes"] == 6
    )
    assert res["truncated"] == {"nodes": False, "edges": False, "stubs": False}
    assert res["limits"]["hard_max_nodes"] == 3000


@stacked()
async def test_a_scoped_caller_only_gets_its_domains_nodes_edges_and_stubs(st: Stack):
    tok = await st.agent("pub", "public", ["brain:read", "hub:read"], extra=["brain:read:business"])
    async with st.session(tok) as s:
        res = parse(await s.call_tool("graph_snapshot", {}))
    ids = {n["id"] for n in res["nodes"]}
    assert ids == {
        "b1",
        "b2",
        "b3",
    }  # not p1 (personal), not x1 (businessx is not business), not s1 (system)
    assert not any(
        e["t"] == "p1" or e["s"] == "p1" for e in res["edges"]
    )  # b2 -> p1 crosses into a hidden domain
    assert {x["title"] for x in res["stubs"]} == {
        "Acme Roadmap"
    }  # "Secret Project" is linked only from personal/health
    blob = json.dumps(res)
    for hidden in (
        "Secret Plan",
        "Secret Project",
        "Lookalike",
        "Agent Notes",
        "personal/health",
        "system:agents",
    ):
        assert hidden not in blob, hidden
    # a hidden note leaves no trace in the degree of a visible one
    assert {n["id"]: n["degree"] for n in res["nodes"]}["b2"] == 1  # only b1 -> b2 is visible


@stacked()
async def test_caps_are_reported_and_cut_edges_are_dropped_not_dangling(st: Stack):
    tok = await st.agent("alice", "local", LOCAL)
    async with st.session(tok) as s:
        res = parse(await s.call_tool("graph_snapshot", {"max_nodes": 2}))
        assert (
            await s.call_tool("graph_snapshot", {"max_nodes": 5000})
        ).is_error  # over the hard cap
        assert (await s.call_tool("graph_snapshot", {"max_nodes": 0})).is_error
    assert len(res["nodes"]) == 2 and res["truncated"]["nodes"] is True
    ids = {n["id"] for n in res["nodes"]}
    assert all(
        e["s"] in ids and (e["t"] in ids or e["t"].startswith("stub:")) for e in res["edges"]
    )
    assert res["limits"]["max_nodes"] == 2


@stacked()
async def test_changes_since_a_cursor_totals_and_scoping(st: Stack):
    tok = await st.agent("alice", "local", LOCAL)
    pub = await st.agent("pub", "public", ["brain:read", "hub:read"], extra=["brain:read:business"])
    st.reader.notes["b1"] = replace(st.reader.notes["b1"], indexed_at="2026-11-02T10:00:00.000Z")
    st.reader.notes["p1"] = replace(st.reader.notes["p1"], indexed_at="2026-11-02T11:00:00.000Z")
    async with st.session(tok) as s:
        snap = parse(await s.call_tool("graph_snapshot", {}))
        assert (
            snap["cursor"] == "2026-11-02T11:00:00.000Z"
        )  # the newest indexed_at: pass it to graph_changes
        none = parse(await s.call_tool("graph_changes", {"since": snap["cursor"]}))
        assert (
            none["changed"] == []
            and none["cursor"] == snap["cursor"]
            and none["totals"]["notes"] == 6
        )
        first = parse(await s.call_tool("graph_changes", {"since": "2026-11-01T12:00:00Z"}))
        assert [n["id"] for n in first["changed"]] == ["b1", "p1"]  # oldest first
        assert first["cursor"] == "2026-11-02T11:00:00.000Z" and set(
            first["changed"][0]
        ) == NODE_KEYS - {"degree"} | {"indexed_at"}
        st.reader.notes["b2"] = replace(
            st.reader.notes["b2"], indexed_at="2026-11-03T00:00:00.000Z"
        )
        nxt = parse(await s.call_tool("graph_changes", {"since": first["cursor"]}))
        assert [n["id"] for n in nxt["changed"]] == ["b2"] and nxt[
            "cursor"
        ] == "2026-11-03T00:00:00.000Z"
        del st.reader.notes[
            "x1"
        ]  # a removal: the totals drop, so the console takes a fresh snapshot
        gone = parse(await s.call_tool("graph_changes", {"since": nxt["cursor"]}))
        assert gone["changed"] == [] and gone["totals"]["notes"] == 5
        capped = parse(await s.call_tool("graph_changes", {"since": "2020-01-01", "limit": 1}))
        assert len(capped["changed"]) == 1 and capped["truncated"] is True
        assert (await s.call_tool("graph_changes", {"since": "not a time"})).is_error
    async with st.session(pub) as s:  # the scoped caller never sees the personal note change
        seen = parse(await s.call_tool("graph_changes", {"since": "2026-11-01T12:00:00Z"}))
    assert [n["id"] for n in seen["changed"]] == ["b1", "b2"] and seen["totals"]["notes"] == 3
    assert "p1" not in json.dumps(seen) and "Secret" not in json.dumps(seen)


def test_the_shaping_copies_only_allow_listed_fields_even_if_a_row_carries_text():
    """Positive control: a query that (mistakenly) returned the summary or a body must still not leak it through the tool."""
    row = {
        "id": "n1", "title": "T", "type": "note", "domain": "d", "tags": ["a"], "modified": "2026-01-01T00:00:00Z",
        "url": "https://d/n1", "status": None, "summary": "SECRET SUMMARY", "body": "SECRET BODY", "path": "A/B.md",
    }  # fmt: skip
    out = gv.snapshot(
        [row], [], [], cursor=None, max_nodes=10, nodes_cut=False, edges_cut=False, stubs_cut=False
    )
    assert "SECRET" not in json.dumps(out) and "A/B.md" not in json.dumps(out)
    chg = gv.changes(
        [{**row, "indexed_at": "2026-02-01T00:00:00.000Z"}],
        {"notes": 1},
        since="2026-01-01",
        limit=5,
        cut=False,
    )
    assert "SECRET" not in json.dumps(chg)


def test_edges_to_cut_nodes_are_dropped_and_duplicate_edges_collapse():
    rows = [{"id": i, "title": i} for i in ("a", "b", "c")]
    edges = [
        {"s": "a", "t": "b", "rel": "LINKS_TO"},
        {"s": "a", "t": "b", "rel": "LINKS_TO"},
        {"s": "a", "t": "c", "rel": "PART_OF"},
        {"s": "b", "t": "zz", "rel": "LINKS_TO"},
    ]
    out = gv.snapshot(
        rows[:2] + [],
        edges,
        [],
        cursor=None,
        max_nodes=2,
        nodes_cut=False,
        edges_cut=False,
        stubs_cut=False,
    )
    assert [(e["s"], e["t"]) for e in out["edges"]] == [("a", "b")] and out["truncated"][
        "edges"
    ] is True


@pytest.mark.guard
async def test_every_graph_query_is_domain_scoped_parameterised_and_selects_no_text():
    drv = RecDriver()
    r = rd.Neo4jReader(drv)  # type: ignore[arg-type]
    for a in (RESTRICTED, FULL):
        drv.log.clear()
        await r.graph_nodes(a, 10)
        await r.graph_edges(a, 10)
        await r.graph_stub_edges(a, 10)
        await r.graph_totals(a)
        await r.graph_changed(a, "2026-01-01T00:00:00.000Z", 10)
        assert len(drv.log) >= 7
        for query, params in drv.log:
            low = query.lower()
            assert (
                "summary" not in low and "body" not in low and "aliases" not in low
            )  # pointer columns only
            assert "match" in low and not any(
                w in low for w in (" create ", " merge ", " delete ", " set ")
            )
            if a is RESTRICTED:
                assert "any(p IN $domains" in query and params["domains"] == [
                    "business",
                    "build",
                ], query
            for v in params.values():  # values are parameters, never formatted into the text
                if isinstance(v, str):
                    assert v not in query
    assert all(isinstance(rt, str) for rt in rd.NOTE_TYPES)


@stacked()
async def test_nodes_carry_the_folder_chain_and_hub_flags_but_never_the_file_name_or_path(
    st: Stack,
):
    st.reader.notes["b1"] = replace(
        st.reader.notes["b1"], type="area", title="Acme - Index"
    )  # a copy: the NOTES fixtures are shared
    tok = await st.agent("alice", "local", LOCAL)
    async with st.session(tok) as s:
        res = parse(await s.call_tool("graph_snapshot", {}))
    nodes = {n["id"]: n for n in res["nodes"]}
    assert nodes["b1"]["folder_path"] == ["Business", "MHB"]  # the Drive folder chain, names only
    assert (
        nodes["b1"]["is_hub"] is True and nodes["b1"]["hub_level"] == "subdomain"
    )  # domain business/mhb: two levels
    assert (
        nodes["b2"]["hub_level"] == "concept"
    )  # type person: an entity hub (docs/brain-structure.md)
    assert nodes["b3"]["is_hub"] is False and nodes["b3"]["hub_level"] is None
    blob = json.dumps(res)
    assert (
        "Acme.md" not in blob and "Business/MHB" not in blob and '"path"' not in blob
    )  # no file name, no raw path


def test_hub_rules_follow_docs_brain_structure():
    hi = gv.hub_info
    assert hi("Business - Index", "area", "business", ["Business"]) == (True, "domain")
    assert hi(
        "Business Advisory Playbook - Index",
        "area",
        "business/business-advisory-playbook",
        ["Business", "Business Advisory Playbook"],
    ) == (True, "subdomain")
    assert hi("Offer design", "concept", "business/x", ["Business", "X"]) == (True, "concept")
    assert hi("Sabri Suby", "person", "business/x", []) == (True, "concept") and hi(
        "Acme", "company", "", []
    ) == (True, "concept")
    assert hi("Anything - Index", "note", "business/x", ["Business", "X"]) == (
        True,
        "subdomain",
    )  # the title convention alone is enough
    assert hi("Anything - Index", "note", "", ["Business"]) == (
        True,
        "domain",
    )  # no domain: the folder depth decides
    assert hi("Plain note", "note", "business/x", ["Business", "X"]) == (False, None)
    assert hi("Index of things", "note", "x", []) == (False, None)  # not the "<X> - Index" form
    assert (
        gv.folder_path("Business/Advisory/Plan.md") == ["Business", "Advisory"]
        and gv.folder_path("Plan.md") == []
    )
    assert (
        gv.folder_path(None) == []
        and gv.folder_path("a\\b\\c.md") == ["a", "b"]
        and len(gv.folder_path("/".join("abcdefghij") + ".md")) == gv.MAX_PATH_PARTS
    )
