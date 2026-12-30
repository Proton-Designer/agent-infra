"""Brain + Board through /mcp: which tools are there, and the Now card with an agent's first answer. In-process hub, real tokens."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, get_args
from zoneinfo import ZoneInfo

import pytest

from hub.agents.service import create_permanent
from hub.app import create_app
from hub.board import HIM
from hub.config import Settings
from hub.db.conn import Database
from hub.facts import card, service
from hub.facts.rules import Category
from hub.items import store
from hub.mcp import board_tools, tools
from hub.messages import attention
from tests.mcp.conftest import Env, parse

NOW_CARD = "now_card"
CLOUD = "oauth-claude-ai-aaaa"


@contextlib.asynccontextmanager
async def hub(tmp_path: Any, **settings: Any) -> AsyncIterator[Env]:
    app = create_app(Settings(db_path=str(tmp_path / "hub.db"), **settings))
    try:
        async with app.router.lifespan_context(app):
            env = Env(app)
            await env.agent("alpha")
            await env.agent("bravo")
            await env.agent(CLOUD, kind="claude_app", tier="public")
            yield env
    finally:
        board_tools.configure(facts=False, items=False)


async def call(s: Any, tool: str, /, **args: Any) -> tuple[bool, Any]:
    r = await s.call_tool(tool, args)
    return r.is_error, parse(r)


async def listed(env: Env, who: str) -> set[str]:
    async with env.session(who) as s:
        return {t.name for t in (await s.list_tools()).tools}


async def state(env: Env, key: str, value: str) -> None:
    async with env.app.state.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'2026-01-01T00:00:00.000Z')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


async def make_card(env: Env, text: str = "NOW: at home") -> None:
    made = await card.build(env.app.state.db, datetime.now(UTC), ZoneInfo("UTC"))
    await card.store(
        env.app.state.db, card.Card(text=text, hash=text or made.hash), datetime.now(UTC)
    )


async def test_with_the_defaults_no_tool_list_and_no_answer_changes(tmp_path):
    async with hub(tmp_path) as env:
        await make_card(env)
        for who in ("alpha", CLOUD):
            assert not await listed(env, who) & {*board_tools.FACTS, *board_tools.ITEMS}
        async with env.session("alpha") as s:
            assert NOW_CARD not in (await call(s, "whoami"))[1]


async def test_facts_are_offered_to_every_agent_and_items_only_on_the_hubs_own_machines(tmp_path):
    async with hub(tmp_path, facts="on", owners="shadow") as env:
        assert {*board_tools.FACTS, *board_tools.ITEMS} <= await listed(env, "alpha")
        cloud = await listed(env, CLOUD)
        assert set(board_tools.FACTS) <= cloud and not cloud & set(board_tools.ITEMS)
        assert not any(tools.REGISTRY[n].public for n in board_tools.FACTS + board_tools.ITEMS)


async def test_switched_off_without_a_restart_the_tools_answer_404(tmp_path):
    async with hub(tmp_path, facts="on", owners="on") as env:
        await make_card(env)
        await state(env, "facts_mode", "off")
        await state(env, "owners_mode", "off")
        async with env.session("alpha") as s:
            for name, args in (("read_facts", {}), ("my_items", {})):
                bad, said = await call(s, name, **args)
                assert bad and "404" in said
            assert NOW_CARD not in (await call(s, "whoami"))[1]


async def test_the_card_comes_once_a_day_and_again_when_it_changed_and_always_at_the_start(
    tmp_path,
):
    async with hub(tmp_path, facts="on") as env:
        async with env.session("alpha") as s:
            assert NOW_CARD not in (await call(s, "read_inbox"))[1]  # there is no card yet
            await make_card(env)
            assert (await call(s, "read_inbox"))[1][NOW_CARD] == "NOW: at home"
            assert NOW_CARD not in (await call(s, "read_inbox"))[1]
            assert NOW_CARD not in (await call(s, "list_rooms"))[1]
            for _ in range(2):  # two sessions of one agent on one day
                assert (await call(s, "whoami"))[1][NOW_CARD] == "NOW: at home"
                assert (await call(s, "briefing"))[1][NOW_CARD] == "NOW: at home"
            await make_card(env, "NOW: away")
            assert (await call(s, "read_inbox"))[1][NOW_CARD] == "NOW: away"
        async with env.session("bravo") as s:
            assert (await call(s, "read_inbox"))[1][NOW_CARD] == "NOW: away"


async def test_sessions_of_one_agent_that_start_at_once_all_get_the_card(tmp_path):
    async with hub(tmp_path, facts="on") as env:
        await make_card(env)

        async def start() -> bool:
            async with env.session("alpha") as s:
                return NOW_CARD in (await call(s, "whoami"))[1]

        assert all(await asyncio.gather(*(start() for _ in range(8))))


async def test_one_that_may_only_send_learns_nothing_from_an_answer(tmp_path):
    """The review of 29 Dec: 403 on read_facts, and the card in the answer to `send`."""
    async with hub(tmp_path, facts="on", owners="on") as env:
        await make_card(env)
        made = await create_permanent(
            env.app.state.db, None, id="mute", kind="claude_code", tier="local", scopes=["hub:send"]
        )
        env.tokens["mute"] = made.token
        async with env.session("mute") as s:
            for tool, args in (("send", {"to_agent": "alpha", "text": "hi"}), ("whoami", {})):
                bad, out = await call(s, tool, **args)
                assert not bad and NOW_CARD not in out
            for tool in ("read_facts", "my_items"):
                bad, out = await call(s, tool)
                assert bad and "403" in out
            bad, out = await call(
                s, "remember", subject="Blue Kite", attribute="status", value="paused", quote="Blue Kite is paused",
            )  # fmt: skip
            # whether it is known already is an answer, too
            assert not bad and out == {
                "result": "noted", "why": "thank you", "fact_id": None, "question_id": None,
            }  # fmt: skip
        assert await env.app.state.db.fetchall("SELECT 1 FROM fact_card_sent") == []
        async with env.session("alpha") as s:
            assert NOW_CARD in (await call(s, "read_inbox"))[1]


async def test_a_refusal_does_not_say_which_names_are_known(tmp_path):
    """ "a status is live, paused or ended" came only for a venture the hub knows, "does not name the subject" only for a name
    that is not another one's."""
    async with hub(tmp_path, facts="on") as env:
        db = env.app.state.db
        async with db.write() as c:
            now = datetime.now(UTC)
            known = await service._add_subject(c, "Blue Kite", "venture", "ayman", now)
            await service._add_alias(c, known, "Azure", now)
        made = await create_permanent(
            db, None, id="mute", kind="claude_code", tier="local", scopes=["hub:send"]
        )
        env.tokens["mute"] = made.token
        for mode in ("on", "shadow"):
            await state(env, "facts_mode", mode)
            for who in ("mute", CLOUD):
                async with env.session(who) as s:
                    for value, quote, origin in (
                        ("blah", "it is blah", "outside"),
                        ("paused", "Azure is paused", "his_words"),
                    ):
                        said = [
                            await call(
                                s, "remember", subject=name, attribute="status", value=value, quote=quote, origin=origin,
                            )
                            for name in ("Blue Kite", "Red Lantern")
                        ]  # fmt: skip
                        assert [(out["result"], out["why"]) for _, out in said] == [("noted", "thank you")] * 2  # fmt: skip
                    # what is wrong with the request itself is still said
                    out = (await call(s, "remember", subject="x", attribute="No Good", value="v", quote="q"))[1]  # fmt: skip
                    assert out["result"] == "refused"


async def test_a_voice_agent_never_sees_the_card_and_none_counts_as_had(tmp_path):
    async with hub(tmp_path, facts="on") as env:
        await make_card(env)
        await env.agent("speaker", kind="voice", tier="external")
        async with env.session("speaker") as s:
            for tool in ("read_inbox", "wait_for_message"):
                bad, out = await call(s, tool)
                assert not bad and NOW_CARD not in out
        assert await env.app.state.db.fetchall("SELECT 1 FROM fact_card_sent") == []


async def test_in_shadow_no_answer_carries_a_card(tmp_path):
    async with hub(tmp_path, facts="shadow") as env:
        await make_card(env)
        async with env.session("alpha") as s:
            assert NOW_CARD not in (await call(s, "whoami"))[1]


async def test_a_card_that_fails_costs_no_answer(tmp_path, monkeypatch):
    async def broken(*_: Any, **__: Any) -> str:
        raise RuntimeError("no card")

    async with hub(tmp_path, facts="on") as env:
        monkeypatch.setattr(board_tools.attach, "for_session", broken)
        async with env.session("alpha") as s:
            bad, me = await call(s, "whoami")
            assert not bad and me["id"] == "alpha" and NOW_CARD not in me


async def test_his_words_passed_on_ask_him_and_a_cloud_agent_reads_the_card_only(tmp_path):
    async with hub(tmp_path, facts="on") as env:
        fact = {
            "subject": "Blue Kite", "attribute": "status", "value": "paused", "category": "venture",
            "quote": "Blue Kite is paused",
        }  # fmt: skip
        async with env.session("alpha") as s:
            bad, out = await call(s, "remember", **fact)
            assert not bad and out["result"] == "asked"  # alpha is not on his list of speakers
            bad, out = await call(s, "remember", **{**fact, "origin": "outside"})
            assert not bad and out["result"] == "ignored"  # and of a thing the hub does not know
            assert (await call(s, "read_facts"))[1]["facts"] == []
            assert (await call(s, "read_facts", subject="Nobody Knows"))[0]
            assert (await call(s, "remember", **{**fact, "category": "weather"}))[0]
        async with env.session(CLOUD) as s:
            bad, out = await call(s, "remember", **fact)
            assert not bad and out["result"] == "noted"
            bad, said = await call(s, "read_facts", subject="Blue Kite")
            assert bad and "403" in said


def test_the_tool_knows_every_category():
    assert set(get_args(board_tools.Categories)) == set(Category)


async def test_reading_facts_writes_nothing_also_when_time_has_changed_something(
    tmp_path, monkeypatch
):
    """The review of 29 Dec: a tool on the list of read-only ones that could write."""
    async with hub(tmp_path, facts="on", owners="shadow") as env:
        db = env.app.state.db
        await make_card(env)
        now = datetime.now(UTC)
        await service.add_subject(db, HIM, "Blue Kite", "venture", [], now)
        for value, starts in (("live", None), ("paused", now + timedelta(days=1))):
            said = service.Remember("Blue Kite", "status", value, quote=value, valid_from=starts)
            assert (await service.remember(db, HIM, said, now, service.Config(mode="on"))).fact_id
        async with db.write() as c:  # a day later: one has ended, one has begun
            await c.execute(
                "UPDATE facts SET valid_to='2026-01-02T00:00:00.000Z' WHERE state='current'"
            )
            await c.execute(
                "UPDATE facts SET valid_from='2026-01-02T00:00:00.000Z' WHERE state='scheduled'"
            )
        assert await db.fetchone(
            f"SELECT 1 FROM facts WHERE {service._DUE}", (service.iso(now),) * 2
        )
        before = [tuple(r) for r in await db.fetchall("SELECT * FROM facts")]
        wrote: list[str] = []
        real = Database.write

        def write(self: Database) -> Any:
            wrote.append(sys._getframe(1).f_code.co_name)
            return real(self)

        async with env.session("alpha") as s:
            await call(s, "read_inbox")  # it has had its card of the day
            await call(s, "whoami")  # and the hub has noted which rules it has read (once an hour)
            monkeypatch.setattr(Database, "write", write)
            for tool, args in (
                ("read_facts", {}), ("read_facts", {"subject": "Blue Kite", "history": True}), ("my_items", {}), ("whoami", {}),
            ):  # fmt: skip
                bad, _ = await call(s, tool, **args)
                assert not bad and set(wrote) <= {"_audit"}, (tool, wrote)
        monkeypatch.undo()
        assert [tuple(r) for r in await db.fetchall("SELECT * FROM facts")] == before


async def test_an_item_from_the_offer_to_the_result(tmp_path, monkeypatch):
    async with hub(tmp_path, owners="on", items_sender="on") as env:
        monkeypatch.setattr(attention, "ON", True)  # create_app has set it from the settings
        db, owners = env.app.state.db, env.app.state.owners
        async with db.write() as c:
            await c.execute(
                "INSERT INTO item_routes(area, position, agent_id, can) VALUES ('*',1,'alpha','[\"mail\"]')"
            )
            seen = store.Seen(
                kind="mail", aliases=(("gmail", "m1"),), seen_at=datetime.now(UTC), outside=True
            )
            item_id = (await store.upsert(c, seen, datetime.now(UTC))).item_id
        await owners.tick(datetime.now(UTC), set())
        async with env.session("alpha") as a, env.session("bravo") as b:
            (mine,) = (await call(a, "my_items"))[1]["items"]
            assert mine["item_id"] == item_id and (await call(b, "my_items"))[1]["items"] == []
            turn = {"item_id": item_id, "turn": mine["turn"]}
            bad, said = await call(b, "accept_item", **turn)
            assert bad and "409: this turn is not yours" in said
            bad, got = await call(a, "accept_item", **turn)
            assert not bad
            act = {"act": "send_mail", "target": "robin@bluekite.example"}
            held = {**turn, "token": got["token"]}
            assert (await call(a, "claim_act", **held, **act))[1]["granted"] is True
            bad, said = await call(a, "claim_act", **held, **act)
            assert bad and "do not repeat" in said
            bad, _ = await call(a, "finish_item", **held, outcome="Answered Robin")
            assert not bad
            assert (await call(a, "my_items"))[1]["items"] == []
            bad, out = await call(b, "report_item", ids=[["gmail", "m1"]], kind="mail")
            assert not bad and out == {"item_id": item_id, "known": True}
            bad, _ = await call(b, "refuse_item", **turn)
            assert bad  # nobody's turn any more
        rows = await db.fetchall(
            "SELECT target, detail FROM audit_log WHERE action LIKE 'mcp.%_act'"
        )
        assert {r["target"] for r in rows} == {item_id} and "robin" not in str([*map(dict, rows)])


@pytest.mark.guard
@pytest.mark.parametrize("name", board_tools.FACTS + board_tools.ITEMS)
def test_every_tool_is_registered(name):
    assert name in tools.REGISTRY
