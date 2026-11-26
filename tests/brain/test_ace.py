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
    assert "```\n\n- skipping review\n" in new and inserted_only(NOTE, new)
    new, _ = ace.add_bullets(NOTE, "", ["last"])
    assert new.endswith("```\n\n- last\n") and inserted_only(NOTE, new)
    assert ace.add_bullets(NOTE, "Avoid", ["pushing on Friday"]) == (
        NOTE,
        0,
    )  # merged by exact text
    new, n = ace.add_bullets(
        NOTE, "Avoid", ["not a bullet", "Pushing on Friday", "x", "x"]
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
    made = [propose(db, drive, "Do", [f"lesson {i % 7}", "lesson 0"], f"w{i}") for i in range(10)]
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


def section_of(text: str, title: str) -> list[str]:
    """What a reader sees as the list items of a section (read with the parser, not by eye)."""
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(text.split("---\n", 2)[2])
    out, current = [], None
    for i, t in enumerate(tokens):
        if t.type == "heading_open" and t.level == 0:
            current = tokens[i + 1].content
        if t.type == "list_item_open" and current == title:
            out.append(next(x.content for x in tokens[i:] if x.type == "inline"))
    return out


@pytest.mark.parametrize(
    "body",
    [
        "## Rules\n\n- a\n\n```\n~~~\n## x\n- y\n```\n\n## Other\n",  # another fence character inside
        "## Rules\n\n- a\n\n````\n```\n## x\n```\n````\n\n## Other\n",  # a longer fence
        "## Rules\n\n- a\n\nNever do this\n-----\n\n- b\n",  # a setext heading ends the section
        "Rules\n-----\n- a\n\nOther\n=====\n",
        "## Rules\n\n- a\n\n<!--\n## hidden\n- not seen\n-->\n\n## Other\n",
        "## Rules\n\n- a\nlazy continuation\n\n> ## quoted\n> - quoted\n\n## Other\n",
        "## Rules\n\n1. one\n2. two\n## Other\n",
        "## Rules\n## Other\n",
    ],
    ids=[
        "tilde-in-backtick",
        "long-fence",
        "setext-after",
        "setext-itself",
        "comment",
        "quote-and-lazy",
        "ordered",
        "empty",
    ],
)
def test_a_bullet_lands_in_its_section_as_a_reader_sees_it(body):
    text = HEAD + body
    new, n = ace.add_bullets(text, "Rules", ["ZZ new"])
    assert n == 1 and inserted_only(text, new)
    assert "ZZ new" in section_of(new, "Rules"), new
    for other in ("Other", "Never do this"):
        assert "ZZ new" not in section_of(new, other)


@pytest.mark.parametrize(
    "body",
    [
        "## Rules\n\n- a\n\n```\nopen code\n",
        "## Rules\n\n<pre>\nopen\n",
    ],
)
def test_what_would_swallow_the_bullet_refuses_the_write(body):
    with pytest.raises(ace.AceError):
        ace.add_bullets(HEAD + body, "Rules", ["ZZ new"])


def test_a_duplicate_is_one_of_the_same_section_and_odd_line_breaks_are_not_lines():
    text = HEAD + "## Do\n\n- same\n\n## Avoid\n\n- other\u2028still one line\n"
    assert ace.add_bullets(text, "Do", ["same"]) == (text, 0)
    new, n = ace.add_bullets(text, "Avoid", ["same"])
    assert n == 1 and new == text + "- same\n"


def test_an_edit_in_the_middle_of_an_apply_leaves_the_bullets_waiting(tmp_path, monkeypatch):
    drive, writer, db = store(tmp_path)
    made = propose(db, drive, "Do", ["a lesson"])
    real = drive.read_full
    calls = []

    def meanwhile(*a):
        calls.append(1)
        if (
            len(calls) == 2
        ):  # the applier looked at the note; somebody writes while the bullets are prepared
            drive._touch(MD)  # noqa: SLF001
        return real(*a)

    monkeypatch.setattr(drive, "read_full", meanwhile)
    assert proposals.apply(db, writer, made["id"], "librarian")["state"] == "pending"
    monkeypatch.setattr(drive, "read_full", real)
    assert proposals.apply(db, writer, made["id"], "librarian")["state"] == "applied"


@pytest.mark.parametrize(
    "body",
    [
        "## Rules\n\n- a\n\n%%\nnot shown\n## Rules\n- hidden\n%%\n\n## Other\n",
        "## Rules\n\n- a %% inline %%\n\n## Other\n",
        "## Rules\n\n- a\n\n%% one line %%\n## Other\n",
        "## Rules\n\ntext <!-- a comment\nthat goes on --> and ends\n\n## Other\n",
        "## Rules\n\n- `%%` is code, so is\n\n```\n%%\n```\n\n## Other\n",
    ],
    ids=[
        "obsidian-block",
        "obsidian-inline",
        "obsidian-line",
        "mid-paragraph-html",
        "marks-in-code",
    ],
)
def test_a_bullet_never_lands_inside_a_comment(body):
    text = HEAD + body
    new, n = ace.add_bullets(text, "Rules", ["ZZ new"])
    assert n == 1 and inserted_only(text, new)
    seen = section_of(HEAD + ace._visible(new.removeprefix(HEAD)), "Rules")  # noqa: SLF001  what a reader is shown
    assert "ZZ new" in seen, new


@pytest.mark.parametrize(
    "body",
    [
        "## Rules\n\n- a %% opened\nstill hidden\n",
        "## Rules\n\n- a\n\n%%\nnever closed\n",
        "## Rules\n\ntext <!-- open\n",
    ],
)
def test_an_unclosed_comment_never_swallows_a_bullet(body):
    try:
        new, _ = ace.add_bullets(HEAD + body, "Rules", ["ZZ new"])
    except ace.AceError:
        return
    assert "ZZ new" in ace._visible(new.removeprefix(HEAD))  # noqa: SLF001  put BEFORE the comment, never in it
