"""TASK-246: proposals to edit a note. Two on one base give one `applied` and one `stale`; only the single writer applies; a lease
keeps a second applier out; private and restricted notes take none; only the change is stored. Fake Drive, no Google calls."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from brain import proposals
from brain.mcp import tools
from brain.write_mcp import Writer, build_server
from tests.brain.mcp_fakes import N
from tests.brain.test_mcp_server import NOTES, open_stack
from tests.brain.test_write_mcp import MD, ROOT, FakeWriteDrive

NOTE = "# a\n\nline one\nline two\n"


@pytest.fixture
def world(tmp_path):
    drive = FakeWriteDrive()
    drive.text[MD] = NOTE
    writer = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "write.log"))
    return drive, writer, str(tmp_path / "proposals.db")


def propose(db, drive, ops, who, base: str | None = None):
    """A proposal against the note as it is in the fake Drive right now."""
    now = drive.files[MD]
    return proposals.add(
        db,
        MD,
        base or now["modifiedTime"],
        ops,
        who,
        base_parents=now["parents"],
        base_name=now["name"],
    )


def edit(old: str, new: str) -> list[dict]:
    return [{"op": "edit_note", "old_text": old, "new_text": new}]


def state_of(db: str, pid: str) -> str:
    found = proposals.get(db, pid)
    assert found is not None
    return found["state"]


def refused(status: int, fn, *a, **kw) -> None:
    with pytest.raises(proposals.ProposalError) as e:
        fn(*a, **kw)
    assert e.value.status == status, e.value


def test_two_proposals_on_one_base_give_one_apply_and_one_stale(world):
    drive, writer, db = world
    first = propose(db, drive, edit("line one", "LINE ONE"), "w1")
    second = propose(db, drive, edit("line two", "LINE TWO"), "w2")
    assert [p["author"] for p in proposals.rows(db)] == ["w1", "w2"]
    assert proposals.apply(db, writer, first["id"], "librarian")["state"] == "applied"
    got = proposals.apply(db, writer, second["id"], "librarian")
    assert (got["state"], got["reason"]) == ("stale", "note changed")
    assert drive.text[MD] == NOTE.replace("line one", "LINE ONE")  # nothing lost, nothing half done
    assert [c[0] for c in drive.calls] == ["update"]
    assert proposals.counts(db) == {"applied": 1, "stale": 1}
    refused(409, proposals.apply, db, writer, first["id"], "librarian")


def test_only_the_writer_or_ayman_applies_or_rejects(world):
    drive, writer, db = world
    made = propose(db, drive, edit("line one", "x"), "w1")
    for actor in ("w1", "oauth-claude-ai-cb7f", "chatgpt", "agent-hub-eng3", ""):
        refused(403, proposals.apply, db, writer, made["id"], actor)
        refused(403, proposals.reject, db, made["id"], actor)
    assert drive.calls == [] and state_of(db, made["id"]) == "pending"
    assert proposals.apply(db, writer, made["id"], "ayman")["state"] == "applied"


def test_a_lease_blocks_a_second_applier_until_it_runs_out(world):
    drive, writer, db = world
    made = propose(db, drive, edit("line one", "x"), "w1")
    now = datetime.now(UTC)
    assert proposals.lease(db, MD, "other", now) and not proposals.lease(db, MD, "third", now)
    refused(409, proposals.apply, db, writer, made["id"], "librarian", now)
    assert drive.calls == [] and state_of(db, made["id"]) == "pending"
    later = now + timedelta(
        seconds=proposals.LEASE_S + 1
    )  # a crashed holder does not block for ever
    assert proposals.apply(db, writer, made["id"], "librarian", later)["state"] == "applied"
    assert proposals.lease(db, MD, "next", later)  # released after the apply


def test_a_refused_write_is_rejected_and_a_drive_failure_leaves_it_waiting(world, monkeypatch):
    drive, writer, db = world
    made = propose(db, drive, edit("not there", "x"), "w1")
    got = proposals.apply(db, writer, made["id"], "librarian")
    assert got["state"] == "rejected" and "not found" in got["reason"]
    again = propose(db, drive, edit("line one", "x"), "w1")

    def boom(*a):
        raise OSError("drive down")

    monkeypatch.setattr(drive, "update_content", boom)
    with pytest.raises(OSError):
        proposals.apply(db, writer, again["id"], "librarian")
    assert state_of(db, again["id"]) == "pending"
    assert proposals.lease(db, MD, "next")


def test_stale_or_rejected_is_decided_by_the_note_not_by_the_refusals_words(world, monkeypatch):
    from brain.write_mcp import WriteRefused

    drive, writer, db = world

    def guard(*a):  # a guard that happens to say "changed" while the note did not move
        raise WriteRefused("too much of the note would be changed: use smaller steps")

    first = propose(db, drive, edit("line one", "x"), "w1")
    monkeypatch.setattr(writer, "edit_note", guard)
    assert proposals.apply(db, writer, first["id"], "librarian")["state"] == "rejected"

    def raced(*a):  # somebody else wrote between the applier's read and the write
        drive._touch(MD)  # noqa: SLF001
        raise WriteRefused("read it again")

    second = propose(db, drive, edit("line one", "x"), "w1")
    monkeypatch.setattr(writer, "edit_note", raced)
    assert proposals.apply(db, writer, second["id"], "librarian")["state"] == "stale"


PRIVATE, DEEN, OTHER = "PRIVATEFOLDER1", "DEENFOLDER0001", "OTHERFOLDER001"


def folders(drive) -> None:
    from brain.write_mcp import FOLDER_MIME

    drive._add(PRIVATE, "_Private", FOLDER_MIME, ROOT)  # noqa: SLF001
    drive._add("PERSONALFOLDR1", "Personal", FOLDER_MIME, ROOT)  # noqa: SLF001
    drive._add(DEEN, "Deen", FOLDER_MIME, "PERSONALFOLDR1")  # noqa: SLF001
    drive._add(OTHER, "Projects", FOLDER_MIME, ROOT)  # noqa: SLF001


@pytest.mark.parametrize("where", [PRIVATE, DEEN, OTHER])
def test_a_note_moved_since_the_proposal_is_stale_even_when_its_time_did_not_move(world, where):
    drive, writer, db = world
    folders(drive)
    made = propose(db, drive, edit("line one", "x"), "w1")
    drive.files[MD]["parents"] = [where]  # a move that leaves modifiedTime alone
    got = proposals.apply(db, writer, made["id"], "librarian")
    assert got["state"] == "stale" and drive.calls == [] and drive.text[MD] == NOTE


def test_two_moves_on_one_base_give_one_apply_and_one_stale(world, monkeypatch):
    drive, writer, db = world
    folders(drive)

    def move(fid, add, remove):  # Drive need not touch modifiedTime on a move
        drive.calls.append(("move", fid, add, remove))
        drive.files[fid]["parents"] = [add]
        return dict(drive.files[fid])

    monkeypatch.setattr(drive, "move", move)
    first = propose(db, drive, [{"op": "move_note", "new_parent_id": OTHER}], "w1")
    second = propose(db, drive, [{"op": "move_note", "new_parent_id": ROOT}], "w2")
    # another folder is another domain: it takes his yes
    assert proposals.apply(db, writer, first["id"], "librarian")["state"] == "pending"
    assert proposals.accept(db, first["id"])
    assert proposals.apply(db, writer, first["id"], "librarian")["state"] == "applied"
    assert proposals.apply(db, writer, second["id"], "librarian")["state"] == "stale"
    assert [c[0] for c in drive.calls] == ["move"] and drive.files[MD]["parents"] == [OTHER]


def front(line: str) -> list[dict]:
    return [{"op": "set_frontmatter", "fields": dict([line.split("=")])}]


@pytest.mark.parametrize(
    "ops, says",
    [
        ([{"op": "move_note", "new_parent_id": PRIVATE}], "hidden"),
        ([{"op": "move_note", "new_parent_id": DEEN}], "personal/deen (restricted)"),
        ([{"op": "move_note", "new_parent_id": OTHER}], "from system:inbox to projects"),
        (front("visibility=private"), "hidden"),
        (edit("# a", "---\nvisibility: private\n---\n# a"), "hidden"),
    ],
)
def test_a_change_of_who_can_see_a_note_waits_for_ayman_to_accept_what_it_says(world, ops, says):
    drive, writer, db = world
    folders(drive)
    made = propose(db, drive, ops, "w1")
    assert proposals.accept(db, made["id"])  # a yes given before anyone said what would change
    got = proposals.apply(db, writer, made["id"], "librarian")
    assert got["state"] == "pending" and got["reason"].startswith(proposals.NEEDS_OWNER)
    assert says in got["reason"] and drive.calls == []
    found = proposals.get(db, made["id"])
    assert found is not None and not found["accepted_by_owner"] and found["reason"] == got["reason"]
    assert (
        proposals.apply(db, writer, made["id"], "ayman")["state"] == "pending"
    )  # not a yes either
    assert drive.calls == []
    assert proposals.accept(db, made["id"])
    assert proposals.apply(db, writer, made["id"], "librarian")["state"] == "applied"
    assert len(drive.calls) == 1


def test_a_direct_write_never_changes_who_can_see_a_note(world, monkeypatch, tmp_path):
    from brain.write_mcp import NeedsOwner

    drive, _, _ = world
    folders(drive)
    monkeypatch.setenv("BRAIN_PROPOSALS", "1")
    writer = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "w.log"), guards=False)
    base = drive.files[MD]["modifiedTime"]
    for call in (
        lambda: writer.set_frontmatter(MD, {"visibility": "private"}, base),
        lambda: writer.edit_note(MD, "# a", "---\nvisibility: private\n---\n# a", base),
        lambda: writer.update_note(MD, "---\nvisibility: private\n---\n" + NOTE, base),
        lambda: writer.move_note(MD, OTHER),
    ):
        with pytest.raises(NeedsOwner):
            call()
    assert drive.calls == []
    writer.set_frontmatter(MD, {"summary": "two lines"}, base)  # anything else is as before
    assert len(drive.calls) == 1


def test_the_audience_of_a_google_doc_header_under_a_heading_counts():
    from brain import write_guard

    head = "My note\n\ntype: note\ndomain: personal/health\n\nbody\n"
    before = write_guard.audience(head, "n", ["Personal"], doc=True)
    after = write_guard.audience(
        head.replace("personal/health", "personal/deen"), "n", ["Personal"], doc=True
    )
    assert write_guard.check_audience(before, after)
    same = write_guard.audience(head.replace("body", "more body"), "n", ["Personal"], doc=True)
    assert write_guard.check_audience(before, same) is None


def test_a_note_marked_private_without_a_new_time_takes_no_write(world):
    drive, writer, db = world
    made = propose(db, drive, edit("line one", "x"), "w1")
    drive.text[MD] = "---\nvisibility: private\n---\n" + NOTE
    got = proposals.apply(db, writer, made["id"], "librarian")
    assert got["state"] == "rejected" and "private" in got["reason"] and drive.calls == []


def test_a_decided_proposal_keeps_only_the_name_of_its_change(world):
    drive, writer, db = world
    one = propose(db, drive, edit("line one", "SECRET-FRAGMENT"), "w1")
    two = propose(db, drive, edit("line two", "OTHER-FRAGMENT"), "w2")
    proposals.apply(db, writer, one["id"], "librarian")
    proposals.reject(db, two["id"], "ayman")
    kept = proposals.rows(db, None)
    assert [p["ops"] for p in kept] == [[{"op": "edit_note"}]] * 2 and {
        p["base_name"] for p in kept
    } == {""}
    assert "FRAGMENT" not in str(kept) and "line one" not in str(kept)


def test_only_one_small_change_is_stored_never_the_note(world):
    drive, writer, db = world
    for bad in (
        [{"op": "update_note", "markdown": "the whole note"}],
        edit("a", "b") * 2,
        edit("x" * (proposals.TEXT_CAP + 1), "y"),
        [{"op": "edit_note", "old_text": "a"}],
        [{"op": "edit_note", "old_text": "a", "new_text": "b", "markdown": "body"}],
        [],
        "edit",
    ):
        refused(422, propose, db, drive, bad, "w1")
    refused(422, propose, db, drive, edit("a", "b"), "w1", base="yesterday")
    assert proposals.rows(db) == []
    for _ in range(proposals.PENDING_PER_AUTHOR):
        propose(db, drive, edit("a", "b"), "w1")
    refused(429, propose, db, drive, edit("a", "b"), "w1")
    assert os.stat(db).st_mode & 0o777 == 0o600
    assert "line two" not in str(proposals.rows(db))
    proposals.forget_in(db, MD)  # the note turned private or went away
    assert proposals.rows(db, None) == []
    absent = db + ".absent"
    proposals.forget_in(absent, MD)
    assert not os.path.exists(absent)


def test_old_proposals_expire(world):
    drive, writer, db = world
    made = propose(db, drive, edit("line one", "x"), "w1")
    later = datetime.now(UTC) + timedelta(days=proposals.EXPIRE_DAYS + 1)
    assert proposals.rows(db, "pending", now=later) == []
    assert state_of(db, made["id"]) == "expired"


def test_the_writer_server_offers_apply_only_with_the_store(world):
    drive, writer, db = world
    made = propose(db, drive, edit("line one", "via server"), "w1")

    async def go():
        plain = sorted(t.name for t in await build_server(writer).list_tools())
        mcp = build_server(writer, proposals_db=db)
        names = sorted(t.name for t in await mcp.list_tools())
        listed = await mcp.call_tool("list_proposals", {})
        out = await mcp.call_tool("apply_proposal", {"proposal_id": made["id"]})
        return plain, names, listed, out

    plain, names, listed, out = asyncio.run(go())
    assert not [n for n in plain if "proposal" in n]
    assert set(names) - set(plain) == {"list_proposals", "apply_proposal", "reject_proposal"}
    assert "via server" in str(listed) and "applied" in str(out) and "via server" in drive.text[MD]


BASE = "2026-11-02T00:00:00Z"  # what FakeSource says the note's modifiedTime is


async def call(st, token: str, name: str, args: dict) -> tuple[bool, str]:
    async with st.session(token) as s:
        r = await s.call_tool(name, args)
    return bool(r.is_error), r.content[0].text if r.content else ""


async def test_brain_mcp_takes_a_proposal_only_for_a_note_the_agent_may_read(tmp_path, monkeypatch):
    db = str(tmp_path / "proposals.db")
    deen = N("d1", "Deen Note", "personal/deen", path="Personal/Deen/Deen Note.md")
    import tests.brain.test_mcp_server as server

    monkeypatch.setitem(server.TEXTS, "d1", "restricted body")
    monkeypatch.setitem(server.TEXTS, "gone", "x")
    real = server.create_brain_app
    monkeypatch.setattr(
        server, "create_brain_app", lambda *a, **kw: real(*a, **kw, proposals_db=db)
    )
    async with open_stack(tmp_path, notes=[*NOTES, deen]) as st:
        local = await st.agent("w1", "local", ["hub:read", "brain:read", "brain:read_content"])
        reader = await st.agent("r1", "local", ["hub:read", "brain:read"])
        cloud = await st.agent(
            "c1", "public", ["brain:read"], ["brain:read:business", "brain:read_content:business"]
        )
        args = {"drive_id": "b1", "base_modified": BASE, "ops": edit("Acme", "ACME")}
        err, out = await call(st, local, "propose_edit", args)
        assert not err and '"pending"' in out, out
        assert [p["author"] for p in proposals.rows(db)] == ["w1"]  # from the token
        for token, change, why in (
            (local, {"drive_id": "d1"}, "404"),  # restricted, even for an agent that can read it
            (local, {"drive_id": "gone"}, "404"),  # not in the graph: private notes never are
            (local, {"base_modified": "2026-01-01T00:00:00Z"}, "409"),
            (cloud, {}, "403"),
        ):
            err, out = await call(st, token, "propose_edit", {**args, **change})
            assert err and why in out, (change, out)
        st.source.parents["b1"] = ["_Private-folder"]  # moved since the index run
        err, out = await call(st, local, "propose_edit", args)
        assert err and "404" in out
        assert len(proposals.rows(db)) == 1
        async with st.session(reader) as s:
            names = {t.name for t in (await s.list_tools()).tools}
        assert "propose_edit" not in names and "list_proposals" in names
        assert not [n for n in names if n.startswith(("apply", "reject"))]  # brain-mcp never writes
        err, mine = await call(st, local, "list_proposals", {})
        err, other = await call(st, reader, "list_proposals", {})
        assert "ACME" in mine and "ACME" not in other and '"w1"' in other
        stranger = await st.agent("c2", "public", ["brain:read"], ["brain:read:businessx"])
        err, none = await call(st, stranger, "list_proposals", {})
        assert json.loads(none)["proposals"] == []


async def test_off_by_default_the_tools_are_not_listed(tmp_path):
    async with open_stack(tmp_path) as st:
        local = await st.agent("w1", "local", ["hub:read", "brain:read", "brain:read_content"])
        async with st.session(local) as s:
            names = {t.name for t in (await s.list_tools()).tools}
    assert not set(tools.PROPOSAL_TOOLS) & names
