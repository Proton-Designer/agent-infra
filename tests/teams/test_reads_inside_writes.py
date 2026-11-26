"""Paths that read through the Database INSIDE their own write block (reads wait for other writers, never for their own): each
one runs while another task keeps reading, and none may hang. The test records which functions really did read that way."""

from __future__ import annotations

import asyncio
import inspect

from hub.db import conn
from tests.teams.conftest import hub  # noqa: F401
from tests.teams.test_directive_reports import setup

EXPECTED = {"update_directive", "ask", "answer", "decide", "queue", "_sent_before", "_members"}


async def test_every_read_inside_a_write_finishes_beside_a_concurrent_reader(hub, monkeypatch):  # noqa: F811
    t = await setup(hub)
    db = hub.db
    inside: set[str] = set()
    for name in ("fetchone", "fetchall"):
        real = getattr(db, name)

        async def seen(sql, params=(), real=real):
            if db._txn is not None and conn._TXN.get() is db._txn:  # noqa: SLF001  a read within the caller's own write
                inside.add(inspect.stack()[1].function)
            return await real(sql, params)

        monkeypatch.setattr(db, name, seen)

    stop, reads = asyncio.Event(), 0

    async def reader() -> None:
        nonlocal reads
        while not stop.is_set():
            await db.fetchall("SELECT id, status FROM goals")
            await db.fetchone("SELECT COUNT(*) FROM messages")
            reads += 1
            await asyncio.sleep(0)

    async def ok(who: str, method: str, path: str, **kw):
        r = await asyncio.wait_for(
            t.call(who, method, path, **kw), 10
        )  # a read that waited for itself would hang here
        assert r.status_code < 300, (path, r.status_code, r.text)
        return r.json() if r.content else {}

    background = asyncio.create_task(reader())
    d = await ok("owner", "POST", "/v1/directives",
                 json={"title": "ship it", "definition_of_done": "tests pass", "assign": {"team_id": "kg2"}})  # fmt: skip
    did = d["id"]
    d = await ok(
        "owner",
        "PATCH",
        f"/v1/directives/{did}",
        json={"title": "ship it now"},
    )
    q = await ok(
        "lead",
        "POST",
        f"/v1/directives/{did}/questions",
        json={"version": d["version"], "questions": ["which db?"]},
    )
    await ok(
        "owner",
        "POST",
        f"/v1/directives/{did}/questions/{q['question_id']}/answer",
        json={"answer": "sqlite"},
    )
    version = (await ok("owner", "GET", f"/v1/directives/{did}"))["version"]
    report = {
        "version": version,
        "summary": "done",
        "items": [{"criterion": "t", "met": True, "evidence": "12 passed"}],
    }
    got = await ok("lead", "POST", f"/v1/directives/{did}/reports", json=report)
    rid = got.get("report_id") or got.get("id")
    await ok("owner", "POST", f"/v1/directives/{did}/reports/{rid}/decision", json={"accept": True})
    for _ in range(2):  # the second one finds its own earlier send inside the write
        await ok(
            "lead",
            "POST",
            "/v1/dm/kg2-engineer-1/messages",
            json={"body": "once", "client_msg_id": "k1"},
        )
    await asyncio.gather(*(ok("lead", "POST", "/v1/dm/kg2-engineer-2/messages", json={"body": "race", "client_msg_id": "k2"})
                           for _ in range(4)))  # fmt: skip
    await ok("owner", "POST", "/v1/teams/kg2/members",
             json={"key": "e3", "role_title": "Engineer", "role_key": "engineer", "model": "sonnet", "parent_agent_id": "kg2-lead-1"})  # fmt: skip
    await ok("owner", "POST", "/v1/teams/kg2/room/sync")  # reads the members inside its write
    stop.set()
    await asyncio.wait_for(background, 5)
    assert reads > 10
    assert EXPECTED <= inside, f"not exercised: {EXPECTED - inside}; seen: {sorted(inside)}"
