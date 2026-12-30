"""What a question brings with it: an agent's text, kept small and plain; its project from the hub's records."""

from __future__ import annotations

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.projects import asks
from hub.projects import service as projects
from hub.rooms.errors import HubError
from hub.teams import ask_owner
from tests.mcp.conftest import open_env, parse
from tests.projects.conftest import AGENT, HIM


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)


async def ask(w) -> str:
    got = await ask_owner.create(w.db, w.state, agent("atlas"), "Ship it?", ["Yes", "No"], "No", 60)
    return got["ask_id"]


def agent(name: str) -> AuthContext:
    return AuthContext(name, "sdk_worker", "local", "permanent", None, sc.ALL_SCOPES, "t")


async def of(w, ask_id: str) -> str | None:
    project = await asks.project_of(w.db, ask_id)
    return project.id if project else None


async def test_details_are_cleaned_capped_and_kept_once(w, on):
    one = await ask(w)
    assert await asks.details(w.db, one) == asks.AskDetails(by="atlas")
    await asks.save(
        w.db,
        one,
        points=["It\u202e costs 4 USD", ""],
        effects=["goes out", "waits"],
        otherwise="nothing is sent",
        links=["https://example.test/a?b=1", "/dashboard/work"],
    )
    got = await asks.details(w.db, one)
    assert got.points == ("It costs 4 USD",) and got.effects == ("goes out", "waits")
    assert got.kind == "decide" and got.by == "atlas" and len(got.links) == 2
    await asks.save(w.db, one, points=["changed"])
    assert (await asks.details(w.db, one)).points == ("It costs 4 USD",)
    for bad in (
        {"points": ["x"] * 7},
        {"points": ["x" * 201]},
        {"points": "text"},
        {"effects": ["only one"]},
        {"effects": ["x" * 141, "y"]},
        {"kind": "approve"},
        {"links": ["http://example.test"]},
        {"links": ["javascript:alert(1)"]},
        {"links": ["//evil.test/x"]},
        {"links": ["/dashboard/../admin"]},
        {"links": ["/dashboard/%2e%2e/admin"]},
        {"links": ["https://me@evil.test"]},
        {"links": ["https://a.test/\u202e"]},
        {"links": ["https://a.test:x/"]},
    ):
        with pytest.raises(HubError):
            asks.check(["Yes", "No"], **bad)
    with pytest.raises(HubError):
        await asks.save(w.db, "no-such")


async def test_the_project_comes_from_the_hubs_records(w, on):
    one = await ask(w)
    assert await asks.project_of(w.db, one) is None
    first = await w.create(owners=[AGENT])
    assert await of(w, one) == first
    second = await w.create("Second", owners=[AGENT])
    assert await asks.project_of(w.db, one) is None  # two: it is not guessed
    await projects.add_task(w.db, w.state, HIM, second, "Do it")
    [task] = await projects.tasks(w.db, second)
    async with w.db.write() as c:
        await c.execute(
            "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at, until_kind, until_id)"
            " VALUES ('b1',?,'owner','ayman','x','atlas','2027','ask',?)",
            (task.id, one),
        )
    assert await of(w, one) == second
    [m] = await projects.crew(w.db, await w.get(second))
    assert m.waiting


async def test_a_free_answer_is_his_message_and_the_question_stays_open(w, on):
    one = await ask(w)
    with pytest.raises(HubError) as e:
        await asks.reply(w.db, w.state, agent("atlas"), one, "yes")
    assert e.value.status_code == 403
    await asks.reply(w.db, w.state, HIM, one, "Only after\u202e lunch")
    [m] = [x for x in await w.inbox(w.atlas) if "after" in x["content"]]
    assert (
        m["trust"] == "owner_verified"
        and one in m["content"]
        and "Only after lunch" in m["content"]
    )
    row = await w.db.fetchone("SELECT answered_at FROM owner_asks WHERE id=?", (one,))
    assert row["answered_at"] is None
    await ask_owner.answer(w.db, w.state, HIM, one, 0)
    for text, ask_id in (("again", one), ("x", "no-such"), ("", one)):
        with pytest.raises(HubError):
            await asks.reply(w.db, w.state, HIM, ask_id, text)


async def test_the_tool_stores_what_it_brings_and_refuses_before_asking(tmp_path, on):
    async with open_env(tmp_path) as env:
        await env.agent("atlas")
        base = {
            "question": "Ship?",
            "options": ["Yes", "No"],
            "default": "No",
            "deadline_minutes": 5,
        }
        db = env.app.state.db
        async with db.write() as c:
            await c.execute(
                "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at)"
                " VALUES ('ayman','human','permanent','owner','2027')"
            )
        async with env.session("atlas") as s:
            res = await s.call_tool("ask_owner", base | {"links": ["http://no.test"]})
            assert res.is_error
            assert not await db.fetchall("SELECT 1 FROM owner_asks")
            plain = parse(await s.call_tool("ask_owner", base))
            full = parse(await s.call_tool("ask_owner", base | {"points": ["One"], "kind": "do"}))
        assert not await db.fetchone("SELECT 1 FROM ask_details WHERE ask_id=?", (plain["ask_id"],))
        got = await asks.details(db, full["ask_id"])
        assert (got.points, got.kind) == (("One",), "do")
