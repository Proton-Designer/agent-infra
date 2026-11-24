"""TASK-169: Google Docs edited IN PLACE through the Docs API (edit_note, set_frontmatter): index maths on a fake Docs with the real index model."""

from __future__ import annotations

import pytest

from brain.write_docs import OBJECT, DocsRefused, flatten, plan_edit, plan_frontmatter
from brain.write_mcp import Writer, WriteRefused
from tests.brain.fake_docs import FakeDocs
from tests.brain.test_write_mcp import DOC, ROOT, FakeWriteDrive, mt

BOLD = {"bold": True}


def sample() -> FakeDocs:
    d = FakeDocs()
    d.para("title: Old title")
    d.para("type: source")
    d.para("")
    d.para("Big heading", "HEADING_1")
    d.para([("Plain start, ", None), ("bold middle", BOLD), (", plain end.", None)])
    d.para("A \U0001f600 emoji line, then the target sentence here.")
    d.table([["cell one", "cell two"], ["cell three", "cell four"]])
    d.para([("Unique bold tail", BOLD)])
    return d


@pytest.fixture
def rig(tmp_path):
    drive = FakeWriteDrive()
    docs = sample()
    w = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "log" / "w.log"), docs=docs)
    return drive, docs, w


def apply(docs: FakeDocs, reqs, flat_doc=None):
    docs.batch_update("x", reqs, None)


def test_flatten_gives_plain_text_and_utf16_indices():
    d = sample()
    f = flatten(d.get("x"))
    assert f.text.startswith(
        "title: Old title\ntype: source\n\nBig heading\nPlain start, bold middle, plain end.\n"
    )
    assert "cell one\ncell two\ncell three\ncell four\n" in f.text and f.text.endswith(
        "Unique bold tail\n"
    )
    i = f.text.index("target")
    j = f.text.index("A \U0001f600")
    assert (
        f.idx[i] - f.idx[j] == (i - j) + 1
    )  # the astral emoji before it occupies two UTF-16 units: indices run one ahead of characters
    assert [p.text for p in f.paras][:5] == [
        "title: Old title",
        "type: source",
        "",
        "Big heading",
        "Plain start, bold middle, plain end.",
    ]


def test_edit_inside_one_run_keeps_every_other_paragraph_and_style():
    d = sample()
    before = d.get("x")
    apply(d, plan_edit(flatten(before), "target sentence", "replacement words"))
    assert "then the replacement words here." in d.text() and "target" not in d.text()
    after = d.get("x")

    # the table and every other paragraph are byte-for-byte the same structure (indices shift only after the edit)
    def table(doc):
        return next(e for e in doc["body"]["content"] if "table" in e)["table"]

    def cells(tb):
        return [
            c["content"][0]["paragraph"]["elements"][0]["textRun"]["content"]
            for r in tb["tableRows"]
            for c in r["tableCells"]
        ]

    assert cells(table(before)) == cells(table(after))
    assert d.paragraphs()[3] == ("Big heading", "HEADING_1") and d.styled("bold middle") == tuple(
        BOLD.items()
    )


def test_a_match_across_runs_replaces_only_those_characters_and_the_new_text_takes_the_last_old_style():
    d = sample()
    apply(d, plan_edit(flatten(d.get("x")), "start, bold middle, plain", "BEGIN"))
    assert "Plain BEGIN end." in d.text()
    assert d.styled("Plain ") == ()  # untouched plain run before the match
    assert d.styled(" end.") == ()  # and after it
    # the old text ended in a plain run, so the replacement is plain too
    assert d.styled("BEGIN") == ()
    d2 = sample()
    apply(d2, plan_edit(flatten(d2.get("x")), "bold middle", "BOLD MIDDLE"))
    assert d2.styled("BOLD MIDDLE") == tuple(BOLD.items())  # replacing inside a bold run stays bold


def test_a_replace_after_an_emoji_uses_utf16_indices():
    d = sample()
    apply(d, plan_edit(flatten(d.get("x")), "then the target sentence", "and the target phrase"))
    assert "A \U0001f600 emoji line, and the target phrase here." in d.text()


def test_deleting_text_and_multi_paragraph_replacement():
    d = sample()
    apply(d, plan_edit(flatten(d.get("x")), ", then the target sentence here", ""))
    assert "A \U0001f600 emoji line." in d.text()
    d2 = sample()
    apply(d2, plan_edit(flatten(d2.get("x")), "target sentence", "first\nsecond"))
    paras = [p for p, _ in d2.paragraphs()]
    assert "A \U0001f600 emoji line, then the first" in paras and "second here." in paras


def test_refusals_missing_ambiguous_table_span_final_newline_and_objects():
    d = sample()
    flat = flatten(d.get("x"))
    with pytest.raises(DocsRefused, match="not found"):
        plan_edit(flat, "no such text", "x")
    with pytest.raises(DocsRefused, match="appears 4 times"):
        plan_edit(flat, "cell ", "x")
    with pytest.raises(DocsRefused, match="spans a table cell"):
        plan_edit(flat, "cell one\ncell two", "x")
    with pytest.raises(DocsRefused, match="final newline"):
        plan_edit(flat, "Unique bold tail\n", "x")
    apply(d, plan_edit(flat, "cell three", "row two, col one"))  # inside ONE cell is fine
    assert "row two, col one\ncell four" in d.text() and "cell one\ncell two" in d.text()
    assert OBJECT not in flatten(d.get("x")).text


def test_set_frontmatter_replaces_adds_and_removes_header_lines_only():
    d = sample()
    reqs = plan_frontmatter(
        flatten(d.get("x")),
        {"title": "title: New title", "summary": "summary: A line", "type": None},
    )
    apply(d, reqs)
    ps = d.paragraphs()
    assert [p for p, _ in ps[:4]] == [
        "title: New title",
        "summary: A line",
        "Big heading",
        "Plain start, bold middle, plain end.",
    ] or [p for p, _ in ps[:3]] == ["title: New title", "summary: A line", "Big heading"]
    assert ("Big heading", "HEADING_1") in ps and d.styled("bold middle") == tuple(BOLD.items())
    assert "cell one\ncell two" in d.text()
    # the type line and its blank spacer are gone, the body is untouched
    assert "type: source" not in d.text()


def test_set_frontmatter_without_a_header_inserts_normal_text_paragraphs_above_a_title():
    d = FakeDocs()
    d.para("Document Title", "TITLE")
    d.para("Date: November 17, 2026")  # looks like a key line but no known header key: not a header
    d.para("body")
    apply(
        d, plan_frontmatter(flatten(d.get("x")), {"type": "type: source", "tags": "tags: [a, b]"})
    )
    assert d.paragraphs() == [
        ("type: source", "NORMAL_TEXT"),
        ("tags: [a, b]", "NORMAL_TEXT"),
        ("Document Title", "TITLE"),
        ("Date: November 17, 2026", "NORMAL_TEXT"),
        ("body", "NORMAL_TEXT"),
    ]


def test_set_frontmatter_noop_is_refused_and_writes_nothing():
    d = sample()
    with pytest.raises(DocsRefused, match="nothing to change"):
        plan_frontmatter(flatten(d.get("x")), {"type": "type: source"})


# ---- through the Writer ------------------------------------------------------------------------------------------------------------
def test_writer_edit_note_on_a_doc_uses_the_docs_api_not_a_reimport(rig):
    drive, docs, w = rig
    info = w.note_info(DOC)
    assert (
        info["text_format"] == "plain_text"
        and "Plain start, bold middle, plain end." in info["text"]
        and "**" not in info["text"]
    )
    r = w.edit_note(DOC, "target sentence", "replacement words", mt(drive, DOC))
    assert r["replaced_characters"] == len("target sentence") and "replacement words" in docs.text()
    assert not [
        c for c in drive.calls if c[0] == "update"
    ]  # never update_content (the lossy whole-Doc import)
    assert len(docs.requests) == 1 and {list(q)[0] for q in docs.requests[0]} == {
        "insertText",
        "deleteContentRange",
    }
    import json

    last = json.loads(w.log_path.read_text().strip().splitlines()[-1])
    assert last["tool"] == "edit_note" and last["via"] == "docs_api"


def test_writer_set_frontmatter_on_a_doc_and_guards(rig):
    drive, docs, w = rig
    r = w.set_frontmatter(
        DOC, {"summary": "Short", "tags": ["a", "b c"], "title": "Kept title"}, mt(drive, DOC)
    )
    assert r["fields"] == ["summary", "tags", "title"]
    assert [p for p, _ in docs.paragraphs()[:4]] == [
        "title: Kept title",
        "type: source",
        "summary: Short",
        "tags: [a, b c]",
    ]
    assert not [c for c in drive.calls if c[0] == "update"]
    with pytest.raises(WriteRefused, match="changed since"):
        w.edit_note(DOC, "target", "x", "2020-01-01T00:00:00.000Z")


def test_a_doc_that_changes_between_read_and_write_is_refused_by_the_revision_check(rig):
    drive, docs, w = rig
    docs.before_write = lambda d: setattr(
        d, "rev", d.rev + 1
    )  # someone edited the Doc after our documents.get
    with pytest.raises(WriteRefused, match="changed while"):
        w.edit_note(DOC, "target sentence", "x", mt(drive, DOC))
    assert "target sentence" in docs.text()


def test_without_a_docs_api_a_doc_is_refused_not_rewritten(tmp_path):
    drive = FakeWriteDrive()
    w = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "w.log"))
    with pytest.raises(WriteRefused, match="Docs API is not configured"):
        w.edit_note(DOC, "a", "b", mt(drive, DOC))
    with pytest.raises(WriteRefused, match="Docs API is not configured"):
        w.set_frontmatter(DOC, {"a": "b"}, mt(drive, DOC))
    assert not [c for c in drive.calls if c[0] == "update"]
