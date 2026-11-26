# ruff: noqa: F811
"""TASK-243: the decision ledger of a task. Only who is on the task (or Ayman) writes it; lines are append-only and capped; the hub
alone writes the `decision` message; joiners get a pointer; shared rooms and the digest never get a line's words. Off by default."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from hub.auth.deps import AuthContext
from hub.db.util import new_id, now
from hub.delivery import admission, digest, handoffs
from hub.messages import reserved
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.teams import ledger
from tests.delivery.conftest import add_message, hub  # noqa: F401


def ctx(agent_id: str, tier: str = "local", kind: str = "sdk_worker") -> AuthContext:
    return AuthContext(
        agent_id=agent_id,
        kind=kind,
        lifecycle="permanent",
        parent_id=None,
        tier=tier,
        scopes=frozenset({"hub:read", "hub:send", "hub:tasks"}),
        token_id="t",
    )


OWNER = ctx("ayman", "owner", "human")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(ledger, "ON", True)


async def people(hub):
    for name in ("boss", "w1", "w2"):
        await hub.make(name)


async def task(hub, assignee="w1", state="working", room="room-general"):
    tid, _ = await add_message(hub, "boss", room=room, body="SECRET-BODY", kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET assignee_id=?, state=?, updated_at=? WHERE message_id=?",
            (assignee, state, now(), tid),
        )
    return tid


def state_of(hub) -> SimpleNamespace:
    return hub.app.state


async def add(hub, who, tid, kind="DECISION", text="use sqlite", **kw):
    return await ledger.add(
        hub.db, state_of(hub), who if not isinstance(who, str) else ctx(who), tid, kind, text, **kw
    )


async def refused(call, status):
    with pytest.raises(HubError) as e:
        await call
    assert e.value.status_code == status, e.value.detail


async def test_only_who_is_on_the_task_writes_for_every_kind_of_sender(hub, on):
    await people(hub)
    tid = await task(hub)
    await add(hub, "w1", tid)
    await add(hub, OWNER, tid, "ASSUMPTION", "one writer")
    for outsider in (
        ctx("w2"),  # in the room, not on the task
        ctx("boss"),  # posted it: still not on it
        ctx("w2", "public", "claude_app"),  # an OAuth cloud agent
        ctx("w2", "public", "chatgpt"),
        ctx("w2", "external", "spectre"),
    ):
        await refused(add(hub, outsider, tid), 403)
    await refused(add(hub, "w1", "no-such-task"), 404)
    assert [x["author"] for x in (await ledger.lines(hub.db, tid))["lines"]] == ["w1", "ayman"]
    async with hub.db.write() as c:  # removed from the room: no longer on it
        await c.execute("DELETE FROM members WHERE agent_id='w1' AND room_id='room-general'")
    await refused(add(hub, "w1", tid), 403)


async def test_lines_are_verbatim_and_superseding_folds_the_old_one(hub, on):
    await people(hub)
    tid = await task(hub)
    breaks = [
        "a" + c + "b" for c in "\n\r\t\x0b\x0c\x1c\x85\u2028\u2029\u200b\u202e\u3164\U000e0041"
    ]
    for bad in ("", "x" * 281, *breaks):
        await refused(add(hub, "w1", tid, text=bad), 422)
    await refused(add(hub, "w1", tid, "MAYBE", "x"), 422)
    await add(hub, "w1", tid, text="y" * 280)
    q = await add(hub, "w1", tid, "open", "which port?  8700 or 8720")
    got = await ledger.read(hub.db, ctx("w2"), tid)
    assert got["open"] == 1 and got["lines"][-1]["text"] == "which port?  8700 or 8720"
    assert got["lines"][-1]["trust"] == "untrusted_peer_content"
    await add(hub, "w1", tid, "RESOLVED", "8700", supersedes=q["id"])
    got = await ledger.read(hub.db, ctx("w1"), tid)
    assert got["open"] == 0 and got["superseded"] == 1
    assert (
        q["id"] not in [x["id"] for x in got["lines"]] and got["lines"][-1]["supersedes"] == q["id"]
    )
    await refused(add(hub, "w1", tid, "RESOLVED", "again", supersedes=q["id"]), 409)
    other = await task(hub)
    await refused(add(hub, "w1", other, "RESOLVED", "x", supersedes=got["lines"][0]["id"]), 404)
    mine = await add(hub, OWNER, tid, text="ship friday")
    await refused(add(hub, "w1", tid, text="ship never", supersedes=mine["id"]), 403)
    owner_line = (await ledger.read(hub.db, ctx("w1"), tid))["lines"][-1]
    assert owner_line["trust"] == "owner_verified"
    rows = await hub.db.fetchall("SELECT * FROM task_ledger WHERE task_id=?", (tid,))
    assert len(rows) == 4  # nothing was deleted
    audit = await hub.db.fetchall("SELECT * FROM audit_log WHERE action='task.ledger'")
    assert audit and "ship friday" not in str([dict(r) for r in audit])


async def test_the_read_is_capped_and_keeps_open_lines(hub, on):
    await people(hub)
    tid = await task(hub)
    async with hub.db.write() as c:
        for i in range(70):
            await c.execute(
                "INSERT INTO task_ledger(id, task_id, line_type, text, author_id, at) VALUES (?,?,?,?,'w1',?)",
                (new_id(), tid, "OPEN" if i == 0 else "DECISION", f"n{i} " + "z" * 20, now()),
            )
    got = await ledger.read(hub.db, ctx("w1"), tid)
    texts = [x["text"] for x in got["lines"]]
    assert len(texts) <= ledger.READ_LINES and got["more"] == 70 - len(texts)
    assert texts[0].startswith("n0 ") and texts[-1].startswith("n69 ")  # the old OPEN one stays
    assert len(json.dumps(got["lines"]).encode()) <= ledger.READ_BYTES + 200
    async with hub.db.write() as c:  # long lines hit the byte cap first
        await c.execute("UPDATE task_ledger SET text=?", ("é" * 280,))
    got = await ledger.read(hub.db, ctx("w1"), tid)
    assert len(got["lines"]) < 20 and got["more"] > 0


async def test_the_hub_writes_the_decision_message_and_an_agent_cannot(hub, on):
    await people(hub)
    token = await hub.make("w3")
    tid = await task(hub, assignee="w3")
    made = await add(hub, "w3", tid, text="use sqlite")
    m = await hub.db.fetchone("SELECT * FROM messages WHERE id=?", (made["message_id"],))
    data = json.loads(m["data"])
    assert m["sender_id"] == "w3" and data["kind"] == "decision" and data["ledger_id"] == made["id"]
    assert "use sqlite" not in m["body"] and tid in m["body"]  # #general is shared: a pointer only
    r = await hub.client.post(
        "/v1/rooms/room-general/messages",
        json={"body": "x", "data": {"kind": "decision"}},
        headers=hub.h(token),
    )
    assert r.status_code == 422
    with pytest.raises(HubError):
        reserved.check_data({"kind": "decision"})


async def test_the_assignee_gets_a_ledger_message_header_only(hub, on, monkeypatch):
    monkeypatch.setattr(admission, "ON", True)
    await people(hub)
    tid = await task(hub)
    made = await add(hub, "w1", tid)
    await add(hub, OWNER, tid, text="owner says")
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET notify='mentions' WHERE agent_id IN ('w1','w2')")
    sql = (
        "SELECT m.id FROM messages m JOIN rooms r ON r.id=m.room_id JOIN members mem ON mem.room_id=m.room_id"
        f" AND mem.agent_id=:me WHERE json_extract(m.data,'$.task_id')=:t AND {admission.ADMIT_SQL}"
    )
    seen = await hub.db.fetchall(sql, {"me": "w1", "t": tid})
    assert made["message_id"] in [r["id"] for r in seen]
    others = await hub.db.fetchall(sql, {"me": "w2", "t": tid})
    assert made["message_id"] not in [r["id"] for r in others]  # not on the task, not following


async def test_joiners_get_a_pointer_and_the_digest_only_counts(hub, on, monkeypatch):
    monkeypatch.setattr(handoffs, "ON", True)
    await people(hub)
    tid = await task(hub, state="submitted")
    assert await ledger.for_task(hub.db, tid) is None
    await add(hub, "w1", tid, "OPEN", "SECRET-LINE")
    from hub.delivery import tasks
    from hub.limits import get_limits

    claimed = await tasks.claim_task(
        hub.db, ctx("w1"), tid, get_limits(state_of(hub)), state_of(hub).notifier
    )
    assert claimed["ledger"] == "ledger: 1 lines (ledger_read)"
    brief = await handoffs.brief(hub.db, "w1")
    assert "ledger: 1 lines (ledger_read)" in brief["text"] and "SECRET-LINE" not in brief["text"]
    out = await digest.build(hub.db)
    assert "OPEN ledger lines 1" in out["text"] and "SECRET-LINE" not in str(out)


async def test_off_by_default(hub):
    await people(hub)
    tid = await task(hub)
    await refused(add(hub, "w1", tid), 404)
    await refused(ledger.read(hub.db, ctx("w1"), tid), 404)
    assert await ledger.counts(hub.db, [tid]) == {} and await ledger.shown(hub.db, tid) is None
    token = await hub.make("w3")
    got = (await hub.client.get("/v1/agents/me/ledger-check", headers=hub.h(token))).json()
    assert got == {"enabled": False, "tasks": []}


async def test_the_check_names_only_my_finished_tasks_with_open_lines(hub, on):
    await people(hub)
    token = await hub.make("w3")
    mine = await task(hub, assignee="w3", state="review")
    working = await task(hub, assignee="w3")
    clean_one = await task(hub, assignee="w3", state="completed")
    for tid, kind in ((mine, "OPEN"), (working, "OPEN"), (clean_one, "DECISION")):
        await add(hub, "w3", tid, kind, "SECRET-LINE")
    r = await hub.client.get("/v1/agents/me/ledger-check", headers=hub.h(token))
    assert [(t["task_id"], t["open"]) for t in r.json()["tasks"]] == [(mine, 1)]
    assert "SECRET-LINE" not in r.text


def test_the_tools_are_listed_only_with_the_flag_and_are_never_public(monkeypatch):
    from hub.mcp import hub as mcp_hub
    from hub.mcp import tools

    def names() -> set[str]:
        return {t.name for t in mcp_hub._build(False)._tool_manager.list_tools()}  # noqa: SLF001

    assert not {"ledger_add", "ledger_read"} & names()
    monkeypatch.setattr(ledger, "ON", True)
    assert {"ledger_add", "ledger_read"} <= names()
    assert not tools.REGISTRY["ledger_add"].public and not tools.REGISTRY["ledger_read"].public


async def messages_on(hub, tid):
    return await hub.db.fetchall(
        "SELECT id FROM messages WHERE json_extract(data,'$.kind')='decision' AND json_extract(data,'$.task_id')=?",
        (tid,),
    )


async def test_a_refused_supersede_or_message_leaves_nothing_behind(hub, on, monkeypatch):
    await people(hub)
    tid = await task(hub)
    q = await add(hub, "w1", tid, "OPEN", "which port?")
    got = await asyncio.gather(
        *(add(hub, "w1", tid, "RESOLVED", f"870{i}", supersedes=q["id"]) for i in range(3)),
        return_exceptions=True,
    )
    assert [x.status_code for x in got if isinstance(x, HubError)] == [409, 409]
    assert len(await messages_on(hub, tid)) == 2  # the OPEN and the one RESOLVED that was stored

    before = await ledger.lines(hub.db, tid)
    top = before["lines"][-1]["id"]

    async def refuse(*a, **kw):
        raise HubError(429, "slow down")

    monkeypatch.setattr(messages, "send_message", refuse)
    await refused(add(hub, "w1", tid, "RESOLVED", "no, 8720", supersedes=top), 429)
    assert await ledger.lines(hub.db, tid) == before
    rows = await hub.db.fetchall("SELECT superseded_by FROM task_ledger WHERE id=?", (top,))
    assert rows[0]["superseded_by"] is None


async def test_urdu_joiners_and_emoji_are_kept_and_a_stray_joiner_is_refused(hub, on):
    await people(hub)
    tid = await task(hub)
    ok = (
        "\u0645\u06cc\u200c\u0631\u0648\u0645",
        "ship it \U0001f468\u200d\U0001f469\u200d\U0001f467",
    )
    for text in ok:
        await add(hub, "w1", tid, text=text)
    assert [x["text"] for x in (await ledger.lines(hub.db, tid))["lines"]] == list(ok)
    for bad in ("pay\u200dment", "pay\u200cment", "a\u200fb"):
        await refused(add(hub, "w1", tid, text=bad), 422)
