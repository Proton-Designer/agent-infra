"""NEWTASK-FILES: "Add files" in the New task form. The files are saved where the task is posted, go with its message, and are
copied along when the task is posted again for somebody else."""

from __future__ import annotations

import io

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.messages import attachments
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.teams import project_tasks
from tests.console.test_console import HX
from tests.console.test_new_task import setup

pytestmark = pytest.mark.asyncio
OWNER = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(sc.ALL_SCOPES), "t")
PDF = b"%PDF-1.4 a brief"


@pytest.fixture(autouse=True)
def on_a_disk(hub, tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "attachments_root", lambda settings: tmp_path / "attachments")


async def post(c, *names_and_bytes, **data):
    files = [("files", (n, b, "application/octet-stream")) for n, b in names_and_bytes]
    # as a browser sends a form whose file field was left empty
    files = files or [("files", ("", b"", "application/octet-stream"))]
    return await c.post("/dashboard/work/tasks", headers=HX, data=data, files=files)


async def files_of(hub, task_id):
    return await hub.db.fetchall(
        "SELECT a.*, m.room_id AS posted_in FROM attachments a JOIN messages m ON m.id=a.message_id"
        " WHERE a.message_id=? ORDER BY a.id",
        (task_id,),
    )


async def count(hub, table):
    return (await hub.db.fetchone(f"SELECT COUNT(*) AS n FROM {table}"))["n"]  # noqa: S608


@pytest.mark.parametrize("where", ["team project", "no project", "an agent of no project"])
async def test_the_files_go_with_the_task_into_its_room(hub, where):
    c, pid = await setup(hub)
    data = {
        "team project": {"project": pid},
        "no project": {"project": "none"},
        "an agent of no project": {"project": "none", "assignee": "real1-lead-1"},
    }[where]
    r = await post(c, ("brief.pdf", PDF), ("notes.txt", b"two words"), title="Read these", **data)
    assert r.status_code == 200, r.text
    got = await files_of(hub, r.json()["id"])
    assert [(f["name"], f["size"], f["uploader_id"]) for f in got] == [
        ("brief.pdf", len(PDF), "ayman"),
        ("notes.txt", 9, "ayman"),
    ]
    assert all(f["room_id"] == f["posted_in"] for f in got)
    down = await c.get(f"/dashboard/attachments/{got[0]['id']}")
    assert down.status_code == 200 and down.content == PDF


async def test_a_form_with_no_file_chosen_adds_the_task_as_before(hub):
    c, pid = await setup(hub)
    r = await post(c, project=pid, title="Nothing to add")
    assert r.status_code == 200, r.text
    assert await files_of(hub, r.json()["id"]) == []
    form = (await c.get("/dashboard/work/tasks/new?more=1")).text
    assert '<input type="file" name="files" multiple' in form


@pytest.mark.parametrize(
    "files,code,said",
    [
        ([(f"{n}.txt", b"x") for n in range(6)], None, None),
        ([("empty.txt", b"")], 422, "empty.txt is empty"),
        ([("ok.txt", b"x"), ("big.bin", b"x" * 40)], 413, "big.bin is over 25 MB"),
    ],
    ids=["six files", "an empty one", "one too big"],
)
async def test_a_refused_file_adds_no_task(hub, monkeypatch, files, code, said):
    c, pid = await setup(hub)
    monkeypatch.setattr(attachments, "MAX_FILE", 30)
    before = await count(hub, "tasks"), await count(hub, "attachments")
    r = await post(c, *files, project=pid, title="x")
    assert r.status_code >= 400, r.text
    if code:
        assert r.status_code == code and said in r.text, r.text
    assert (await count(hub, "tasks"), await count(hub, "attachments")) == before


async def test_an_overlong_field_and_a_missing_header_are_still_refused(hub):
    c, pid = await setup(hub)
    r = await post(c, project=pid, title="x" * 301)
    assert r.status_code == 422 and "title is too long" in r.text, r.text
    bare = await c.post(
        "/dashboard/work/tasks", data={"project": pid, "title": "x"}, files={"files": ("a", b"1")}
    )
    assert bare.status_code == 403
    assert await count(hub, "attachments") == 0


async def test_undo_leaves_no_file_behind_and_touches_no_other(hub, tmp_path):
    c, pid = await setup(hub)
    kept = (await post(c, ("kept.pdf", PDF), project=pid, title="Stays")).json()["id"]
    gone = (await post(c, ("gone.pdf", PDF), project=pid, title="Taken back")).json()["id"]
    [row] = await files_of(hub, gone)
    assert (await c.post(f"/dashboard/work/tasks/{gone}/undo", headers=HX)).status_code == 200
    assert await files_of(hub, gone) == [] and not list((tmp_path / "attachments").rglob(row["id"]))
    [other] = await files_of(hub, kept)
    assert (await c.get(f"/dashboard/attachments/{other['id']}")).content == PDF


async def test_an_undo_that_is_refused_keeps_the_files(hub):
    c, pid = await setup(hub)
    first = (await post(c, ("brief.pdf", PDF), project=pid, title="Begun")).json()["id"]
    async with hub.db.write() as w:
        await w.execute(
            "UPDATE tasks SET state='working', claimed_at=updated_at WHERE message_id=?", (first,)
        )
    assert (await c.post(f"/dashboard/work/tasks/{first}/undo", headers=HX)).status_code == 409
    assert len(await files_of(hub, first)) == 1


async def test_a_task_that_waited_for_an_owner_keeps_its_files(hub):
    c, pid = await setup(hub)
    async with hub.db.write() as w:
        await w.execute("DELETE FROM goal_assignees WHERE goal_id=?", (pid,))
        await w.execute("UPDATE goals SET team_id=NULL WHERE id=?", (pid,))
    first = (await post(c, ("brief.pdf", PDF), project=pid, title="Waits")).json()["id"]
    assert len(await files_of(hub, first)) == 1
    async with hub.db.write() as w:
        await w.execute("INSERT INTO goal_assignees(goal_id, team_id) VALUES (?, 'real1')", (pid,))
    [new] = await project_tasks.hand_waiting(hub.db, hub.app.state, OWNER, pid)
    [row] = await files_of(hub, new)
    assert row["name"] == "brief.pdf" and row["room_id"] == row["posted_in"]
    assert (await c.get(f"/dashboard/attachments/{row['id']}")).content == PDF


async def test_a_task_posted_again_for_somebody_else_takes_its_files_along(hub):
    c, pid = await setup(hub)
    await hub.make("helper", scopes=["hub:read", "hub:send", "hub:tasks"])
    first = (await post(c, ("brief.pdf", PDF), project=pid, title="Read it")).json()["id"]
    out = await project_tasks.set_task_holder(hub.db, hub.app.state, OWNER, first, "helper")
    assert out["id"] != first
    old, new = await files_of(hub, first), await files_of(hub, out["id"])
    assert [f["name"] for f in old] == [f["name"] for f in new] == ["brief.pdf"]
    assert new[0]["id"] != old[0]["id"] and new[0]["room_id"] == new[0]["posted_in"]
    assert new[0]["room_id"] != old[0]["room_id"]
    down = await c.get(f"/dashboard/attachments/{new[0]['id']}")
    assert down.status_code == 200 and down.content == PDF


async def test_the_task_panel_lists_the_files_and_a_hostile_name_stays_text(hub):
    c, pid = await setup(hub)
    bad = "<img src=x onerror=alert(1)>.txt"
    task = (await post(c, (bad, b"words"), project=pid, title="Read it")).json()["id"]
    [row] = await files_of(hub, task)
    for url in (f"/dashboard/work/loose/{task}", f"/dashboard/work/tasks/{task}"):
        panel = (await c.get(url)).text
        assert f'href="/dashboard/attachments/{row["id"]}"' in panel, url
        assert "<img src=x" not in panel and "&lt;img src=x" in panel
    none = (await post(c, project=pid, title="No files")).json()["id"]
    assert "task-files-list" not in (await c.get(f"/dashboard/work/loose/{none}")).text


async def test_line_breaks_of_a_multipart_form_count_and_are_stored_as_one(hub):
    c, pid = await setup(hub)
    details = "\r\n".join(["x" * 39] * 100)  # 3,999 characters in the box, 4,098 as sent
    r = await post(c, project=pid, title="two\r\nlines", details=details)
    assert r.status_code == 200, r.text
    got = await hub.db.fetchone("SELECT body, data FROM messages WHERE id=?", (r.json()["id"],))
    assert "\r" not in got["body"] and "\\r" not in got["data"]


async def waiting(hub, tmp_path):
    """Files no message has: their names, and how many files lie on the disk."""
    rows = await hub.db.fetchall("SELECT name FROM attachments WHERE message_id IS NULL")
    disk = [p for p in (tmp_path / "attachments").rglob("*") if p.is_file()]
    return [r["name"] for r in rows], len(disk)


async def chat_upload(hub):
    """A file he sent up for a chat and has not sent yet: nobody else's business."""
    from starlette.datastructures import UploadFile

    room = await hub.db.fetchone("SELECT id FROM rooms LIMIT 1")
    up = UploadFile(io.BytesIO(b"for the chat"), filename="chat.txt")
    await attachments.save_upload(hub.db, hub.app.state.settings, OWNER, {"id": room["id"]}, up)


@pytest.mark.parametrize("where", ["team project", "no project"])
async def test_a_post_that_is_refused_leaves_no_file_waiting(hub, tmp_path, monkeypatch, where):
    c, pid = await setup(hub)
    await chat_upload(hub)

    async def refuse(*a, **k):
        raise HubError(429, "slow down")

    monkeypatch.setattr(messages, "_insert", refuse)
    project = pid if where == "team project" else "none"
    for _ in range(12):  # twice the files that fit under the limit of unsent ones
        r = await post(c, ("a.pdf", PDF), ("b.txt", b"two"), project=project, title="Too fast")
        assert r.status_code == 429 and "slow down" in r.text, r.text
    assert await waiting(hub, tmp_path) == (["chat.txt"], 1)
    monkeypatch.undo()


async def test_a_file_refused_while_saving_takes_those_before_it_along(hub, tmp_path, monkeypatch):
    c, pid = await setup(hub)
    monkeypatch.setattr(attachments, "MAX_PENDING", 2)
    await chat_upload(hub)
    r = await post(c, ("a.pdf", PDF), ("b.txt", b"two"), project=pid, title="One too many")
    assert r.status_code == 409 and "unsent attachments" in r.text, r.text
    assert await waiting(hub, tmp_path) == (["chat.txt"], 1)


async def test_a_move_that_is_refused_leaves_no_copy_waiting(hub, tmp_path, monkeypatch):
    c, pid = await setup(hub)
    first = (await post(c, ("brief.pdf", PDF), project=pid, title="Stays")).json()["id"]
    await hub.make("helper")

    async def refuse(*a, **k):
        raise HubError(429, "slow down")

    monkeypatch.setattr(messages, "_insert", refuse)
    with pytest.raises(HubError, match="slow down"):
        await project_tasks.set_task_holder(hub.db, hub.app.state, OWNER, first, "helper")
    assert await waiting(hub, tmp_path) == ([], 1)  # the card's own file is the one on the disk
    assert len(await files_of(hub, first)) == 1


async def test_what_went_out_is_never_dropped(hub, tmp_path):
    c, pid = await setup(hub)
    first = (await post(c, ("brief.pdf", PDF), project=pid, title="Sent")).json()["id"]
    [row] = await files_of(hub, first)
    await attachments.drop_unsent(hub.db, hub.app.state.settings, OWNER, [row["id"]])
    assert (await c.get(f"/dashboard/attachments/{row['id']}")).content == PDF
