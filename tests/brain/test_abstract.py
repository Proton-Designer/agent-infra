"""BRAIN-ABSTRACT: the librarian's `abstract` and `topics` header fields. Off = as before; on = search ranks on them, only the
changed note is re-embedded, `summary` is still what is shown, and a body that moved on is a finding. Never from the body."""

from __future__ import annotations

from typing import Any

import pytest

from brain import search, v2
from brain.config import BrainSettings
from brain.docs import normalize_export
from brain.drive import FakeDrive
from brain.embed import embed_text
from brain.graph import note_properties
from brain.indexer import Indexer
from brain.mcp.access import from_introspection
from brain.mcp.config import BrainMcpSettings
from brain.mcp.reader import Neo4jReader
from brain.model import DriveFile
from brain.parser import parse_note
from brain.state import IndexerState
from brain.write_mcp import FOLDER_MIME, Writer, WriteRefused
from tests.brain.fakes import FakeGraph
from tests.brain.test_write_mcp import DOC, MD, ROOT, FakeWriteDrive, mt

ABSTRACT = "Covers the zebra migration plan. It records who decided it and why."
PLAIN = "---\ntype: decision\nsummary: Ayman's own words\n---\nbody text [[Other]]\n"
WITH = PLAIN.replace(
    "summary:",
    f'abstract: "{ABSTRACT}"\ntopics: [quokka, migration]\nabstract_by: librarian\nsummary:',
)
FILE = DriveFile("D1", "n.md", "text/markdown")


def parsed(text: str) -> Any:
    return parse_note(text, filename="n.md", strict=True)


def test_the_header_fields_are_read_strictly_and_never_from_the_body():
    note = parsed(WITH)
    assert note.abstract == ABSTRACT and note.topics == ["quokka", "migration"]
    assert note.summary == "Ayman's own words" and note.abstract_problems == []
    body = parsed("---\ntype: note\n---\nabstract: not this\ntopics: [nor, this]\n")
    assert body.abstract == "" and body.topics == [] and body.abstract_problems == []
    assert parse_note(WITH, filename="n.md").abstract == ""  # indexer v1 does not know them
    private = parsed(WITH.replace("type: decision", "visibility: private"))
    assert private.private and private.abstract == "" and private.topics == []


@pytest.mark.parametrize(
    "header,bad",
    [
        ("abstract: [a, b]", "abstract"),
        ("abstract: " + "x" * 601, "abstract"),
        ("topics: zebra", "topics"),
        ("topics: [a, b, c, d, e, f, g, h, i]", "topics"),
        ("topics: [{a: b}]", "topics"),
    ],
)
def test_a_wrong_field_is_ignored_and_named(header, bad):
    note = parsed(f"---\n{header}\nabstract_by: librarian\n---\nb\n")
    assert note.abstract == "" and note.topics == []
    assert [p.split(":")[0] for p in note.abstract_problems] == [bad]
    assert note.schema == []  # with the flag off nothing about them becomes a finding


def test_flag_off_the_properties_and_the_embedded_text_are_those_of_a_note_without_the_fields():
    off = note_properties(FILE, parsed(WITH), "now", embeddings=True, strict=True)
    without = note_properties(FILE, parsed(PLAIN), "now", embeddings=True, strict=True)
    assert off == without and off["abstract"] is None and off["topics"] is None
    on = note_properties(FILE, parsed(WITH), "now", embeddings=True, strict=True, abstract=True)
    assert on["abstract"] == ABSTRACT and on["topics"] == ["quokka", "migration"]
    assert on["summary"] == off["summary"] and on["embed_src"] != off["embed_src"]
    # only a note whose fields changed has a new embedding text
    edited = parsed(WITH.replace("zebra", "okapi"))
    again = note_properties(FILE, edited, "now", embeddings=True, strict=True, abstract=True)
    assert again["embed_src"] != on["embed_src"]
    plain_on = note_properties(
        FILE, parsed(PLAIN), "now", embeddings=True, strict=True, abstract=True
    )
    assert plain_on["embed_src"] == without["embed_src"]
    assert embed_text("t", [], [], "s", "explicit") == "t\ns"
    assert (
        embed_text("t", [], [], "s", "explicit", "long", ["a", "b"]) == "t\ns\ntopics: a, b\nlong"
    )
    # v1 never carries them, whatever the flag says
    assert "abstract" not in note_properties(FILE, parsed(WITH), "now", abstract=True)


def row(drive_id: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {"drive_id": drive_id, "title": drive_id, "summary": summary, "tags": [], **extra}


CORPUS = [
    row("a", "plans", abstract=ABSTRACT, topics=["quokka"]),
    row("b", "the zebra enclosure rota for the keepers and their weekend cover"),
    row("c", "nothing here", abstract="a quokka is mentioned once among many other words here"),
]


def ids(corpus: Any, query: str) -> list[str]:
    return [h["drive_id"] for h in search.rank(corpus, query, 5)]


def test_search_ranks_on_the_fields_only_when_on_and_never_shows_them():
    bare = [{k: v for k, v in r.items() if k not in ("abstract", "topics")} for r in CORPUS]
    for query in ("zebra", "quokka", "migration decided", "weekend"):
        assert search.rank(search.Ranking(CORPUS), query, 5) == search.rank(
            search.Ranking(bare), query, 5
        )
    assert ids(search.Ranking(CORPUS), "migration") == []
    on = search.Ranking(CORPUS, abstract=True)
    assert ids(on, "migration") == ["a"]
    assert ids(on, "quokka") == ["a", "c"]  # a topic outweighs a mention in a long abstract
    hit = search.rank(on, "migration", 5)[0]
    assert hit["summary"] == "plans" and "abstract" not in hit and "topics" not in hit


async def test_the_corpus_asks_for_them_only_when_on_and_through_the_scope_filter():
    asked: list[Any] = []

    class Spy(Neo4jReader):
        async def _rows(self, query):  # type: ignore[override]
            asked.append(query)
            return []

    access = from_introspection(
        {"agent_id": "x", "tier": "external", "scopes": ["brain:read:build"]}
    )
    assert access is not None
    await Spy(None, abstract_text=False).corpus(access)  # type: ignore[arg-type]
    await Spy(None, abstract_text=True).corpus(access)  # type: ignore[arg-type]
    off, on = (q.text if hasattr(q, "text") else str(q) for q in asked)
    assert "abstract" not in off and "n.abstract AS abstract, n.topics AS topics" in on
    # the same visibility condition in both: a Deen or other-domain note is not listed, with or without the fields
    assert (
        on.replace(", n.abstract AS abstract, n.topics AS topics", "") == off and "SEE(" not in on
    )


async def test_the_text_flag_is_its_own_and_off_search_is_exactly_v2(monkeypatch):
    """ABSTRACT-SPLIT: BRAIN_ABSTRACT (indexer, vectors) no longer turns on BM25; only BRAIN_ABSTRACT_TEXT does."""
    monkeypatch.setenv("BRAIN_ABSTRACT", "1")
    monkeypatch.delenv("BRAIN_ABSTRACT_TEXT", raising=False)
    assert BrainMcpSettings(_env_file=None).abstract_text is False  # type: ignore[call-arg]
    assert BrainSettings(_env_file=None).abstract is True  # type: ignore[call-arg] - the indexer still keeps and embeds them
    monkeypatch.setenv("BRAIN_ABSTRACT_TEXT", "1")
    assert BrainMcpSettings(_env_file=None).abstract_text is True  # type: ignore[call-arg]

    class Notes:
        """A reader as the service builds one: the graph holds abstracts; the corpus carries them only with the text flag."""

        def __init__(self, abstract_text: bool) -> None:
            self.abstract_text = abstract_text

        async def corpus(self, access: Any) -> list[dict[str, Any]]:
            drop = () if self.abstract_text else ("abstract", "topics")
            return [{k: v for k, v in r.items() if k not in drop} for r in CORPUS]

    access = from_introspection({"agent_id": "x", "tier": "owner", "scopes": ["brain:read"]})
    assert access is not None
    plain = [{k: v for k, v in r.items() if k not in ("abstract", "topics")} for r in CORPUS]
    for query in ("zebra", "quokka", "migration decided"):
        off = await search.ranking_for(Notes(False), access)
        assert off.bm25(query) == search.Ranking(plain).bm25(query)
    assert (await search.ranking_for(Notes(True), access)).bm25("migration") == ["a"]


async def brain(drive: FakeDrive, root: str, state: IndexerState, on: bool):
    graph = FakeGraph()
    idx = Indexer(drive, graph, state, root, v2=True, abstract=on)
    await idx.load()
    await idx.bootstrap()
    return graph, idx


async def found(state: IndexerState) -> list[str]:
    return sorted(f["kind"] for f in await state.findings())


async def test_the_indexer_reports_wrong_fields_and_a_body_that_moved_on_only_when_on():
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    mark = v2.hashes(WITH)[1][: v2.BODY_MARK]
    stamped = WITH.replace("topics:", f"abstract_body: {mark}\ntopics:")
    good = drive.add_file("good.md", stamped, root)
    drive.add_file("bad.md", "---\nabstract: [no]\nabstract_by: librarian\n---\nb\n", root)
    drive.add_file("secret.md", WITH.replace("type: decision", "visibility: private"), root)
    state = await IndexerState.open(":memory:")

    graph, idx = await brain(drive, root, state, on=False)
    assert await found(state) == []
    drive.edit(good, stamped + "a new line\n")
    await idx.poll_once()
    assert await found(state) == []

    graph, idx = await brain(drive, root, state, on=True)
    assert await found(state) == ["schema", "stale_abstract"]
    assert [n.title for _, n in graph.notes.values()].count("secret") == 0
    drive.edit(good, stamped)  # the body it was written against again
    await idx.poll_once()
    assert await found(state) == ["schema"]


async def test_switching_the_flag_rebuilds():
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    drive.add_file("n.md", WITH, root)
    state = await IndexerState.open(":memory:")
    await brain(drive, root, state, on=False)
    for on, version in ((True, "2+abstract"), (True, "2+abstract"), (False, "2")):
        _, idx = await brain(drive, root, state, on=on)
        assert await state.get("indexer_version") == version
    assert Indexer(drive, FakeGraph(), state, root, abstract=True).abstract is False  # needs v2


@pytest.fixture
def writer(tmp_path):
    d = FakeWriteDrive()
    d.text[MD] = PLAIN
    return d, Writer(d, root_id=ROOT, log_path=str(tmp_path / "w.log"))


def test_brain_write_sets_them_as_header_only_and_stamps_who_and_which_body(writer):
    d, w = writer
    w.set_frontmatter(MD, {"abstract": ABSTRACT, "topics": ["quokka", "migration"]}, mt(d, MD))
    note = parsed(d.text[MD])
    assert note.abstract == ABSTRACT and note.topics == ["quokka", "migration"]
    assert note.summary == "Ayman's own words" and "abstract_by: librarian" in d.text[MD]
    assert (
        note.abstract_body
        == v2.hashes(PLAIN)[1][: v2.BODY_MARK]
        == v2.hashes(d.text[MD])[1][: v2.BODY_MARK]
    )
    assert d.text[MD].split("---\n", 2)[2] == PLAIN.split("---\n", 2)[2]  # the body, byte for byte
    w.set_frontmatter(MD, {"abstract": None, "topics": None}, mt(d, MD))
    assert "abstract" not in d.text[MD] and "topics" not in d.text[MD]


@pytest.mark.parametrize(
    "fields,why",
    [
        ({"abstract": "x" * 601}, "abstract: expected"),
        ({"abstract": ["a"]}, "abstract: expected"),
        ({"topics": "zebra"}, "topics: expected"),
        ({"topics": [str(i) for i in range(9)]}, "topics: expected"),
        ({"abstract_by": "ayman"}, "set by this server"),
        ({"abstract": "ok", "abstract_body": "0" * 16}, "set by this server"),
    ],
)
def test_brain_write_refuses_wrong_values_and_a_callers_own_stamp(writer, fields, why):
    d, w = writer
    with pytest.raises(WriteRefused, match=why):
        w.set_frontmatter(MD, fields, mt(d, MD))
    assert d.text[MD] == PLAIN


def test_a_doc_whose_body_opens_with_abstract_is_read_as_before():
    """eng1: `abstract`/`topics` do not make a header; a Doc's text must never become metadata."""
    body = "Abstract: We study zebras.\n\nTopics: stripes\n\n# Method\n\nmore text\n"
    assert normalize_export(body) == body
    note = parsed(normalize_export(body))
    assert note.abstract == "" and note.topics == [] and note.summary_source == "auto"
    # even when it follows a real header (any key joins the run, as before), it is not taken without the librarian's stamp
    after = parsed(normalize_export("type: note\n\nAbstract: We study zebras.\n\nbody\n"))
    assert after.abstract == "" and after.abstract_problems == []
    ours = f"type: note\n\nabstract: {ABSTRACT}\n\ntopics: [quokka]\n\nabstract_by: librarian\n\n# Title\n\nbody\n"
    note = parsed(normalize_export(ours))
    assert note.abstract == ABSTRACT and note.topics == ["quokka"]


def test_without_the_librarians_stamp_the_fields_are_not_read():
    for text in (
        WITH.replace("abstract_by: librarian\n", ""),
        WITH.replace("by: librarian", "by: ayman"),
    ):
        note = parsed(text)
        assert note.abstract == "" and note.topics == [] and note.abstract_problems == []


@pytest.mark.parametrize(
    "path,header",
    [
        ("Personal/Deen/n.md", ""),
        ("Deen/n.md", ""),
        ("Personal/Deen/Sub/n.md", ""),
        ("Personal/n.md", "domain: personal/deen\n"),
    ],
)
def test_a_restricted_note_never_carries_them_whoever_wrote_them(path, header):
    text = WITH.replace("type: decision\n", f"type: decision\n{header}")
    note = parse_note(text, filename="n.md", path=path, strict=True)
    assert note.domain.endswith("deen") or "deen/" in note.domain, note.domain
    assert note.abstract == "" and note.topics == [] and note.abstract_problems == []
    on = note_properties(FILE, note, "now", embeddings=True, strict=True, abstract=True)
    assert on["abstract"] is None and on["topics"] is None
    assert "zebra" not in embed_text(
        note.title,
        note.aliases,
        note.tags,
        note.summary,
        note.summary_source,
        note.abstract,
        note.topics,
    )
    # positive control: the same text outside it
    assert parse_note(WITH, filename="n.md", path="Build/n.md", strict=True).abstract == ABSTRACT


def test_brain_write_refuses_them_on_restricted_private_and_headerless_doc(writer):
    d, w = writer
    for text in (PLAIN.replace("type: decision\n", "type: decision\nvisibility: private\n"),):
        d.text[MD] = text
        with pytest.raises(WriteRefused, match="private or restricted"):
            w.set_frontmatter(MD, {"abstract": ABSTRACT}, mt(d, MD))
        assert d.text[MD] == text
    d.text[MD] = PLAIN
    # the note under Personal/Deen: refused, for topics alone too; removing is still allowed
    d._add("PERSONALFOLDER1", "Personal", FOLDER_MIME, ROOT)
    d._add("DEENFOLDER00001", "Deen", FOLDER_MIME, "PERSONALFOLDER1")
    d._add("DEENNOTE0000001", "q.md", "text/markdown", "DEENFOLDER00001", PLAIN)
    for fields in ({"abstract": ABSTRACT}, {"topics": ["a"]}):
        with pytest.raises(WriteRefused, match="private or restricted"):
            w.set_frontmatter("DEENNOTE0000001", fields, mt(d, "DEENNOTE0000001"))
    assert d.text["DEENNOTE0000001"] == PLAIN
    w.set_frontmatter("DEENNOTE0000001", {"abstract": None}, mt(d, "DEENNOTE0000001"))
    # a write that would itself make the note restricted
    d._add("PERSNOTE0000001", "p.md", "text/markdown", "PERSONALFOLDER1", PLAIN)
    with pytest.raises(WriteRefused, match="private or restricted"):
        w.set_frontmatter(
            "PERSNOTE0000001",
            {"abstract": ABSTRACT, "domain": "personal/deen"},
            mt(d, "PERSNOTE0000001"),
        )
    d.text[DOC] = "Just prose.\n\nAbstract: of the paper\n"
    with pytest.raises(WriteRefused, match="no header yet"):
        w.set_frontmatter(DOC, {"abstract": ABSTRACT}, mt(d, DOC))


def test_the_stamp_never_vouches_for_a_line_that_was_already_there(writer):
    """eng1: a Doc whose body paragraph "Abstract: ..." follows the header reads as a header line. A topics-only write must
    not stamp it, and nothing may embed it."""
    d, w = writer
    doc = "type: note\n\nAbstract: We study zebras in the wild.\n\nmore body\n"
    for text, mime_id in (
        (doc, DOC),
        ("---\ntype: note\nabstract: typed by hand\n---\nbody\n", MD),
    ):
        d.text[mime_id] = text
        for fields in (
            {"topics": ["a"]},
            {"abstract": ABSTRACT},
            {"abstract": ABSTRACT, "topics": ["a"]},
            {"abstract": None},
        ):
            with pytest.raises(WriteRefused, match="this server did not write"):
                w.set_frontmatter(mime_id, fields, mt(d, mime_id))
        assert d.text[mime_id] == text
    d.text[MD] = PLAIN
    with pytest.raises(WriteRefused, match="topics go with an abstract"):
        w.set_frontmatter(MD, {"topics": ["a"]}, mt(d, MD))
    assert d.text[MD] == PLAIN
    # after our own abstract, topics alone are fine and add no second stamp
    w.set_frontmatter(MD, {"abstract": ABSTRACT}, mt(d, MD))
    w.set_frontmatter(MD, {"topics": ["quokka"]}, mt(d, MD))
    assert d.text[MD].count("abstract_by:") == 1 and parsed(d.text[MD]).topics == ["quokka"]


def test_a_body_line_that_doubles_our_header_key_takes_nothing():
    """The librarian's header is there; later the Doc's text starts "Abstract: ..." right after it: last key would win."""
    ours = f"type: note\n\nabstract: {ABSTRACT}\n\nabstract_by: librarian\n\n"
    assert parsed(normalize_export(ours + "# T\n\nbody\n")).abstract == ABSTRACT  # positive control
    doubled = parsed(normalize_export(ours + "Abstract: secret body words\n\nbody\n"))
    assert doubled.abstract == "" and doubled.topics == []


def test_removing_the_abstract_takes_topics_and_the_stamp_with_it(writer):
    """eng1: topics kept after a removal would keep the stamp, which then vouches for a later "Abstract: ..." body line."""
    d, w = writer
    d.text[MD] = PLAIN
    w.set_frontmatter(MD, {"abstract": ABSTRACT, "topics": ["quokka"]}, mt(d, MD))
    with pytest.raises(WriteRefused, match="topics go with an abstract"):
        w.set_frontmatter(MD, {"abstract": None, "topics": ["quokka"]}, mt(d, MD))
    w.set_frontmatter(MD, {"abstract": None}, mt(d, MD))
    assert d.text[MD] == PLAIN
    # topics alone may still be cleared: the abstract and its stamp stay
    w.set_frontmatter(MD, {"abstract": ABSTRACT, "topics": ["quokka"]}, mt(d, MD))
    w.set_frontmatter(MD, {"topics": None}, mt(d, MD))
    assert parsed(d.text[MD]).abstract == ABSTRACT and parsed(d.text[MD]).topics == []


@pytest.mark.parametrize("clear", [False, True])
def test_our_abstract_always_has_a_topics_line_so_a_later_body_one_takes_nothing(writer, clear):
    """eng1: without it, a Doc paragraph "Topics: [a, b]" typed right after the header was read as the note's topics."""
    d, w = writer
    d.text[MD] = PLAIN
    if clear:
        w.set_frontmatter(MD, {"abstract": ABSTRACT, "topics": ["quokka"]}, mt(d, MD))
        w.set_frontmatter(MD, {"topics": None}, mt(d, MD))
    else:
        w.set_frontmatter(MD, {"abstract": ABSTRACT}, mt(d, MD))
    assert "\ntopics: []\n" in d.text[MD]
    ours = parsed(d.text[MD])
    assert ours.abstract == ABSTRACT and ours.topics == [] and ours.abstract_problems == []
    # as a Doc's export would read once the paragraph is typed under the header
    doc = parsed(
        d.text[MD]
        .replace("\n---\n", "\nTopics: [secretword]\n---\n", 1)
        .replace("Topics:", "topics:")
    )
    assert doc.abstract == "" and doc.topics == []
    # a later abstract keeps the line single, and removal takes it along
    w.set_frontmatter(MD, {"abstract": ABSTRACT}, mt(d, MD))
    assert d.text[MD].count("topics:") == 1
    w.set_frontmatter(MD, {"abstract": None}, mt(d, MD))
    assert d.text[MD] == PLAIN


def test_a_docs_body_topics_line_after_our_header_takes_nothing():
    ours = f"type: note\n\nabstract: {ABSTRACT}\n\ntopics: []\n\nabstract_by: librarian\n\n"
    assert parsed(normalize_export(ours + "# T\n\nbody\n")).abstract == ABSTRACT  # positive control
    later = parsed(normalize_export(ours + "Topics: [secretword]\n\nbody\n"))
    assert later.abstract == "" and later.topics == []
