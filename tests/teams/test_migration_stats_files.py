# pyright: reportOptionalSubscript=false
"""Migration 017 on data from migration 016, stats queries, the file store, events (TASK-150)."""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta

from hub.db import migrate as mg
from hub.db.conn import Database
from hub.db.util import now
from tests.teams.conftest import make_team


async def test_017_keeps_existing_goals_and_tasks(tmp_path, monkeypatch):
    old = tmp_path / "old_migrations"
    old.mkdir()
    for p in mg.MIGRATIONS_DIR.glob("*.sql"):
        if int(p.name[:3]) <= 16:
            shutil.copy(p, old / p.name)
    monkeypatch.setattr(mg, "MIGRATIONS_DIR", old)
    db = await Database.open(str(tmp_path / "prod.db"))
    assert await mg.migrate(db) == list(range(1, 17))
    await mg.seed(db)
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, created_at) VALUES ('a','claude_code','permanent','local','[]',?)",
            (ts,),
        )
        await c.execute(
            "INSERT INTO goals(id, title, status, target_date, brain_refs, created_at, updated_at) VALUES ('g1','Old goal','active','2026-12-01','[]',?,?)",
            (ts, ts),
        )
        for i, st in enumerate(
            ("submitted", "working", "input_required", "completed", "failed", "canceled")
        ):
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'room-general', 'a', 'task', 'b', ?)",
                (f"m{i}", ts),
            )
            await c.execute(
                "INSERT INTO tasks(message_id, state, assignee_id, updated_at, goal_id) VALUES (?,?,?,?,?)",
                (f"m{i}", st, "a" if st != "submitted" else None, ts, "g1" if i % 2 else None),
            )
    before = [
        dict(r)
        for r in await db.fetchall(
            "SELECT message_id, state, assignee_id, claimed_at, updated_at, result_ref, goal_id FROM tasks ORDER BY message_id"
        )
    ]
    monkeypatch.undo()
    assert (await mg.migrate(db))[0] == 17  # later migrations (018+) may follow
    after = [
        dict(r)
        for r in await db.fetchall(
            "SELECT message_id, state, assignee_id, claimed_at, updated_at, result_ref, goal_id FROM tasks ORDER BY message_id"
        )
    ]
    assert after == before  # every task survived with every field
    t = await db.fetchone("SELECT team_id, priority, title FROM tasks WHERE message_id='m0'")
    assert t["team_id"] is None and t["priority"] == "normal"  # Unfiled
    g = await db.fetchone("SELECT due_at, team_id, rank FROM goals WHERE id='g1'")
    assert g["due_at"] == "2026-12-01" and g["team_id"] is None
    await db.conn.execute(
        "UPDATE tasks SET state='review' WHERE message_id='m1'"
    )  # the new state is legal
    await db.conn.commit()
    assert [tuple(r) for r in await db.fetchall("PRAGMA foreign_key_check")] == []
    assert await mg.migrate(db) == []
    await db.close()


async def _done(hub, tid, k, *, done_at, claimed_at, due=None, goal=None):
    mid = f"s{k}"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'room-general', 'ayman', 'task', 'b', ?)",
            (mid, claimed_at),
        )
        await c.execute(
            "INSERT INTO tasks(message_id, state, team_id, title, claimed_at, updated_at, due_at, goal_id) VALUES (?, 'completed', ?, 't', ?, ?, ?, ?)",
            (mid, tid, claimed_at, done_at, due, goal),
        )


def iso(d):
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def test_stats(hub):
    t = await make_team(hub)
    base = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)  # a Wednesday: the week started Mon 23 Nov
    for k, (done_days_ago, took_days, due_offset) in enumerate(
        [(1, 2, +1), (3, 1, -1), (10, 4, None), (40, 1, None), (20, 2, +5)]
    ):
        done = base - timedelta(days=done_days_ago)
        await _done(
            hub,
            "kg2",
            k,
            done_at=iso(done),
            claimed_at=iso(done - timedelta(days=took_days)),
            due=iso(done + timedelta(days=due_offset)) if due_offset is not None else None,
        )
    # one open overdue task, one overdue directive
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('open1','room-general','ayman','task','b',?)",
            (iso(base),),
        )
        await c.execute(
            "INSERT INTO tasks(message_id, state, team_id, updated_at, due_at) VALUES ('open1','working','kg2',?,?)",
            (iso(base), iso(base - timedelta(days=1))),
        )
    await t.call(
        "owner",
        "POST",
        "/v1/directives",
        json={
            "title": "Late one",
            "definition_of_done": "x",
            "due_at": iso(base - timedelta(days=2)),
            "assign": {"team_id": "kg2"},
        },
    )
    from hub.teams import stats
    from tests.teams.test_teams import _ctx

    s = await stats.team_stats(hub.db, await _ctx(hub, "ayman"), "kg2", now=base)
    assert s["finished_4w"] == 4  # the 40-day-old one is outside the window
    assert s["on_time"] == {
        "n": 2,
        "m": 3,
    }  # 3 had a due date: done 1 day early, 1 day late, 5 days early
    assert s["late"] == 2 and s["health"] == "late"
    assert s["avg_days_to_finish"] == 2.25  # (2+1+4+2)/4
    assert (
        len(s["finished_series"]) == 8 and sum(s["finished_series"]) == 5
    )  # 8 weeks = 56 days, so the 40-day-old completion is in the series
    assert (
        s["finished_series"][-1] == 1
    )  # this week starts Mon 23 Nov: only the completion on the 24th (the 22nd is last week)
    assert s["capacity"] == {"busy": 0, "total": 3, "open_tasks": 1, "limit": 3}
    # an empty team: zeros, no division by zero
    await t.call(
        "owner",
        "POST",
        "/v1/teams",
        json={
            "id": "emp",
            "name": "Empty",
            "host": "mini",
            "members": [{"key": "l", "role_title": "L", "role_key": "lead", "model": "opus"}],
        },
    )
    e = await stats.team_stats(hub.db, await _ctx(hub, "ayman"), "emp", now=base)
    assert (
        e["on_time"] == {"n": 0, "m": 0}
        and e["avg_days_to_finish"] is None
        and e["finished_series"] == [0] * 8
        and e["health"] == "on_track"
    )
    r = await t.call("owner", "GET", "/v1/team-cards")
    assert {c["team"]["id"] for c in r.json()["cards"]} == {"kg2", "emp"}
    assert (await t.call("outsider", "GET", "/v1/teams/kg2/stats")).status_code == 404
    assert (await t.call("e1", "GET", "/v1/teams/kg2/stats")).status_code == 200


def png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def test_files_caps_types_dedup_quota_and_download(hub):
    t = await make_team(hub)

    def up(who, name, data, ct="application/octet-stream"):
        return t.call(who, "POST", "/v1/teams/kg2/files", files={"file": (name, data, ct)})

    r = await up("e1", "notes.md", b"# hello")
    assert r.status_code == 201
    f = r.json()
    assert (
        f["name"] == "notes.md"
        and f["size"] == 7
        and f["mime"] == "text/markdown"
        and len(f["sha256"]) == 64
    )
    again = await up("e2", "other-name.md", b"# hello")
    assert again.status_code == 200 and again.json()["id"] == f["id"]  # same bytes: deduped
    assert (await up("e1", "pic.png", png())).status_code == 201
    # type allowlist and sniffing
    assert (await up("e1", "run.sh", b"echo hi")).status_code == 415
    assert (
        await up("e1", "evil.png", b"<html><script>alert(1)</script>")
    ).status_code == 415  # extension lies
    assert (await up("e1", "bin.md", b"\x00\x01\x02")).status_code == 415
    assert (await up("e1", "x.md", b"\xff\xfe\xfa")).status_code == 415
    assert (await up("e1", "empty.md", b"")).status_code == 422
    assert (await up("e1", "../../etc/passwd.md", b"x")).json()[
        "name"
    ] == "passwd.md"  # never a path
    # caps
    assert (await up("e1", "big.txt", b"a" * (10 * 1024 * 1024 + 1))).status_code == 413
    for i in range(4):
        assert (
            await up("e1", f"f{i}.txt", bytes([65 + i]) * (10 * 1024 * 1024))
        ).status_code == 201
    over = await up("e1", "last.txt", b"z" * (10 * 1024 * 1024))
    assert (
        over.status_code == 409 and "quota" in over.text
    )  # 5th 10 MB file passes 50 MB with the earlier ones
    lst = (await t.call("e1", "GET", "/v1/teams/kg2/files")).json()
    assert (
        lst["quota_bytes"] == 50 * 1024 * 1024
        and lst["used_bytes"] > 40 * 1024 * 1024
        and len(lst["files"]) == 7
    )
    # permissions: outsiders cannot list/upload/download
    assert (await up("outsider", "a.md", b"x")).status_code == 404
    assert (await t.call("outsider", "GET", "/v1/teams/kg2/files")).status_code == 404
    assert (await t.call("outsider", "GET", f"/v1/teams/kg2/files/{f['id']}")).status_code == 404
    assert (await hub.client.get(f"/v1/teams/kg2/files/{f['id']}")).status_code == 401
    # download: attachment + nosniff, exact bytes
    d = await t.call("e2", "GET", f"/v1/teams/kg2/files/{f['id']}")
    assert d.status_code == 200 and d.content == b"# hello"
    assert (
        d.headers["content-disposition"].startswith("attachment")
        and d.headers["x-content-type-options"] == "nosniff"
    )
    # delete: uploader or manager only
    assert (await t.call("e2", "DELETE", f"/v1/teams/kg2/files/{f['id']}")).status_code == 403
    assert (await t.call("e1", "DELETE", f"/v1/teams/kg2/files/{f['id']}")).status_code == 204
    assert (await t.call("e1", "GET", f"/v1/teams/kg2/files/{f['id']}")).status_code == 404


async def test_files_are_not_served_by_the_public_app(hub):
    from hub.config import Settings
    from hub.public.app import create_public_app  # noqa: F401

    t = await make_team(hub)
    f = (
        await t.call(
            "e1", "POST", "/v1/teams/kg2/files", files={"file": ("a.md", b"x", "text/plain")}
        )
    ).json()
    app = hub.app
    assert any("/v1/teams/{team}/files" in p for p in app.openapi()["paths"])  # on the private app
    from hub.mcp import McpHub

    pub = getattr(app.state, "public_app", None) or create_public_app(
        app,
        Settings(
            db_path=":memory:", public_enabled=True, public_base_url="https://hub.example.test"
        ),
        McpHub([]),
    )
    ppaths = (
        list(getattr(pub, "openapi")()["paths"])  # noqa: B009
        if hasattr(pub, "openapi")
        else [getattr(r, "path", "") for r in pub.routes]
    )
    assert not any("team" in p or "directive" in p or "provision" in p for p in ppaths), ppaths
    for url in ("/v1/teams", f"/v1/teams/kg2/files/{f['id']}", "/v1/directives", "/v1/needs-you"):
        import httpx

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=pub), base_url="http://pub"
        ) as c:
            assert (await c.get(url, headers=hub.h(t.tok["owner"]))).status_code in (401, 404), url
    _ = f


async def test_events_reach_the_owner_stream_and_bus(hub):
    from hub.teams.common import BUS

    t = await make_team(hub)
    sub = hub.app.state.notifier  # owner subscription = what /v1/stream hands out
    from hub.delivery.notify import Subscription

    s = Subscription("ayman", "owner", 100)
    sub._subs["ayman"].add(s)
    q = BUS.open()
    k = (
        await t.call(
            "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "x", "assignee": "kg2-engineer-1"}
        )
    ).json()["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "q"},
    )
    await t.call("owner", "POST", f"/v1/tasks/{k}/unblock")
    await asyncio.sleep(0.05)
    seen = []
    while not s.queue.empty():
        seen.append(s.queue.get_nowait())
    types = [e[0] for e in seen]
    for want in ("task.stage", "task.blocked", "task.unblocked"):
        assert want in types, types
    stage = [e[1] for e in seen if e[0] == "task.stage"]
    assert [x["stage"] for x in stage] == ["backlog", "in_progress", "blocked", "in_progress"]
    assert all(
        set(e[1])
        <= {
            "task_id",
            "team_id",
            "stage",
            "from_stage",
            "assignee_id",
            "on_kind",
            "on_id",
            "room_id",
            "seq",
            "message_id",
            "state",
        }
        for e in seen
        if e[0].startswith("task.")
    )  # ids only, no content
    got = []
    while not q.empty():
        got.append(q.get_nowait()[0])
    assert "task.blocked" in got
    BUS.close(q)
