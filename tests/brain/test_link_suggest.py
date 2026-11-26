"""W2-6: link suggestions are deterministic, never name a note its readers may not see, and only ever become proposals."""

from __future__ import annotations

from typing import Any

import pytest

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


async def test_a_proposal_holds_target_ids_only_one_per_source(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_LINK_SUGGEST", "1")
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    a = drive.add_file("Alpha.md", "x", root)
    wanted = [
        link_suggest.Suggestion(a, "note-beta", 2.0, ()),
        link_suggest.Suggestion(a, "note-gamma", 2.0, ()),
    ]
    db = str(tmp_path / "proposals.db")
    assert (await link_suggest.propose(drive, wanted, db))[a] == "proposed 2"
    (row,) = proposals.rows(db)
    assert (
        row["ops"] == [{"op": "link_notes", "targets": ["note-beta", "note-gamma"]}]
        and row["author"] == link_suggest.AUTHOR
    )
    assert (await link_suggest.propose(drive, wanted, db))[a] == "a proposal is already waiting"
    assert proposals.reject(db, row["id"], "ayman")
    assert (await link_suggest.propose(drive, wanted, db))[
        a
    ] == "a suggestion was turned down before"
    monkeypatch.delenv("BRAIN_LINK_SUGGEST")
    with pytest.raises(proposals.ProposalError):
        proposals.check_ops([{"op": "link_notes", "targets": ["note-beta"]}])


TARGET, AREA, DEEN_F, HIDE = "TARGETNOTE0001", "AREAFOLDER0001", "DEENFOLDER0001", "PRIVATEFOLDER1"
SECRET = "Zzz Secret Title"


def linked_world(
    tmp_path, monkeypatch, source_head='---\nsummary: s\nrelated_to: ["[[Kept]]"]\n---\n'
):
    from brain.write_mcp import FOLDER_MIME, Writer
    from tests.brain.test_write_mcp import MD, ROOT, FakeWriteDrive

    monkeypatch.setenv("BRAIN_LINK_SUGGEST", "1")
    drive = FakeWriteDrive()
    drive.text[MD] = source_head + "body stays\n"
    parent = drive.files[MD]["parents"][0]
    drive._add(TARGET, SECRET + ".md", "text/markdown", parent)  # noqa: SLF001
    drive.text[TARGET] = "---\nsummary: t\n---\nx\n"
    drive._add(HIDE, "_Private", FOLDER_MIME, ROOT)  # noqa: SLF001
    drive._add("PERSONALFOLDR1", "Personal", FOLDER_MIME, ROOT)  # noqa: SLF001
    drive._add(DEEN_F, "Deen", FOLDER_MIME, "PERSONALFOLDR1")  # noqa: SLF001
    drive._add(AREA, "Projects", FOLDER_MIME, ROOT)  # noqa: SLF001
    writer = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "w.log"), guards=True)
    return drive, writer, str(tmp_path / "proposals.db"), MD


def link(db, drive, source):
    meta = drive.files[source]
    return proposals.add(db, source, meta["modifiedTime"], [{"op": "link_notes", "targets": [TARGET]}], link_suggest.AUTHOR,
                         base_parents=meta["parents"], base_name=meta["name"])  # fmt: skip


def closings(drive):
    def private_header():
        drive.text[TARGET] = "---\nvisibility: private\n---\nx\n"

    def move(folder):
        return lambda: drive.files[TARGET].update(parents=[folder])  # modifiedTime does not move

    def trash():
        drive.files[TARGET]["trashed"] = True

    def broken():
        drive.text[TARGET] = "---\ntitle: a: b\n---\nx\n"

    return {"private": private_header, "_Private": move(HIDE), "deen": move(DEEN_F), "other domain": move(AREA),
            "trash": trash, "broken header": broken}  # fmt: skip


WAYS = ("private", "_Private", "deen", "other domain", "trash", "broken header")


@pytest.mark.parametrize("when", ["before the proposal", "after the proposal"])
@pytest.mark.parametrize("way", WAYS)
def test_a_target_that_is_no_longer_visible_is_never_named(tmp_path, monkeypatch, way, when):
    drive, writer, db, source = linked_world(tmp_path, monkeypatch)
    if when == "before the proposal":  # the suggestion came from an index that had not noticed yet
        closings(drive)[way]()
    made = link(db, drive, source)
    assert SECRET not in str(proposals.rows(db))
    if when == "after the proposal":
        closings(drive)[way]()
    before = drive.text[source]
    got = proposals.apply(db, writer, made["id"], "librarian")
    assert got["state"] == "rejected" and "visible" in got["reason"], got
    assert drive.text[source] == before and not drive.calls
    assert SECRET not in str(got) + str(proposals.rows(db, state=None))


def test_an_accepted_link_is_written_with_the_title_the_target_has_then(tmp_path, monkeypatch):
    drive, writer, db, source = linked_world(tmp_path, monkeypatch)
    made = link(db, drive, source)
    drive.text[TARGET] = "---\ntitle: Renamed Since\n---\nx\n"
    got = proposals.apply(db, writer, made["id"], "librarian")
    assert got["state"] == "applied", got
    assert drive.text[source].endswith("---\nbody stays\n")
    related = parse_note(drive.text[source], filename="a.md", strict=True).relations["RELATED_TO"]
    assert related == ["Kept", "Renamed Since"]
    again = link(db, drive, source)  # already there: nothing to write
    writes = len(drive.calls)
    assert (
        proposals.apply(db, writer, again["id"], "librarian")["state"] == "applied"
        and len(drive.calls) == writes
    )


def test_v2_reads_the_line_a_suggestion_writes():
    text = '---\nrelated_to: ["[[Beta]]"]\n---\nbody\n'
    assert parse_note(text, filename="a.md", strict=True).relations == {"RELATED_TO": ["Beta"]}
    assert parse_note(text, filename="a.md").relations == {}  # v1 is as before
