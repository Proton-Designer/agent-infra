"""W2-7: playbook delta updates only ever add bullets, merge exact duplicates, and go through proposals and the write guards."""

from __future__ import annotations

import pytest

from brain import ace, proposals
from brain.write_mcp import Writer
from tests.brain.test_write_mcp import MD, ROOT, FakeWriteDrive

HEAD = "---\ntype: playbook\nsummary: how we ship\n---\n"
NOTE = (
    HEAD
    + "# Ship\n\nSome words.\n\n## Do\n\n- run the tests\n  with a continuation\n\n## Avoid\n\n* pushing on Friday\n\n```\n- not a bullet\n```\n"
)


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv("BRAIN_ACE", "1")


def inserted_only(old: str, new: str) -> bool:
    """Every old line is still there, byte for byte and in order."""
    rest = iter(new.splitlines(keepends=True))
    return all(any(line == other for other in rest) for line in old.splitlines(keepends=True))


def bullets(text: str) -> list[str]:
    return [ln.strip()[2:] for ln in text.splitlines() if ln.strip()[:2] in ("- ", "* ")]


def test_bullets_are_added_in_their_section_and_nothing_else_moves():
    new, n = ace.add_bullets(NOTE, "do", ["read the diff"])
    assert n == 1 and inserted_only(NOTE, new)
    assert "  with a continuation\n- read the diff\n\n## Avoid" in new
    new, n = ace.add_bullets(NOTE, "Avoid", ["skipping review"])
    assert "```\n\n* skipping review\n" in new and inserted_only(NOTE, new)
    new, _ = ace.add_bullets(NOTE, "", ["last"])
    assert new.endswith("```\n\n- last\n") and inserted_only(NOTE, new)
    assert ace.add_bullets(NOTE, "Do", ["run the tests", "pushing on Friday"]) == (
        NOTE,
        0,
    )  # merged by exact text
    new, n = ace.add_bullets(
        NOTE, "Do", ["not a bullet", "Run the tests", "x", "x"]
    )  # fenced text and case differ
    assert n == 3
    crlf = NOTE.replace("\n", "\r\n")
    new, _ = ace.add_bullets(crlf, "Do", ["y"])
    assert "- y\r\n" in new and inserted_only(crlf, new)
    assert (
        ace.add_bullets(HEAD + "text without a newline", "", ["z"])[0]
        == HEAD + "text without a newline\n\n- z\n"
    )
    with pytest.raises(ace.AceError):
        ace.add_bullets(NOTE, "Nope", ["q"])
    with pytest.raises(ace.AceError):
        ace.add_bullets(HEAD + "```\nopen", "", ["q"])


def test_a_bullet_is_plain_words_on_one_line():
    for bad in (
        ["two\nlines"],
        ["- marked"],
        ["# heading"],
        ["```"],
        ["---"],
        [""],
        ["x" * 501],
        [],
        ["a"] * 21,
        "a",
    ):
        with pytest.raises(ace.AceError):
            ace.check("Do", bad)
    assert ace.check("## Do ", ["  keep  "]) == ("Do", ["keep"])


def store(tmp_path):
    drive = FakeWriteDrive()
    drive.text[MD] = NOTE
    writer = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "w.log"), guards=True)
    return drive, writer, str(tmp_path / "proposals.db")


def propose(db, drive, section, wanted, who="w1"):
    meta = drive.files[MD]
    return proposals.add(db, MD, meta["modifiedTime"], [{"op": "add_bullets", "section": section, "bullets": wanted}], who,
                         base_parents=meta["parents"], base_name=meta["name"])  # fmt: skip


def test_ten_runs_on_one_base_only_ever_grow_the_playbook(tmp_path):
    drive, writer, db = store(tmp_path)
    made = [
        propose(db, drive, "Do", [f"lesson {i % 7}", "run the tests"], f"w{i}") for i in range(10)
    ]
    seen = bullets(drive.text[MD])
    for (
        row
    ) in made:  # every one was proposed against the same revision: none is lost, none is stale
        before = drive.text[MD]
        assert proposals.apply(db, writer, row["id"], "librarian")["state"] == "applied"
        assert inserted_only(before, drive.text[MD])
        now = bullets(drive.text[MD])
        assert set(seen) <= set(now) and len(now) >= len(seen) and len(now) == len(set(now))
        seen = now
    assert sorted(b for b in seen if b.startswith("lesson")) == [f"lesson {i}" for i in range(7)]
    assert drive.text[MD].startswith(HEAD)


def test_it_goes_through_the_guards_and_only_for_playbooks(tmp_path):
    drive, writer, db = store(tmp_path)
    secret = propose(db, drive, "Do", ["password: hunter2hunter2"])
    got = proposals.apply(db, writer, secret["id"], "librarian")
    assert got["state"] == "rejected" and "secret" in got["reason"] and drive.text[MD] == NOTE
    drive.text[MD] = NOTE.replace("type: playbook", "type: note")
    other = propose(db, drive, "Do", ["a lesson"])
    got = proposals.apply(db, writer, other["id"], "librarian")
    assert (
        got["state"] == "rejected"
        and "playbook" in got["reason"]
        and "a lesson" not in drive.text[MD]
    )
    drive.text[MD] = NOTE
    moved = propose(db, drive, "Do", ["a lesson"])
    drive.files[MD]["name"] = "Renamed.md"
    assert proposals.apply(db, writer, moved["id"], "librarian")["state"] == "stale"
    private = propose(db, drive, "Do", ["a lesson"])
    drive.text[MD] = NOTE.replace("type: playbook", "type: playbook\nvisibility: private")
    assert proposals.apply(db, writer, private["id"], "librarian")["state"] == "rejected"


def test_off_by_default_the_op_does_not_exist(tmp_path, monkeypatch):
    drive, writer, db = store(tmp_path)
    made = propose(db, drive, "Do", ["a lesson"])
    monkeypatch.delenv("BRAIN_ACE")
    with pytest.raises(proposals.ProposalError):
        propose(db, drive, "Do", ["another"])
    with pytest.raises(proposals.ProposalError):  # one stored while it was on waits
        proposals.apply(db, writer, made["id"], "librarian")
    assert drive.text[MD] == NOTE
