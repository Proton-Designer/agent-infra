"""Turns: who is asked, what an owner may do, and what happens when it does not answer."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from datetime import timedelta
from typing import Any

import pytest

from hub.items import store
from hub.items.sender import Config, Sender
from hub.owners.service import NO_OWNER, Route, normalized, short
from hub.rooms.errors import HubError, RateLimited
from hub.trust import service as trust
from tests.owners.conftest import AGENTS, MIN, OWNER, WORD, ctx, local


def detail(e: HubError) -> dict[str, Any]:
    assert isinstance(e.detail, dict)
    return e.detail


async def refused(coro: Awaitable[Any], code: str) -> str:
    with pytest.raises(HubError) as e:
        await coro
    assert detail(e.value)["code"] == code
    return detail(e.value)["message"]


# ---- agents that do not answer
async def test_first_owner_dead_and_unknown_one_result_and_one_outage_alert(desk):
    began = desk.now
    item = await desk.item(severity="critical")
    assert (await desk.live(item))[0] == "alpha"
    await desk.run(5)  # alpha never answers
    who, turn, token = await desk.accept(item)
    assert who.agent_id == "bravo"
    await desk.run(3)
    await desk.owners.finish(who, item, turn, token, "Answered the client", desk.now)
    await desk.tick()
    assert desk.now - began <= 8 * MIN
    assert [t for t in desk.told() if "Answered the client" in t] == desk.told()
    assert len(desk.told()) == 1
    async with desk.w.db.write() as c:  # he saw it
        await c.execute("UPDATE item_outbox SET ack='got_it' WHERE state='sent'")
    await desk.run(60)
    assert len(desk.told()) == 2 and "alpha does not answer" in desk.told()[1]
    # another item while it is still out: straight to the next, and no second alert
    other = await desk.item("g2")
    assert (await desk.live(other))[0] == "bravo"
    await desk.accept(other)
    await desk.run(20)
    assert sum("does not answer" in t for t in desk.told()) == 1


async def test_dead_and_known_goes_straight_to_the_next(desk):
    async with desk.w.db.write() as c:
        await c.execute("UPDATE agents SET revoked_at='2026-01-02T00:00:00.000Z' WHERE id='alpha'")
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('unread_alarm', ?, 'x')",
            (json.dumps({"bravo": {"since": "x", "n": 1, "seen": {}, "alerted": True}}),),
        )
    item = await desk.item()
    assert [(t["agent_id"], t["result"]) for t in await desk.turns(item)] == [
        ("alpha", "skipped_down"),
        ("bravo", "skipped_down"),
        ("charlie", None),
    ]
    assert not await desk.said_to("alpha") and not await desk.said_to("bravo")


async def test_a_paused_team_is_not_asked(desk):
    async with desk.w.db.write() as c:
        at = "2026-01-01T00:00:00.000Z"
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('kite','Kite','h','paused',?,?)",
            (at, at),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('kite','alpha','a','m',?)",
            (at,),
        )
    assert (await desk.live(await desk.item()))[0] == "bravo"


async def test_both_dead_digest_and_one_alert_per_agent(desk):
    item = await desk.item()
    await desk.run(12)
    assert (await desk.board(item))["state"] == "closed"
    assert (await desk.board(item))["outcome"] == NO_OWNER
    assert [t["agent_id"] for t in await desk.turns(item)] == ["alpha", "bravo"]
    await desk.run(9 * 60)  # past 18:00
    alerts = [t for t in desk.told() if "does not answer" in t]
    assert len(alerts) == 2 and alerts[0] != alerts[1]
    digest = [t for t in desk.told() if t.startswith("Digest")]
    assert len(digest) == 1 and "No agent could take this" in digest[0] and short(item) in digest[0]
    assert len(desk.told()) == 3


async def test_critical_with_nobody_left_is_told_at_once(desk):
    desk.now = local(3)  # in his quiet hours
    await desk.item(severity="critical")
    await desk.run(10.5)
    assert [t for t in desk.told() if "No agent could take this" in t]


async def test_an_outage_he_already_heard_of_is_not_told_again(desk):
    await desk.item()
    await desk.run(6)
    async with desk.w.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('unread_alarm', ?, 'x')",
            (json.dumps({"alpha": {"since": "x", "n": 1, "seen": {}, "alerted": True}}),),
        )
    await desk.run(20)
    assert [t for t in desk.told() if "does not answer" in t] == [
        t for t in desk.told() if "bravo does not answer" in t
    ]
    row = await desk.w.db.fetchone("SELECT alerted_at FROM item_outages WHERE agent_id='alpha'")
    assert row["alerted_at"]


async def test_an_agent_that_is_seen_again_is_asked_again(desk):
    await desk.item()
    await desk.run(6)
    await desk.beat("alpha")
    await desk.run(30)
    assert not [t for t in desk.told() if "alpha does not answer" in t]
    assert (await desk.live(await desk.item("g2")))[0] == "alpha"


async def test_cannot_do_it_is_skipped_before_it_is_asked(desk):
    await desk.owners.set_routes(
        ctx(OWNER),
        "*",
        [Route("alpha", frozenset({"mail"})), Route("bravo", frozenset({"mail", "calendar"}))],
    )
    item = await desk.item(needs={"calendar"})
    assert [(t["agent_id"], t["result"]) for t in await desk.turns(item)] == [
        ("alpha", "skipped_cannot"),
        ("bravo", None),
    ]
    assert not await desk.said_to("alpha")


async def test_i_cannot_goes_straight_to_the_next_and_only_twice(desk):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    await refused(desk.owners.refuse(who, item, turn, desk.now), "stale_turn")  # not its session
    await desk.owners.refuse(who, item, turn, desk.now, token)
    second, turn = await desk.live(item)
    assert second == "bravo"
    await desk.owners.refuse(ctx(second), item, turn, desk.now)
    assert (await desk.board(item))["outcome"] == NO_OWNER  # charlie is never asked
    assert not await desk.said_to("charlie")


# ---- one owner, one claim
async def test_two_sessions_accept_one_gets_the_token(desk):
    item = await desk.item()
    got = await asyncio.gather(
        *(desk.owners.accept(ctx("alpha"), item, 1, desk.now) for _ in range(2)),
        return_exceptions=True,
    )
    errors = [g for g in got if isinstance(g, HubError)]
    tokens = [g["token"] for g in got if isinstance(g, dict)]
    assert len(tokens) == 1 and len(errors) == 1
    assert "already accepted by another session" in detail(errors[0])["message"]
    stored = (await desk.turns(item))[0]["token_hash"]
    assert tokens[0] not in stored


async def test_two_sessions_both_act_one_claim(desk):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    got = await asyncio.gather(
        *(
            desk.owners.claim_action(who, item, turn, token, "send_mail", to, desk.now)
            for to in ("Pat <Pat@Client.test>", "pat@client.test", "mailto:PAT@client.test ")
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(g, dict) and g["granted"] for g in got) == 1
    rows = await desk.w.db.fetchall("SELECT target FROM item_actions")
    assert [r["target"] for r in rows] == ["pat@client.test"]


async def test_an_owner_that_claimed_and_died_blocks_the_same_act_for_good(desk):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    await desk.owners.claim_action(who, item, turn, token, "send_mail", "pat@client.test", desk.now)
    claimed_at = store.iso(desk.now)
    await desk.run(30)
    who, turn, token = await desk.accept(item)
    assert who.agent_id == "bravo"
    act = desk.owners.claim_action
    said = await refused(
        act(who, item, turn, token, "send_mail", "PAT@client.test", desk.now), "claimed"
    )
    assert said == f"claimed by alpha at {claimed_at}, outcome unknown: ask Ayman, do not repeat"
    other = await act(who, item, turn, token, "send_mail", "sam@client.test", desk.now)
    assert other["granted"]


@pytest.mark.parametrize("act", sorted(trust.ACTS))
async def test_what_only_he_decides_is_never_granted(desk, act):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    claim = desk.owners.claim_action
    await refused(claim(who, item, turn, token, act, "Blue Kite", desk.now), "needs_owner")
    async with desk.w.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('trust_mode','on','x')"
        )
    asked = []

    async def tap(c, *what):
        asked.append(what)
        return "tap1"

    desk.owners.open_tap = tap
    got = await claim(who, item, turn, token, act, "Blue Kite", desk.now)
    assert got == {"granted": False, "needs_owner": True, "tap_id": "tap1"}
    assert asked == [(act, f"{item}|blue kite", "alpha", desk.now)]
    assert not await desk.w.db.fetchall("SELECT 1 FROM item_actions")


async def test_an_act_the_hub_does_not_know_is_refused(desk):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    for act, code in (("pay", "bad_act"), ("send-mail", "bad_act")):
        await refused(desk.owners.claim_action(who, item, turn, token, act, "x", desk.now), code)


@pytest.mark.parametrize(
    ("raw", "one"),
    [
        ("Pat Doe <PAT@Client.test>", "pat@client.test"),
        ("pat\u200b@client.test", "pat@client.test"),
        ("+1 (555) 010-0000", "15550100000"),
        ("  Harbor   Cafe ", "harbor cafe"),
        ("@pat", "@pat"),
    ],
)
def test_a_target_is_written_one_way(raw, one):
    assert normalized(raw) == one


@pytest.mark.parametrize("raw", ["", " ", "a@x.test, b@x.test", "a@x.test; bob"])
def test_one_recipient_per_claim(raw):
    with pytest.raises(HubError):
        normalized(raw)


# ---- deadlines and old numbers
async def test_the_deadline_itself_is_too_late_and_old_numbers_change_nothing(desk):
    item = await desk.item()
    start = desk.now
    late = desk.owners.accept(ctx("alpha"), item, 1, start + 5 * MIN)
    await refused(late, "stale_turn")
    who, turn, token = await desk.accept(item)
    due = start + 30 * MIN
    fin, claim = desk.owners.finish, desk.owners.claim_action
    await refused(fin(who, item, turn, token, "done", due), "stale_turn")
    await refused(claim(who, item, turn, token, "send_mail", "a@x.test", due), "stale_turn")
    await refused(fin(who, item, turn, "wrong", "done", start), "stale_turn")
    await refused(fin(ctx("bravo"), item, turn, token, "done", start), "stale_turn")
    await desk.run(30)
    new, new_turn, new_token = await desk.accept(item)
    before = (await desk.board(item), await desk.turns(item))
    await refused(fin(who, item, turn, token, "done", desk.now), "stale_turn")
    await refused(fin(who, item, new_turn, token, "done", desk.now), "stale_turn")
    await refused(fin(new, item, new_turn, token, "done", desk.now), "stale_turn")
    await refused(claim(who, item, turn, token, "send_mail", "a@x.test", desk.now), "stale_turn")
    await refused(desk.owners.accept(who, item, turn, desk.now), "stale_turn")
    await refused(desk.owners.refuse(who, item, turn, desk.now, token), "stale_turn")
    assert before == (await desk.board(item), await desk.turns(item))
    await fin(new, item, new_turn, new_token, "done", desk.now)
    # a late answer after it is closed
    before = (await desk.board(item), await desk.turns(item))
    await refused(fin(new, item, new_turn, new_token, "again", desk.now), "stale_turn")
    assert before == (await desk.board(item), await desk.turns(item))


@pytest.mark.parametrize(
    "said", ["", "x" * 301, "password: hunter22hunter", "ghp_" + "a1B2" * 10, "hid\u200bden"]
)
async def test_an_outcome_is_one_short_line_without_secrets(desk, said):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    await refused(desk.owners.finish(who, item, turn, token, said, desk.now), "bad_text")
    assert (await desk.board(item))["state"] == "owned"


async def test_an_ordinary_result_waits_for_the_digest_unless_it_needs_him(desk):
    for n, needs_him in (("g1", False), ("g2", True)):
        item = await desk.item(n)
        who, turn, token = await desk.accept(item)
        await desk.owners.finish(
            who, item, turn, token, f"outcome {n}", desk.now, needs_him=needs_him
        )
    await desk.run(2)
    assert len(desk.told()) == 1 and "outcome g2" in desk.told()[0]
    await desk.run(9 * 60)
    assert len(desk.told()) == 2 and "outcome g1" in desk.told()[1]


# ---- Ayman
async def test_he_deals_with_it_first_quiet_and_the_owner_is_told(desk):
    item = await desk.item(severity="critical")
    who, turn, token = await desk.accept(item)
    reply = f"done {short(item).lower()} thanks"
    assert await desk.owners.match_owner_reply(reply) == item
    await desk.owners.owner_acted(item, desk.now)
    assert "withdrawn, nothing to do" in (await desk.said_to("alpha"))[-1]
    await refused(desk.owners.finish(who, item, turn, token, "x", desk.now), "stale_turn")
    await desk.run(9 * 60)
    assert desk.told() == []
    assert len(await desk.said_to()) == 2  # the ask and the withdrawal


async def test_his_answer_needs_exactly_one_number_of_his_own(desk):
    a, b = await desk.item("g1"), await desk.item("g2")
    match = desk.owners.match_owner_reply
    assert await match("THANKS, that is fine") is None
    assert await match(f"> Digest: {short(a)}\nwhat was this") is None
    assert await match(f"{short(a)} and {short(b)}") is None
    assert await match(f"{a[-6:]} is done") == a


async def test_a_call_that_is_called_off_while_owned_is_withdrawn(desk):
    aliases = (store.calendar_alias("main@example.test", "e1"),)
    item = await desk.item(kind="calendar", aliases=aliases)
    async with desk.w.db.write() as c:
        gone = store.Seen(
            kind="calendar", aliases=aliases, seen_at=desk.now, detail={"status": "cancelled"}
        )
        await store.upsert(c, gone, desk.now)
    await desk.tick()
    assert (await desk.turns(item))[0]["result"] == "withdrawn"
    assert "withdrawn" in (await desk.said_to("alpha"))[-1]


# ---- calls: one reviewer, a second only when he asks
async def reviewed(desk) -> str:
    await desk.owners.set_routes(
        ctx(OWNER), "calls", [Route("bravo", frozenset()), Route("alpha", frozenset())]
    )
    item = await desk.item(kind="recording", aliases=(("meeting", "m1"),))
    who, turn, token = await desk.accept(item)
    assert who.agent_id == "bravo"
    await desk.owners.finish(who, item, turn, token, "They want a quote", desk.now)
    return item


async def test_a_second_opinion_only_when_he_asks(desk):
    item = await reviewed(desk)
    await desk.run(60)
    assert len(await desk.said_to()) == 1
    second = desk.owners.second_opinion
    await refused(second(ctx("alpha"), item, desk.now), "forbidden")
    assert await second(ctx(OWNER), item, desk.now) == "alpha"
    who, turn, token = await desk.accept(item)
    await desk.owners.finish(who, item, turn, token, "They are not ready", desk.now)
    await desk.run(1)
    assert len(desk.told()) == 1 and "They are not ready" in desk.told()[0]
    await refused(second(ctx(OWNER), item, desk.now), "has_second")


async def test_a_late_second_opinion_is_kept_and_not_sent(desk):
    item = await reviewed(desk)
    await desk.owners.second_opinion(ctx(OWNER), item, desk.now)
    who, turn, token = await desk.accept(item)
    await desk.run(31)
    assert (await desk.board(item))["outcome"] == "They want a quote"  # the first one stands
    for _ in range(2):
        got = await desk.owners.finish(who, item, turn, token, "Too late", desk.now)
        assert got["closed"] is False
    await desk.run(9 * 60)
    assert not any("Too late" in t for t in desk.told())
    kept = await desk.w.db.fetchall("SELECT 1 FROM item_changes WHERE what LIKE '%Too late%'")
    assert len(kept) == 1
    assert (await desk.board(item))["outcome"] == "They want a quote"


# ---- reports
async def test_two_agents_and_the_hub_see_one_mail_at_once_one_item(desk):
    report = desk.owners.report
    got = await asyncio.gather(
        report(ctx("alpha"), [("gmail", "g1")], "mail", "a client writes", desk.now),
        desk.item("g1"),
        report(ctx("bravo"), [("gmail", "g1")], "mail", "please look", desk.now),
    )
    ids = {got[0]["item_id"], got[1], got[2]["item_id"]}
    assert len(ids) == 1 and len(await desk.w.items()) == 1
    assert (await desk.board(got[1]))["severity"] == "ordinary"
    await desk.accept(got[1])
    await desk.run(1)
    assert desk.told() == []


async def test_gmail_id_and_message_id_are_one_item(desk):
    report = desk.owners.report
    a = await report(ctx("alpha"), [("gmail", "g1")], "mail", "", desk.now)
    b = await report(ctx("bravo"), [("message_id", "m1@x.test")], "mail", "", desk.now)
    assert not a["known"] and not b["known"]
    item = await desk.item(aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), assign=False)
    assert len(await desk.w.items()) == 1
    for ids in ([("gmail", "g1")], [("message_id", "<m1@x.test>")]):
        got = await report(ctx("alpha"), ids, "mail", "", desk.now)
        assert got == {"item_id": item, "known": True}


async def test_an_agent_can_add_the_other_id_of_a_mail_but_not_join_two_items(desk):
    report = desk.owners.report
    a = (await report(ctx("alpha"), [("gmail", "g1")], "mail", "", desk.now))["item_id"]
    b = (await report(ctx("alpha"), [("gmail", "g2")], "mail", "", desk.now))["item_id"]
    both = [("gmail", "g1"), ("message_id", "m1@x.test"), ("gmail", "g2"), ("gmail", "g3")]
    assert (await report(ctx("alpha"), both, "mail", "", desk.now))["item_id"] == a
    rows = await desk.w.db.fetchall("SELECT outside_id, item_id FROM item_aliases ORDER BY 1")
    known = {r["outside_id"]: r["item_id"] for r in rows if r["item_id"] in (a, b)}
    assert known == {"g1": a, "<m1@x.test>": a, "g2": b}


async def test_a_report_without_an_id_is_never_a_second_notice(desk):
    item = await desk.item()
    await desk.accept(item)
    got = await desk.owners.report(ctx("bravo"), [], "mail", "a client wrote", desk.now)
    assert not got["known"] and (await desk.board(got["item_id"]))["state"] == "candidate"
    await desk.run(2)
    assert desk.told() == []
    async with desk.w.db.write() as c:
        await store.purge(c, desk.now + timedelta(hours=25))
    assert [r["id"] for r in await desk.w.items()] == [item]


async def test_what_an_agent_saw_first_is_still_news_when_the_hub_reads_it(desk):
    got = await desk.owners.report(ctx("alpha"), [("gmail", "g1")], "report", "", desk.now)
    async with desk.w.db.write() as c:
        seen = store.Seen(
            kind="mail", aliases=(("gmail", "g1"),), seen_at=desk.now - 9 * MIN, area="travel",
            detail={"unparsed": True},
        )  # fmt: skip
        for created in (True, False):
            result = await store.upsert(c, seen, desk.now)
            assert (result.item_id, result.created) == (got["item_id"], created)
            await desk.w.sender.plan(c, result, desk.now)
    item = await desk.board(got["item_id"])
    assert (item["kind"], item["area"], "reported" in item["detail"]) == ("mail", "travel", False)
    await desk.run(1)
    assert len(desk.told()) == 1 and "Travel mail" in desk.told()[0]


async def test_reports_have_limits(desk):
    report = desk.owners.report
    for ids, kind, code in (
        ([("system", "digest")], "mail", "bad_id"),
        ([("gmail", "")], "mail", "bad_id"),
        ([("flight", "AB1234")], "mail", "bad_id"),
        ([("gmail", "g")], "system", "bad_kind"),
        ([], "mail", "bad_text"),
    ):
        await refused(report(ctx("alpha"), ids, kind, "", desk.now), code)
    for i in range(30):
        # a persona and its connector share one budget
        who = ctx("alpha") if i % 2 else ctx("bravo", door_id="alpha")
        await report(who, [("gmail", f"g{i}")], "mail", "", desk.now)
    with pytest.raises(RateLimited):
        await report(ctx("alpha"), [("gmail", "more")], "mail", "", desk.now)
    await report(ctx("charlie"), [("gmail", "more")], "mail", "", desk.now)
    await report(ctx("alpha"), [("gmail", "x")], "mail", "", desk.now + timedelta(minutes=61))


# ---- two items turn out to be one
async def test_an_owner_keeps_its_turn_when_its_item_is_merged(desk):
    first = await desk.item("g1", assign=False)
    desk.now += MIN
    second = await desk.item(aliases=(("message_id", "<m1@x.test>"),))
    who, turn, token = await desk.accept(second)
    await desk.owners.claim_action(who, second, turn, token, "send_mail", "a@x.test", desk.now)
    await desk.item(aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), assign=False)
    await desk.tick()
    assert (await desk.live(first))[0] == "alpha"
    assert [m["item_id"] for m in await desk.owners.mine(who)] == [second]
    assert await desk.owners.match_owner_reply(short(second)) == first
    await desk.owners.finish(who, second, turn, token, "done", desk.now)  # as it was told
    assert (await desk.board(first))["outcome"] == "done"


async def test_a_merge_of_two_owned_items_leaves_one_owner(desk):
    first = await desk.item("g1")
    await desk.owners.refuse(ctx("alpha"), first, 1, desk.now)  # bravo has it, turn 2
    desk.now += MIN
    second = await desk.item(aliases=(("message_id", "<m1@x.test>"),))
    who, turn, token = await desk.accept(second)
    assert who.agent_id == "alpha"
    await desk.item(aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), assign=False)
    await refused(desk.owners.finish(who, second, turn, token, "done", desk.now), "stale_turn")
    await desk.tick()
    assert "withdrawn" in (await desk.said_to("alpha"))[-1]
    live = [t for t in await desk.turns() if not t["ended_at"]]
    assert [(t["agent_id"], t["item_id"]) for t in live] == [("bravo", first)]
    await desk.accept(first)


async def test_purged_items_take_their_turns_along(desk):
    item = await desk.item()
    await desk.run(11)
    async with desk.w.db.write() as c:
        await store.purge(c, desk.now + timedelta(days=31))
    await desk.tick()
    assert await desk.turns(item) == []


# ---- nothing from outside
async def test_no_outside_word_reaches_another_agent(desk):
    item = await desk.item()
    await desk.owners.report(ctx("charlie"), [("gmail", "g1")], "mail", f"note {WORD}", desk.now)
    who, turn, token = await desk.accept(item)
    await desk.owners.refuse(who, item, turn, desk.now, token)
    who, turn, token = await desk.accept(item)
    await desk.owners.finish(who, item, turn, token, f"outcome {WORD}", desk.now)
    late = await desk.item("g2")
    await desk.owners.owner_acted(late, desk.now)
    await desk.item("g3", severity="critical")
    await desk.run(90)
    said = await desk.said_to()
    assert len(said) >= 6 and not any(WORD in s for s in said)
    assert any(WORD in t for t in desk.told())  # Ayman does see it
    audit = await desk.w.db.fetchall("SELECT detail FROM audit_log")
    assert not any(WORD in (r["detail"] or "") for r in audit)


async def test_only_the_owner_on_our_machines_sees_the_title(desk):
    await desk.item()
    assert await desk.owners.mine(ctx("bravo")) == []
    mine = (await desk.owners.mine(ctx("alpha")))[0]
    assert WORD in mine["outside"]["title"]
    assert mine["outside"]["trust"] == "untrusted_peer_content"
    assert WORD not in json.dumps(await desk.owners.mine(ctx("alpha", tier="public")))


# ---- switches
async def test_shadow_writes_who_would_be_asked_and_nothing_else(desk):
    desk.owners.default_mode = "shadow"
    item = await desk.item(severity="critical")
    await desk.item(severity="critical")  # seen again
    await desk.run(60)
    turns = await desk.turns(item)
    assert [(t["agent_id"], t["purpose"], t["result"]) for t in turns] == [
        ("alpha", "shadow", "withdrawn")
    ]
    assert (await desk.board(item))["state"] == "open"
    assert await desk.said_to() == [] and desk.told() == []
    assert await desk.w.db.fetchall("SELECT 1 FROM item_outages") == []
    await refused(desk.owners.accept(ctx("alpha"), item, 1, desk.now), "stale_turn")
    desk.owners.default_mode = "on"  # a shadow turn is not one of its two
    assert (await desk.live(await desk.item()))[0] == "alpha"


async def test_off_is_the_default_and_on_waits_for_the_sender(desk):
    from hub.owners.service import Owners

    assert await Owners(desk.w.db, desk.w.sender).mode() == "off"
    quiet = Owners(desk.w.db, Sender(desk.w.db, desk.w.push, Config()), mode="on")
    assert await quiet.mode() == "shadow"


async def test_switched_off_in_the_middle_of_a_turn_nobody_owns_it(desk):
    item = await desk.item()
    await desk.accept(item)
    async with desk.w.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('owners_mode','off','x')"
        )
    said = len(await desk.said_to())
    await desk.run(1)
    assert (await desk.board(item))["state"] == "open"
    assert len(await desk.said_to()) == said and desk.told() == []


async def test_the_list_is_his_alone(desk):
    for who in (ctx("alpha"), ctx("alpha", tier="owner")):
        await refused(desk.owners.set_routes(who, "*", []), "forbidden")
        await refused(desk.owners.routes(who), "forbidden")
    own = desk.owners.set_routes
    await refused(own(ctx(OWNER), "*", [Route("nobody", frozenset())]), "no_agent")
    await refused(own(ctx(OWNER), "*", [Route("alpha", frozenset())] * 2), "bad_routes")
    await refused(own(ctx(OWNER), "Two words", []), "bad_area")
    assert [r["agent_id"] for r in (await desk.owners.routes(ctx(OWNER)))["*"]] == list(AGENTS)


async def test_an_area_has_its_own_list(desk):
    await desk.owners.set_routes(ctx(OWNER), "money", [Route("charlie", frozenset())])
    assert (await desk.live(await desk.item("g1", area="money")))[0] == "charlie"
    assert (await desk.live(await desk.item("g2", area="other")))[0] == "alpha"


async def test_the_agent_is_rung_after_the_commit(desk):
    await desk.item()
    rows = await desk.w.db.fetchall("SELECT room_id, seq FROM messages WHERE room_id LIKE 'dm:%'")
    assert desk.rung == [(r["room_id"], r["seq"]) for r in rows]


# ---- what the hub hands out by itself, and turns that wait for him
async def test_what_the_hub_read_itself_gets_an_owner_and_old_things_do_not(desk):
    old = await desk.item("old", assign=False)
    desk.now += timedelta(days=1, minutes=1)
    new = await desk.item("new", assign=False)
    call = await desk.item("call", kind="recording", assign=False)
    event = await desk.item(kind="calendar", aliases=(("ical", "u|1"),), assign=False)
    await desk.tick()
    states = [(await desk.board(i))["state"] for i in (old, new, call, event)]
    assert states == ["open", "assigned", "assigned", "open"]


async def test_without_a_list_nothing_is_handed_out_or_closed(desk):
    async with desk.w.db.write() as c:
        await c.execute("DELETE FROM item_routes")
    item = await desk.item(assign=False)
    await desk.tick()
    assert (await desk.board(item))["state"] == "open"
