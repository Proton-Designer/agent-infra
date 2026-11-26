"""W2-6: link suggestions are deterministic, never name a note its readers may not see, and only ever become proposals."""

from __future__ import annotations

from typing import Any

from brain import link_suggest, proposals
from brain.drive import FakeDrive
from brain.parser import parse_note


def note(
    i: str, title: str, domain: str = "business", tags=(), aliases=(), superseded: bool = False
) -> dict[str, Any]:
    return {"drive_id": i, "title": title, "domain": domain, "tags": list(tags), "aliases": list(aliases),
            "superseded": superseded}  # fmt: skip


def pairs(found) -> set[tuple[str, str]]:
    return {(s.source, s.target) for s in found}


def test_evidence_makes_a_suggestion_and_the_same_input_gives_the_same_answer():
    notes = [
        note("a", "Alpha", tags=["ev", "grid"]),
        note("b", "Beta", tags=["ev", "grid"]),
        note("c", "Gamma Plan"),
        note("d", "Delta"),
        note("e", "Echo", tags=["ev"]),  # one shared tag is not enough
        note("old", "Old", tags=["ev", "grid"], superseded=True),
    ]
    stubs = [
        {"s": "d", "key": "gamma-plan"}
    ]  # unresolved link that is Gamma Plan's title but for punctuation
    found = link_suggest.suggest(notes, [], stubs)
    assert pairs(found) == {("a", "b"), ("c", "d")}
    assert found == link_suggest.suggest(list(reversed(notes)), [], stubs)
    why = {(s.source, s.target): s.why for s in found}
    assert why["a", "b"] == ("shared tag x2",) and why["c", "d"] == ("unresolved link names it x1",)
    assert (
        link_suggest.suggest(notes, [{"s": "b", "t": "a"}], []) == []
    )  # already linked, either way
    common = [note(f"n{i}", f"N{i}", tags=["x", "y"]) for i in range(link_suggest.COMMON_TAG + 1)]
    assert link_suggest.suggest(common, [], []) == []  # a tag everything carries says nothing
    many = [note("hub", "Hub", tags=["p", "q", "r", "s"])] + [
        note(f"z{i}", f"Z{i}", tags=["p", "q", "r", "s"]) for i in range(6)
    ]
    from collections import Counter

    assert (
        max(Counter(s.source for s in link_suggest.suggest(many, [], [])).values())
        == link_suggest.PER_NOTE
    )


def test_a_note_is_only_named_where_all_its_readers_may_see_it():
    t = ["one", "two"]
    wide, narrow = note("w", "Wide", "business", t), note("n", "Narrow", "business/mhb", t)
    assert pairs(link_suggest.suggest([narrow, wide], [], [])) == {
        ("w", "n")
    }  # a business reader sees business/mhb
    for other in ("personal", "business/other", "system:agents"):
        assert (
            link_suggest.suggest(
                [note("m", "M", "business/mhb", t), note("o", "O", other, t)], [], []
            )
            == []
        )
    deen = note("q", "Tahajjud", "personal/deen", t)
    for peer in (note("p", "P", "personal", t), note("r", "R", "personal/deen", t)):
        assert link_suggest.suggest([deen, peer], [], []) == []  # restricted takes no part at all
    twins = [note("a", "A", tags=t), note("b", "Same", tags=t), note("c", "Same")]
    assert pairs(link_suggest.suggest(twins, [], [])) == {
        ("b", "a")
    }  # never a link by a title two notes hold


async def test_suggestions_become_one_proposal_per_note_and_keep_what_is_there(tmp_path):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    head = '---\nsummary: s\nrelated_to: ["[[Kept]]"]\n---\nbody\n'
    a = drive.add_file("Alpha.md", head, root)
    private = drive.add_file("P.md", "---\nvisibility: private\n---\nx", root)
    nested = drive.add_file("N.md", "---\nrelated_to:\n  - [[Unquoted]]\n---\nx", root)
    wanted = [
        link_suggest.Suggestion(a, "b", "Beta", 2.0, ()),
        link_suggest.Suggestion(a, "c", "Kept", 2.0, ()),
        link_suggest.Suggestion(private, "b", "Beta", 2.0, ()),
        link_suggest.Suggestion(nested, "b", "Beta", 2.0, ()),
    ]
    db = str(tmp_path / "proposals.db")
    done = await link_suggest.propose(drive, wanted, db, {})
    assert (
        done[a] == "proposed 1"
        and done[private].startswith("private")
        and "by hand" in done[nested]
    )
    (row,) = proposals.rows(db)
    assert row["note_id"] == a and row["author"] == link_suggest.AUTHOR
    assert row["ops"] == [
        {"op": "set_frontmatter", "fields": {"related_to": ["[[Kept]]", "[[Beta]]"]}}
    ]
    assert (await link_suggest.propose(drive, wanted, db, {}))[a] == "a proposal is already waiting"
    assert proposals.reject(db, row["id"], "ayman")
    assert (await link_suggest.propose(drive, wanted, db, {}))[
        a
    ] == "a suggestion was turned down before"


def test_v2_reads_the_line_a_suggestion_writes():
    text = '---\nrelated_to: ["[[Beta]]"]\n---\nbody\n'
    assert parse_note(text, filename="a.md", strict=True).relations == {"RELATED_TO": ["Beta"]}
    assert parse_note(text, filename="a.md").relations == {}  # v1 is as before


async def test_an_accepted_suggestion_is_written_by_brain_write(tmp_path):
    from brain.write_mcp import Writer
    from tests.brain.test_write_mcp import MD, ROOT, FakeWriteDrive

    drive = FakeWriteDrive()
    drive.text[MD] = "---\nsummary: s\n---\nbody stays\n"
    db = str(tmp_path / "proposals.db")
    meta = drive.files[MD]
    proposals.add(db, MD, meta["modifiedTime"], [{"op": "set_frontmatter", "fields": {"related_to": ["[[Beta]]"]}}],
                  link_suggest.AUTHOR, base_parents=meta["parents"], base_name=meta["name"])  # fmt: skip
    writer = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "w.log"), guards=True)
    (row,) = proposals.rows(db)
    got = proposals.apply(db, writer, row["id"], "librarian")
    assert got["state"] == "applied" and drive.text[MD].endswith("---\nbody stays\n")
    assert parse_note(drive.text[MD], filename="a.md", strict=True).relations == {
        "RELATED_TO": ["Beta"]
    }
