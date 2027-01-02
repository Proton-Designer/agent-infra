"""Query-safety and transaction-shape tests for brain/graph.py against a recording driver: no
Neo4j needed. (Behaviour on a real database: tests/brain/test_graph_live.py.)"""

from __future__ import annotations

import re
from typing import Any

import pytest

from brain import cypher as q
from brain.graph import Neo4jGraph, name_keys, note_properties
from brain.model import RELATION_WHITELIST, DriveFile, GenericRelation, Link, ParsedNote
from brain.ports import IndexerRun

EVIL = "x`) DETACH DELETE n //"


class FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def consume(self):
        return None

    def __aiter__(self):
        async def gen():
            for r in self._rows:
                yield r

        return gen()

    async def single(self):
        return self._rows[0] if self._rows else None


class FakeTx:
    def __init__(self, driver: FakeDriver) -> None:
        self.d = driver
        self.log, self.resolve = driver.log, driver.resolve

    async def run(self, query: str, **params: Any) -> FakeResult:
        self.log.append((query, params))
        if query == q.RESOLVE_KEYS:
            rows = []
            for k, v in self.resolve.items():
                if k in params["keys"]:
                    drive_id, amb = v if isinstance(v, tuple) else (v, False)
                    rows.append({"key": k, "drive_id": drive_id, "ambiguous": amb})
            return FakeResult(rows)
        if query == q.OLD_STATE:
            return FakeResult([{"keys": list(self.d.old_keys), "tags": list(self.d.old_tags)}])
        if query == q.WAITING_STUBS:
            return FakeResult([{"c": self.d.waiting}])
        if query == q.SHARED_KEYS:
            return FakeResult([{"c": self.d.shared}])
        if query == q.DELETE_RESOLVED_STUBS:
            return FakeResult([{"c": 2}])
        return FakeResult([])


class FakeSession:
    def __init__(self, driver: FakeDriver) -> None:
        self.d = driver

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute_write(self, work):
        self.d.transactions += 1
        return await work(FakeTx(self.d))

    async def execute_read(self, work):
        return await work(FakeTx(self.d))

    async def run(self, query: str, **params: Any):
        self.d.auto.append(query)
        return FakeResult([])


class FakeDriver:
    def __init__(
        self,
        resolve: dict[str, Any] | None = None,
        old_keys: tuple[str, ...] = (),
        old_tags: tuple[str, ...] = (),
        waiting: int = 0,
        shared: int = 0,
    ) -> None:
        self.old_keys, self.old_tags, self.waiting, self.shared = (
            old_keys,
            old_tags,
            waiting,
            shared,
        )
        self.log: list[tuple[str, dict[str, Any]]] = []
        self.auto: list[str] = []
        self.transactions = 0
        self.resolve = resolve or {}

    def session(self, database=None):
        return FakeSession(self)

    async def close(self):
        pass


def _file(**kw: Any) -> DriveFile:
    base = dict(
        drive_id="f1", name="Note.md", mime_type="text/markdown", path="Business/MHB/Note.md",
        folder_id="fold1", modified_time="2026-11-21T00:00:00Z", md5="abc", size=10,
    )  # fmt: skip
    return DriveFile(**{**base, **kw})


def _note(**kw: Any) -> ParsedNote:
    base = dict(
        title="Note", type="project", slug="note", aliases=["N"], tags=["a", "b"], summary="s",
        summary_source="explicit", domain="business/mhb",
        relations={"PART_OF": ["Ventures"], "OWNER": ["Ayman"]},
        generic_relations=[GenericRelation("mentors", "Kareem")],
        links=[Link("Neo4j", 2), Link("Ventures", 1)],
    )  # fmt: skip
    return ParsedNote(**{**base, **kw})


def _rel_types(query: str) -> set[str]:
    out: set[str] = set()
    for m in re.finditer(r"\[\w*:([^\]{ ]+)", query):
        out.update(t.strip("`") for t in m.group(1).split("|"))
    return out


def test_rel_only_accepts_the_whitelist_and_structural_types():
    for t in (*RELATION_WHITELIST, *q.STRUCTURAL):
        assert q.rel(t) == f"`{t}`"
    for bad in (EVIL, "part_of", "KNOWS", "PART_OF`", "", "LINKS_TO|OWNS"):
        with pytest.raises(ValueError):
            q.rel(bad)
    with pytest.raises(ValueError):
        q.relation_to_notes("FRIEND_OF")


@pytest.mark.guard
def test_every_builder_emits_only_allowed_relationship_types():
    queries = [q.DELETE_OUTGOING, q.LINK_TO_NOTES, q.LINK_TO_STUBS, q.GENERIC_TO_NOTES,
               q.GENERIC_TO_STUBS, q.LINK_FOLDER, q.LINK_DOMAIN, q.LINK_TAGS, q.LINK_KEYS,
               q.LINK_FOLDER_PARENT, q.DELETE_FOLDER_PARENT, q.RESOLVE_KEYS]  # fmt: skip
    for t in q.NOTE_EDGE_TYPES:
        queries += [q.relation_to_notes(t) if t in RELATION_WHITELIST else q.LINK_TO_NOTES,
                    q.relation_to_stubs(t) if t in RELATION_WHITELIST else q.LINK_TO_STUBS,
                    q.move_stub_edges(t, only_keys=True), q.move_stub_edges(t, only_keys=False),
                    q.edges_to_stub(t), q.edges_to_stub(t, stale_only=True),
                    q.reresolve_incoming(t), q.flag_ambiguity(t)]  # fmt: skip
    for query in queries:
        assert _rel_types(query) <= q.ALLOWED_REL_TYPES, query


def test_user_text_only_travels_as_parameters():
    note = _note(
        title=EVIL, aliases=[EVIL + "a"], tags=[EVIL + "t"], summary=EVIL,
        relations={"PART_OF": [EVIL + "r"]},
        generic_relations=[GenericRelation(EVIL + "k", EVIL + "g")],
        links=[Link(EVIL + "l", 1)],
    )  # fmt: skip
    drv = FakeDriver()
    g = Neo4jGraph(drv)  # type: ignore[arg-type]
    import asyncio

    asyncio.run(g.upsert_note(_file(path=EVIL + "/x.md", name=EVIL), note))
    asyncio.run(g.upsert_folder("d", EVIL, EVIL, EVIL))
    asyncio.run(g.delete_note(EVIL))
    asyncio.run(g.record_run(IndexerRun(id=EVIL, kind="poll", started_at="t", warnings=[EVIL])))
    assert drv.log
    for query, _params in drv.log:
        assert "DETACH DELETE n //" not in query and "x`)" not in query, query
        assert "$" in query or query in (q.DELETE_ORPHAN_KEYS, q.DELETE_RESOLVED_STUBS)
    texts = repr([p for _, p in drv.log])
    assert EVIL in texts  # ...and it really was passed as data


async def test_upsert_is_one_transaction_with_expected_statements():
    drv = FakeDriver()
    await Neo4jGraph(drv).upsert_note(_file(), _note())  # type: ignore[arg-type]
    assert drv.transactions == 1  # MERGE, edge rebuild and stub adoption commit together
    queries = [qq for qq, _ in drv.log]
    assert queries[0] == q.OLD_STATE and queries[1] == q.MERGE_NOTE
    assert queries[2] == q.DELETE_OUTGOING
    assert q.LINK_FOLDER in queries and q.LINK_DOMAIN in queries and q.LINK_TAGS in queries
    # nothing waiting and no shared names: the hot path skips adoption/re-resolution entirely
    assert q.DELETE_STUBS_BY_KEYS not in queries and q.reresolve_incoming("LINKS_TO") not in queries
    props = drv.log[1][1]["props"]
    assert props["domain"] == "business/mhb" and props["title_key"] == "note"
    keys = next(p["keys"] for qq, p in drv.log if qq == q.LINK_KEYS)
    assert keys == ["note", "n"]


async def test_links_split_between_existing_notes_and_stubs():
    drv = FakeDriver(resolve={"neo4j": "other-id", "ventures": "v-id", "ayman": "a-id"})
    await Neo4jGraph(drv).upsert_note(_file(), _note())  # type: ignore[arg-type]
    by_query = {qq: p for qq, p in drv.log}
    notes = by_query[q.LINK_TO_NOTES]["items"]
    assert {(i["key"], i["target"], i["count"]) for i in notes} == {
        ("neo4j", "other-id", 2), ("ventures", "v-id", 1),
    }  # fmt: skip
    assert q.LINK_TO_STUBS not in by_query  # everything resolved
    assert by_query[q.relation_to_notes("PART_OF")]["items"][0]["target"] == "v-id"
    assert by_query[q.relation_to_notes("OWNER")]["items"][0]["target"] == "a-id"
    # Kareem (generic relation) has no note: becomes a stub edge
    stubs = by_query[q.GENERIC_TO_STUBS]["items"]
    assert stubs[0]["key"] == "kareem" and stubs[0]["kind"] == "mentors"
    assert by_query[q.GENERIC_TO_STUBS]["now"]


async def test_unresolved_links_become_stubs_and_self_is_never_a_target():
    drv = FakeDriver(resolve={})
    await Neo4jGraph(drv).upsert_note(_file(), _note())  # type: ignore[arg-type]
    by_query = {qq: p for qq, p in drv.log}
    assert {i["key"] for i in by_query[q.LINK_TO_STUBS]["items"]} == {"neo4j", "ventures"}
    assert q.LINK_TO_NOTES not in by_query
    assert "c.drive_id <> $id" in q.RESOLVE_KEYS  # never resolve a link onto the note itself


async def test_non_whitelisted_relation_type_is_refused_even_if_the_parser_is_bypassed():
    drv = FakeDriver()
    bad = _note(relations={"FRIEND_OF": ["X"]})
    with pytest.raises(ValueError):
        await Neo4jGraph(drv).upsert_note(_file(), bad)  # type: ignore[arg-type]


async def test_delete_note_turns_incoming_edges_into_stubs_before_deleting():
    drv = FakeDriver(old_keys=("note", "n"), old_tags=("a",))
    await Neo4jGraph(drv).delete_note("f1")  # type: ignore[arg-type]
    assert drv.transactions == 1
    queries = [qq for qq, _ in drv.log]
    delete_at = queries.index(q.DELETE_NOTE)
    stub_edges = [i for i, qq in enumerate(queries) if "MERGE (s:Stub" in qq]
    assert len(stub_edges) == len(q.NOTE_EDGE_TYPES) and max(stub_edges) < delete_at
    # cleanup is scoped to THIS note's keys/tags, never a scan of every NoteKey/Tag
    params = dict((qq, p) for qq, p in drv.log)
    assert params[q.DELETE_ORPHAN_KEYS]["keys"] == ["note", "n"]
    assert params[q.DELETE_ORPHAN_TAGS]["tags"] == ["a"]
    assert "k.key IN $keys" in q.DELETE_ORPHAN_KEYS and "t.name IN $tags" in q.DELETE_ORPHAN_TAGS


async def test_resolve_stubs_returns_the_number_merged():
    drv = FakeDriver()
    assert await Neo4jGraph(drv).resolve_stubs() == 2  # type: ignore[arg-type]
    assert drv.transactions == 1


async def test_schema_is_idempotent_and_vector_index_is_opt_in():
    off, on = FakeDriver(), FakeDriver()
    await Neo4jGraph(off).ensure_schema()  # type: ignore[arg-type]
    await Neo4jGraph(on, embeddings_enabled=True).ensure_schema()  # type: ignore[arg-type]
    assert all("IF NOT EXISTS" in s for s in on.auto)
    assert not any(
        "VECTOR" in s for s in off.auto + on.auto
    )  # the vector index needs the dims: see ensure_vector_index
    joined = " ".join(off.auto)
    for needle in ("note_id", "stub_name", "domain_name", "note_text", "FULLTEXT"):
        assert needle in joined


def test_pointers_only_no_body_in_node_properties():
    props = note_properties(_file(), _note(), "now")
    assert not any(k in ("body", "text", "content", "markdown") for k in props)
    assert max(len(str(v)) for k, v in props.items() if k == "summary") <= 300
    assert name_keys(_note(title="  Note  X ", aliases=["note x", "Other"])) == ["note x", "other"]


def test_resolution_prefers_title_over_alias_then_newest_and_flags_ambiguity():
    r = q.RESOLVE_KEYS
    # ORDER: title match first, then most recently modified, then id; >1 candidate = ambiguous
    assert "ORDER BY (c.title_key = key) DESC, coalesce(c.modified_time, '') DESC, c.drive_id" in r
    assert "size(cs) > 1 AS amb" in r and "ambiguous" in r
    assert "min(" not in r
    for t in q.NOTE_EDGE_TYPES:
        for text in (q.move_stub_edges(t, only_keys=False), q.reresolve_incoming(t)):
            assert text.index("c.title_key = key) DESC") < text.index("modified_time")


async def test_ambiguous_links_are_flagged_on_edges_and_warned_on_the_note():
    drv = FakeDriver(resolve={"neo4j": ("n-new", True), "ventures": ("v1", False)})
    note = _note(relations={"PART_OF": ["Ventures"]}, generic_relations=[])
    await Neo4jGraph(drv).upsert_note(_file(), note)  # type: ignore[arg-type]
    by = {qq: p for qq, p in drv.log}
    items = {i["key"]: i for i in by[q.LINK_TO_NOTES]["items"]}
    assert items["neo4j"]["target"] == "n-new" and items["neo4j"]["ambiguous"] is True
    assert items["ventures"]["ambiguous"] is False
    assert "r.ambiguous = CASE WHEN i.ambiguous THEN true ELSE null END" in q.LINK_TO_NOTES
    assert by[q.SET_WARNINGS]["warnings"] == ["ambiguous_link: neo4j"]


async def test_shared_names_trigger_reresolution_and_waiting_stubs_trigger_adoption():
    drv = FakeDriver(waiting=2, shared=1)
    await Neo4jGraph(drv).upsert_note(_file(), _note())  # type: ignore[arg-type]
    queries = [qq for qq, _ in drv.log]
    for t in q.NOTE_EDGE_TYPES:
        assert q.move_stub_edges(t, only_keys=True) in queries
        assert q.reresolve_incoming(t) in queries and q.flag_ambiguity(t) in queries
    assert queries.index(q.DELETE_STUBS_BY_KEYS) > queries.index(q.LINK_KEYS)


async def test_rename_or_dropped_alias_turns_stale_incoming_edges_into_stubs():
    drv = FakeDriver(old_keys=("note", "oldtitle", "oldalias"))
    await Neo4jGraph(drv).upsert_note(_file(), _note())  # type: ignore[arg-type]
    by = {qq: p for qq, p in drv.log}
    for t in q.NOTE_EDGE_TYPES:
        text = q.edges_to_stub(t, stale_only=True)
        assert text in by and by[text]["keys"] == ["note", "n"]  # keep only the CURRENT names
    assert "NOT r.key IN $keys" in q.edges_to_stub("LINKS_TO", stale_only=True)
    assert by[q.DELETE_ORPHAN_KEYS]["keys"] == ["oldtitle", "oldalias"]  # only the dropped ones


async def test_dropped_tags_are_cleaned_up_scoped():
    drv = FakeDriver(old_tags=("a", "gone"))
    await Neo4jGraph(drv).upsert_note(_file(), _note(tags=["a"]))  # type: ignore[arg-type]
    by = {qq: p for qq, p in drv.log}
    assert by[q.DELETE_ORPHAN_TAGS]["tags"] == ["gone"]


async def test_stub_edges_carry_the_linking_notes_domain_for_privacy():
    drv = FakeDriver()
    await Neo4jGraph(drv).upsert_note(_file(), _note(domain="personal/health"))  # type: ignore[arg-type]
    by = {qq: p for qq, p in drv.log}
    assert by[q.LINK_TO_STUBS]["domain"] == "personal/health"
    assert "r.domain = $domain" in q.LINK_TO_STUBS and "r.domain = $domain" in q.relation_to_stubs(
        "PART_OF"
    )
    assert "r.domain = $domain" in q.GENERIC_TO_STUBS
    assert "r2.domain = src.domain" in q.edges_to_stub("LINKS_TO")  # delete/rename keep it
    assert "r2.domain = null" in q.move_stub_edges("LINKS_TO", only_keys=True)  # adopted: gone


def test_link_counts_are_summed_when_edges_merge():
    for text in (q.move_stub_edges("LINKS_TO", only_keys=True), q.reresolve_incoming("LINKS_TO"),
                 q.edges_to_stub("LINKS_TO")):  # fmt: skip
        assert "coalesce(r2.count, 0) + coalesce(r.count, 0)" in text
    assert "properties(r)" not in q.move_stub_edges("LINKS_TO", only_keys=True)
