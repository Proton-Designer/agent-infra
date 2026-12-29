"""Owners and trust together: his taps, reports, and what a review found. The race of all ends of a turn, the reads inside a write
and trust switched off held before it too; the others failed before their fix."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools

import pytest

from hub.items import store
from hub.owners.service import SENSITIVE, Route, short
from hub.rooms.errors import HubError
from hub.trust import service as trust
from tests.owners.conftest import MIN, OWNER, WORD, ctx, local
from tests.owners.test_turns import detail, refused


async def trusted(desk, mode: str = "on") -> None:
    async with desk.w.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('trust_mode',?,'x')",
            (mode,),
        )


async def owners_mode(desk, mode: str) -> None:
    async with desk.w.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('owners_mode',?,'x')",
            (mode,),
        )


async def held(desk, n: str = "g1"):
    """An accepted item: claim(act, target) as its owner."""
    item = await desk.item(n)
    who, turn, token = await desk.accept(item)

    def claim(act: str, target: str, by=who, turn=turn, token=token):
        return desk.owners.claim_action(by, item, turn, token, act, target, desk.now)

    return item, claim


# ---- what a push says without titles
async def test_without_titles_a_push_holds_only_the_hubs_own_words(desk):
    desk.w.titles = False
    desk.w.sender = desk.w._sender()
    desk.restart()
    await trusted(desk)
    first = await desk.item("g1", kind="recording", severity="critical")
    who, turn, token = await desk.accept(first)
    await desk.owners.claim_action(who, first, turn, token, "money", f"pay {WORD}", desk.now)
    await desk.owners.finish(who, first, turn, token, f"said {WORD}", desk.now)
    needs = await desk.item("g2")
    who, turn, token = await desk.accept(needs)
    await desk.owners.finish(who, needs, turn, token, WORD, desk.now, needs_him=True)
    nobody = await desk.item("g3", severity="critical")
    await desk.run(40)
    told = desk.told()
    assert not any(WORD in t for t in told)
    assert not any(t.startswith("News on the hub") for t in told)
    for said, item in (
        ("asks for your yes or no", first),
        ("has finished with it", first),
        ("needs you", needs),
        ("no agent could take it", nobody),
    ):
        assert any(said in t and short(item) in t for t in told), said
    assert any("alpha does not answer" in t for t in told)


# ---- his tap
async def answer(desk, tap: str, yes: bool) -> None:
    await trust.answer_tap(desk.w.db, ctx(OWNER), tap, yes, desk.now)


def test_owners_and_trust_mean_the_same_acts():
    assert SENSITIVE == trust.ACTS


async def test_his_yes_grants_the_claim_once(desk):
    await trusted(desk)
    item, claim = await held(desk)
    taps = {
        (await claim("money", t))["tap_id"] for t in ("Pay Blue Kite 500", "pay  blue kite 500")
    }
    assert len(taps) == 1
    await desk.run(1)
    assert len(desk.told()) == 1 and "pay blue kite 500" in desk.told()[0]
    (tap,) = taps
    await answer(desk, tap, True)
    assert (await claim("money", "pay blue kite 900"))["granted"] is False  # another question
    got = await asyncio.gather(
        *(claim("money", "pay blue kite 500") for _ in range(3)), return_exceptions=True
    )
    assert [g for g in got if isinstance(g, dict)] == [{"granted": True, "needs_owner": False}]
    assert sum(isinstance(g, HubError) and detail(g)["code"] == "claimed" for g in got) == 2
    row = await desk.w.db.fetchone("SELECT used_at FROM owner_taps WHERE id=?", (tap,))
    assert row["used_at"]
    kept = await desk.w.db.fetchall("SELECT act, target FROM item_actions")
    assert [tuple(r) for r in kept] == [("money", "pay blue kite 500")]


async def test_a_yes_outlives_a_merge_and_not_its_asker(desk):
    await trusted(desk)
    first = await desk.item("g0", assign=False)
    desk.now += MIN
    second = await desk.item(aliases=(("message_id", "<m1@x.test>"),))
    who, turn, token = await desk.accept(second)

    def claim(by, turn, token):
        return desk.owners.claim_action(by, second, turn, token, "money", "blue kite", desk.now)

    tap = (await claim(who, turn, token))["tap_id"]
    await answer(desk, tap, True)
    await desk.item(aliases=(("gmail", "g0"), ("message_id", "<m1@x.test>")), assign=False)
    assert (await claim(who, turn, token))["granted"]
    await desk.run(31)  # it may have paid: the next one never gets to ask
    who, turn, token = await desk.accept(first)
    again = desk.owners.claim_action(who, first, turn, token, "money", "blue kite", desk.now)
    assert "do not repeat" in await refused(again, "claimed")


async def test_his_no_stands(desk):
    await trusted(desk)
    _, claim = await held(desk)
    tap = (await claim("permission", "blue kite"))["tap_id"]
    await answer(desk, tap, False)
    for _ in range(2):
        await refused(claim("permission", "blue kite"), "owner_said_no")
    assert len(await desk.w.db.fetchall("SELECT 1 FROM owner_taps")) == 1


async def test_nothing_is_asked_where_he_cannot_answer(desk):
    _, claim = await held(desk)  # trust is off: his answer route is a 404
    await refused(claim("money", "blue kite"), "needs_owner")
    assert not await desk.w.db.fetchall("SELECT 1 FROM owner_taps")


async def test_he_sees_all_of_what_he_says_yes_to(desk):
    await trusted(desk)
    item, claim = await held(desk)
    await claim("money", "Pay 9000 to <pat@client.test>")
    (tap,) = await trust.open_taps(desk.w.db, desk.now)
    assert tap["subject"] == f"{item}|pay 9000 to <pat@client.test>"
    await refused(claim("money", "x" * 400), "bad_target")


# ---- reports
async def test_a_report_of_a_new_thing_goes_to_somebody_else(desk):
    got = await desk.owners.report(ctx("alpha"), [("gmail", "g1")], "mail", WORD, desk.now)
    assert (await desk.live(got["item_id"]))[0] == "bravo"
    assert desk.rung and not any(WORD in s for s in await desk.said_to())
    again = await desk.owners.report(ctx("charlie"), [("gmail", "g1")], "mail", "", desk.now)
    assert again["known"] and len(await desk.turns()) == 1
    await desk.run(6)  # bravo does not answer: charlie before the one that reported it
    assert (await desk.live(got["item_id"]))[0] == "charlie"


async def test_the_reporter_is_asked_when_it_is_the_only_one(desk):
    await desk.owners.set_routes(ctx(OWNER), "*", [Route("alpha", frozenset({"mail"}))])
    got = await desk.owners.report(ctx("alpha"), [("gmail", "g1")], "mail", "", desk.now)
    assert (await desk.live(got["item_id"]))[0] == "alpha"


@pytest.mark.parametrize("ids", [[("gmail", "g1")], []])
async def test_a_report_nobody_can_take_is_one_line_in_the_digest(desk, ids):
    await desk.owners.set_routes(ctx(OWNER), "*", [Route("bravo", frozenset({"calendar"}))])
    if not ids:  # without an id there is nothing an agent could look at
        await desk.owners.set_routes(ctx(OWNER), "*", [Route("bravo", frozenset({"mail"}))])
    got = await desk.owners.report(ctx("alpha"), ids, "mail", "a client wrote", desk.now)
    await desk.run(60)
    assert desk.told() == []
    await desk.run(8 * 60)
    assert len(desk.told()) == 1
    for said in ("alpha", "a client wrote", short(got["item_id"])):
        assert desk.told()[0].count(said) == 1
    await desk.run(14 * 60)
    assert len(desk.told()) == 1
    assert not await desk.said_to()


async def test_a_report_left_open_by_the_switch_is_taken_up(desk):
    desk.owners.default_mode = "shadow"
    item = (await desk.owners.report(ctx("alpha"), [("gmail", "g1")], "mail", "", desk.now))[
        "item_id"
    ]
    await desk.owners.report(ctx("alpha"), [], "mail", "a client rang", desk.now)
    assert [t["purpose"] for t in await desk.turns()] == ["shadow"]
    desk.owners.default_mode = "on"
    await desk.tick()
    assert (await desk.live(item))[0] == "bravo"
    await owners_mode(desk, "off")
    await desk.tick()
    await owners_mode(desk, "on")
    await desk.tick()
    assert (await desk.live(item))[0] == "charlie"
    await desk.run(9 * 60)
    assert any("a client rang" in t for t in desk.told())


# ---- an agent and what is not its own
async def test_a_report_cannot_make_a_mail_part_of_another_thing(desk):
    """The hub reads the mail a moment later: it must be an item of its own, or nobody hears of it."""
    call = store.calendar_alias("main@example.test", "e1")
    event = await desk.item(kind="calendar", aliases=(call,), assign=False)
    await desk.owners.report(ctx("alpha"), [call, ("gmail", "g1")], "mail", "", desk.now)
    assert await desk.item("g1", assign=False) != event


async def test_a_report_cannot_make_two_mails_one(desk):
    ids = [("gmail", "g1"), ("gmail", "g2"), ("message_id", "<m1@x.test>")]
    await desk.owners.report(ctx("alpha"), ids, "mail", "", desk.now)
    first = await desk.item(aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), assign=False)
    assert await desk.item("g2", assign=False) != first


async def test_the_hub_says_what_kind_of_thing_it_is(desk):
    got = await desk.owners.report(ctx("alpha"), [("gmail", "g1")], "recording", "", desk.now)
    await desk.item("g1", kind="mail", assign=False)
    assert (await desk.board(got["item_id"]))["kind"] == "mail"


async def test_a_reported_mail_merged_with_one_the_hub_read_is_no_first_sighting(desk):
    await desk.owners.report(ctx("alpha"), [("message_id", "m1@x.test")], "mail", "", desk.now)
    desk.now += MIN
    call = store.calendar_alias("main@example.test", "e1")
    await desk.item(kind="calendar", aliases=(call, ("gmail", "g1")), assign=False)
    seen = store.Seen(
        kind="mail", aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), seen_at=desk.now
    )
    async with desk.w.db.write() as c:
        result = await store.upsert(c, seen, desk.now)
    assert result.item_id and not result.created
    assert (await desk.board(result.item_id))["kind"] == "calendar"


async def test_an_outcome_cannot_pass_as_his(desk):
    item = await desk.item()
    who, turn, token = await desk.accept(item)
    said = desk.owners.finish(who, item, turn, token, store.OWNER_ACTED, desk.now)
    await refused(said, "bad_text")


@pytest.mark.parametrize(
    "who",
    [
        dataclasses.replace(ctx("lead", tier="owner"), scopes=ctx(OWNER).scopes),
        dataclasses.replace(ctx(OWNER), kind="sdk_worker"),
        dataclasses.replace(ctx(OWNER), door_id="some-connector"),
    ],
)
async def test_an_agent_with_his_rights_is_not_him(desk, who):
    item = await desk.item()
    await refused(desk.owners.set_routes(who, "*", []), "forbidden")
    await refused(desk.owners.routes(who), "forbidden")
    await refused(desk.owners.second_opinion(who, item, desk.now), "forbidden")


@pytest.mark.parametrize(
    "again", ["Pat pat@client.test", "pat@client.test.", "mailto:pat@client.test?subject=hi", "Pat"]
)
async def test_one_mailbox_is_one_target(desk, again):
    _, claim = await held(desk)
    await claim("send_mail", "pat@client.test")
    await refused(claim("send_mail", again), "bad_target" if again == "Pat" else "claimed")


# ---- between two steps
async def test_one_end_per_turn_whoever_is_first(desk):
    """Two sessions of one agent, him, and the clock, all at one moment, in every order."""
    owners = desk.owners
    for i, order in enumerate(itertools.permutations(range(4))):
        item = await desk.item(f"g{i}")
        who, turn, token = await desk.accept(item)
        asks = (
            lambda i=item, w=who, t=turn, k=token: owners.finish(w, i, t, k, "one", desk.now),
            lambda i=item, w=who, t=turn, k=token: owners.finish(w, i, t, k, "two", desk.now),
            lambda i=item, w=who, t=turn, k=token: owners.refuse(w, i, t, desk.now, k),
            lambda i=item: owners.owner_acted(i, desk.now),
        )
        got = await asyncio.gather(*(asks[n]() for n in order), desk.tick(), return_exceptions=True)
        ended = [
            n for n, g in zip(order, got, strict=False) if n < 3 and not isinstance(g, Exception)
        ]
        assert len(ended) <= 1, order
        errors = [g for g in got if isinstance(g, BaseException)]
        assert all(isinstance(g, HubError) and detail(g)["code"] == "stale_turn" for g in errors)
        first = (await desk.turns(item))[0]
        assert first["result"] == (
            "withdrawn" if not ended else "refused" if ended == [2] else "finished"
        )
        assert (await desk.board(item))["outcome"] == store.OWNER_ACTED


async def test_no_step_waits_for_its_own_write(desk, monkeypatch):
    """Who is quiet is looked up with reads, and once with a write: inside a step's own write that would wait for ever."""

    async def quiet(_db, agent_id: str) -> bool:
        return agent_id == "alpha"

    monkeypatch.setattr("hub.rules.service.is_quiet", quiet)
    await trusted(desk)
    desk.w.db.read_wait_s = 0.5
    rows = "SELECT agent_id FROM rule_quiet_agents"

    async def steps() -> None:
        got = await desk.owners.report(ctx("charlie"), [("gmail", "g1")], "mail", "", desk.now)
        for _ in range(2):  # bravo, then the one that reported it: alpha is quiet
            who, turn, token = await desk.accept(got["item_id"])
            args = (who, got["item_id"], turn, token)
            await desk.owners.claim_action(*args, "money", "blue kite", desk.now)
            await desk.owners.refuse(who, got["item_id"], turn, desk.now, token)
        item = await desk.item("g2", kind="recording")
        who, turn, token = await desk.accept(item)
        await desk.owners.finish(who, item, turn, token, "done", desk.now)
        assert await desk.owners.second_opinion(ctx(OWNER), item, desk.now) == "charlie"
        await desk.owners.owner_acted(item, desk.now)
        await desk.tick()

    await asyncio.wait_for(steps(), 20)
    assert [r["agent_id"] for r in await desk.w.db.fetchall(rows)] == ["alpha"]


async def test_switched_off_no_turn_counts_any_more(desk):
    """Before the next tick has taken the turns back."""
    item, claim = await held(desk)
    other = await desk.item("g2")
    await owners_mode(desk, "shadow")
    await refused(claim("send_mail", "pat@client.test"), "stale_turn")
    await refused(desk.owners.accept(ctx("alpha"), other, 1, desk.now), "stale_turn")
    assert not await desk.w.db.fetchall("SELECT 1 FROM item_actions")


async def test_merged_and_switched_off_before_the_next_tick_nobody_owns_it(desk):
    first = await desk.item("g1", assign=False)
    desk.now += MIN
    await desk.item(aliases=(("message_id", "<m1@x.test>"),))
    await desk.item(aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), assign=False)
    await owners_mode(desk, "off")
    await desk.tick()
    assert (await desk.board(first))["state"] == "open"


async def test_he_answers_with_a_number_that_was_merged_away(desk):
    first = await desk.item("g1", assign=False)
    desk.now += MIN
    second = await desk.item(aliases=(("message_id", "<m1@x.test>"),))
    await desk.item(aliases=(("gmail", "g1"), ("message_id", "<m1@x.test>")), assign=False)
    await desk.owners.owner_acted(second, desk.now)
    assert (await desk.board(first))["outcome"] == store.OWNER_ACTED


async def test_a_number_in_what_he_pasted_is_not_his_answer(desk):
    item = await desk.item()
    match = desk.owners.match_owner_reply
    assert await match(f"what is this?\n```\n{short(item)}\n```") is None
    assert await match(f"no idea\nOn Monday the hub wrote:\n{short(item)} is done") is None


async def test_critical_in_the_night_still_gets_through_after_a_question(desk):
    await trusted(desk)
    desk.now = local(3)
    item = await desk.item(kind="recording", severity="critical")
    who, turn, token = await desk.accept(item)
    for what in ("one", "two", "three"):
        await desk.owners.claim_action(who, item, turn, token, "money", what, desk.now)
    await desk.owners.finish(who, item, turn, token, "It is settled", desk.now)
    await desk.run(1)
    assert any("It is settled" in t for t in desk.told()) and len(desk.told()) == 2


@pytest.mark.parametrize(("moved", "rings"), [(False, False), (True, True)])
async def test_a_recording_waits_for_the_morning_unless_its_call_is_ahead_again(desk, moved, rings):
    """The same event, moved to 6:00 after it was recorded: "send the papers first" at 8:00 is too late."""
    call = store.Seen(
        kind="calendar",
        aliases=(("calendar_event", "primary|e1"),),
        seen_at=desk.now,
        severity="critical",
        title="Board call",
        start_at=local(20),
        end_at=local(21),
    )
    desk.now = local(23, 30)
    after = dataclasses.replace(
        call, seen_at=desk.now, detail={store.RECORDING: store.iso(desk.now)}
    )
    if moved:
        after = dataclasses.replace(after, start_at=local(6, day=11), end_at=local(7, day=11))
    async with desk.w.db.write() as c:
        await store.upsert(c, call, local(19))
        item = (await store.upsert(c, after, desk.now)).item_id
        await desk.owners.assign(c, item, set(), desk.now, set())
    who, turn, token = await desk.accept(item)
    await desk.owners.finish(
        who, item, turn, token, "Send the papers first", desk.now, needs_him=True
    )
    await desk.run(2)
    assert any("Send the papers first" in t for t in desk.told()) is rings


async def test_only_one_that_may_read_hears_whether_a_mail_is_on_the_board(desk):
    await desk.item("g1")
    seen = [("gmail", "g1")]
    send_only = dataclasses.replace(ctx("alpha"), scopes=frozenset({"hub:send"}))
    for ids in (seen, [("gmail", "another")]):
        out = await desk.owners.report(send_only, ids, "mail", "look", desk.now)
        assert out == {"item_id": None, "known": None}
    assert (await desk.owners.report(ctx("alpha"), seen, "mail", "", desk.now))["known"] is True


@pytest.mark.parametrize("tier", ["external", "public"])
async def test_agents_from_outside_report_nothing_and_leave_nothing_behind(desk, tier):
    await desk.item("g1")

    async def board():
        tables = ("items", "item_aliases", "item_changes", "item_turns", "item_outbox")
        return [[tuple(r) for r in await desk.w.db.fetchall(f"SELECT * FROM {t}")] for t in tables]

    before = await board()
    for ids, kind in (([("gmail", "g1")], "mail"), ([("gmail", "g2")], "mail"), ([], "no kind")):
        with pytest.raises(HubError) as e:  # the same answer whatever it asks about
            await desk.owners.report(ctx("alpha", tier=tier), ids, kind, "look", desk.now)
        assert e.value.status_code == 403 and "g1" not in str(e.value.detail)
    assert await board() == before
    assert (await desk.owners.report(ctx("alpha"), [("gmail", "g2")], "mail", "", desk.now))[
        "item_id"
    ]
