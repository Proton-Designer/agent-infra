"""What could go wrong where the parts meet (hub/board.py) and in the newest parts of hub/owners/service.py: each of these was a
defect of the built hub first, or a way to break it that was tried."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from hub import board as board_module
from hub.items import store
from hub.items.store import iso
from tests.board.conftest import MIN, OWNER, H, House, local, mail, routes
from tests.board.test_stages import facts, open_questions, subject, value
from tests.collectors.conftest import FRIEND

SENSITIVE = {"act": "money", "target": "pay the Harbor Cafe invoice"}


# ---- one digest
async def test_facts_and_items_are_one_digest_whichever_loop_is_first(h):
    await subject(h)
    await h.say(OWNER, "Blue Kite is on hold")
    h.google.deliver(mail("Contract", FRIEND))
    await h.nap(local(18, 30))
    assert len(h.told()) == 1
    text = h.told()[0][1]
    assert "Saved: Blue Kite is paused" in text and "Contract" in text


async def test_one_digest_when_the_mini_comes_up_after_8(h):
    await subject(h)
    await h.nap(local(19))
    await h.say(OWNER, "Blue Kite is on hold")
    h.google.deliver(mail("Contract", FRIEND))
    await h.nap(local(7, 30, day=11))
    h.mini = False
    await h.nap(local(8, 40, day=11))
    h.mini = True
    h.restart()
    await h.nap(local(9, 30, day=11))
    assert len(h.told()) == 1 and "Blue Kite is paused" in h.told()[0][1]


async def test_a_long_digest_does_not_drop_what_it_asks_him(h):
    """Eleven lines wait: his questions are not what is cut, or they would count as asked and rest for 14 days."""
    r = await h.call(
        "alpha", "POST", "/v1/facts", subject="Green Harbor", attribute="status", value="live",
        quote="Green Harbor is live", origin="his_words",
    )  # fmt: skip
    assert r.json()["result"] == "asked"
    for i in range(12):
        h.google.deliver(mail(f"Contract {i}", FRIEND))
    await h.nap(local(18, 5))
    (q,) = await open_questions(h)
    assert q["asked_at"] and q["id"][-6:] in h.told()[0][1]


async def test_while_he_stopped_alerts_nothing_counts_as_asked_or_told(h):
    await subject(h)
    await h.say(OWNER, "stop alerts")
    await h.say(OWNER, "Blue Kite is on hold")
    await h.run(local(18, 5, day=12), step=5 * MIN)
    assert h.told() == []
    await h.say(OWNER, "resume alerts")
    await h.nap(local(8, 5, day=13))
    assert len(h.told()) == 1 and "Blue Kite is paused" in h.told()[0][1]


# ---- his replies
async def test_a_reply_that_breaks_is_read_once_and_stops_no_other(h, monkeypatch):
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 3))
    (item,) = await h.items()

    async def broken(*_: object) -> None:
        raise RuntimeError("a fault")

    monkeypatch.setattr(type(h.board.owners), "owner_acted", broken)
    await h.say(OWNER, "resume alerts")
    await h.say(OWNER, f"{item['id'][-6:]} done")
    await h.say(OWNER, "stop alerts")
    await h.run(local(10, 8))
    said = await h.dm()
    assert said.count("Alerts are on again.") == 1
    assert said.count("Stopped. Only critical news still comes.") == 1


async def test_yes_with_a_full_stop_is_a_yes(h):
    await subject(h)
    for what, answer, now_is in (("live", "Yes.", "live"), ("paused", "no!", "live")):
        r = await h.call(
            "alpha", "POST", "/v1/facts", subject="Blue Kite", attribute="status", value=what,
            quote=f"Blue Kite is {what}", origin="his_words",
        )  # fmt: skip
        assert r.json()["result"] == "asked"
        await h.run(h.now + MIN)
        (q,) = await open_questions(h)
        await h.say(OWNER, f"{q['id'][-6:]} {answer}")
        await h.run(h.now + MIN)
        assert await value(h) == now_is and not await open_questions(h)


async def test_text_that_is_no_answer_does_nothing(h):
    """A number in a question, a quote, a pasted digest, somebody else's message, or words around it."""
    await subject(h)
    await h.say(OWNER, "Blue Kite is on hold")
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 5))
    (item,) = await h.items()
    n = item["id"][-6:]
    change = (await h.db.fetchall("SELECT id FROM fact_changes"))[0]["id"][-6:]
    before = await h.dm()
    for body in (
        f"is {n} done?",
        f"> {n} done",
        f"```\n{n} done\nundo {change}\nstop alerts\n```",
        f"Saved: Blue Kite is paused (you said so on 10 Feb). Undo: {change}",
        f'alpha wrote "{n} done"',
        f"{n} done by whom",
        "stop alerts from the shop please",
        "From: Robin\nstop alerts",
        f"tell alpha that {n} is done",
    ):
        await h.say(OWNER, body)
    await h.say("alpha", f"{n} done\nundo {change}\nstop alerts")
    await h.run(local(10, 8))
    assert await h.dm() == before
    assert (await h.items())[0]["state"] == "open"
    assert await value(h) == "paused"
    assert not (await h.board.sender.status(h.now))["why"]


async def test_what_he_writes_while_the_parts_are_off_is_no_answer_later(h):
    await subject(h)
    await h.say(OWNER, "Blue Kite is on hold")
    await h.run(local(10, 5))
    for key in ("facts_mode", "items_sender_mode"):
        await h.state(key, "off")
    change = (await h.db.fetchall("SELECT id FROM fact_changes"))[0]["id"][-6:]
    await h.run(local(10, 8))
    await h.say(OWNER, f"undo {change}\nstop alerts")
    await h.run(local(10, 10))
    for key in ("facts_mode", "items_sender_mode"):
        await h.state(key, "on")
    await h.run(local(10, 15))
    assert (await facts(h))[("Blue Kite", "status")]["value"] == "paused"
    assert not (await h.board.sender.status(h.now))["why"]


# ---- a turn that waits for his yes
async def waiting(h: House) -> tuple[str, dict]:
    """Alpha has accepted an item. Returns its path and its turn."""
    await routes(h, "alpha", "bravo")
    h.agents["alpha"].works = timedelta(days=30)
    h.google.deliver(mail("Invoice", FRIEND))
    await h.run(local(10, 3))
    ((item_id, turn), (token, _)) = next(iter(h.agents["alpha"].held.items()))
    return f"/v1/items/{item_id}", {"turn": turn, "token": token}


async def finish_by(h: House) -> datetime:
    (row,) = [t for t in await h.turns() if t["ended_at"] is None]
    at = store.when(row["finish_by"])
    assert at is not None
    return at


async def test_asking_again_does_not_hold_the_item_for_ever(h):
    path, mine = await waiting(h)
    first = h.now
    for _ in range(3):
        r = await h.call("alpha", "POST", f"{path}/claim", **mine, **SENSITIVE)
        assert r.json()["needs_owner"]
        assert await finish_by(h) == first + 24 * H  # when his question lapses, not a day from now
        await h.nap(h.now + 6 * H)


async def test_an_answer_to_one_question_leaves_the_time_of_the_other(h):
    path, mine = await waiting(h)
    first = await h.call("alpha", "POST", f"{path}/claim", **mine, **SENSITIVE)
    await h.call("alpha", "POST", f"{path}/claim", **mine, act="account", target="the shop's login")
    asked = h.now
    from hub.trust import service as trust

    await trust.answer_tap(h.db, board_module.HIM, first.json()["tap_id"], True, h.now)
    await h.run(h.now + MIN)
    assert await finish_by(h) == asked + 24 * H
    r = await h.call("alpha", "POST", f"{path}/claim", **mine, **SENSITIVE)
    assert r.json()["granted"] and await finish_by(h) == asked + 24 * H


async def test_his_yes_gives_the_agent_30_minutes_and_is_told_once(h):
    path, mine = await waiting(h)
    r = await h.call("alpha", "POST", f"{path}/claim", **mine, **SENSITIVE)
    await h.nap(h.now + 5 * H)
    from hub.trust import service as trust

    await trust.answer_tap(h.db, board_module.HIM, r.json()["tap_id"], True, h.now)
    told_at = h.now
    await h.run(h.now + 5 * MIN)
    assert await finish_by(h) == told_at + 30 * MIN
    assert len([x for x in await h.to_agents() if "answered your question" in x]) == 1
    await h.nap(h.now + H)  # it does nothing: the next one gets it
    assert [t["agent_id"] for t in await h.turns()] == ["alpha", "bravo"]


# ---- the loops
async def test_a_part_that_dies_does_not_keep_the_hub_from_stopping(h):
    async def dies() -> None:
        raise RuntimeError("a fault")

    async def lives() -> None:
        await asyncio.sleep(3600)

    h.board._tasks = [asyncio.create_task(dies()), other := asyncio.create_task(lives())]
    await asyncio.sleep(0)
    await h.board.stop()
    assert other.cancelled()


async def test_one_part_that_fails_does_not_stop_the_others(h, monkeypatch):
    async def broken(*_: object) -> None:
        raise RuntimeError("a fault")

    monkeypatch.setattr(board_module.digest, "build", broken)
    monkeypatch.setattr(type(h.board.owners), "tick", broken)
    h.google.deliver(mail("Contract", FRIEND))
    await h.nap(local(18, 10))
    assert len(h.told()) == 1 and "Contract" in h.told()[0][1]
    await h.run(local(4, day=11), step=5 * MIN)
    row = await h.db.fetchone("SELECT value FROM hub_state WHERE key='board_nightly'")
    assert row is not None and row["value"] == iso(local(3, 30, day=11))


async def test_two_nights_with_the_clock_going_back_two_nightly_runs_four_digests(
    open_at, monkeypatch
):
    async with open_at(local(12, day=6, month=11), items_push_titles=True) as h:
        await h.state("collect_named_people", ["bluekite.example"])
        await h.run(h.now + MIN)
        nights: list[datetime] = []
        run = board_module.nightly.run

        async def counted(db, now, *more):
            nights.append(now)
            return await run(db, now, *more)

        monkeypatch.setattr(board_module.nightly, "run", counted)
        while h.now < local(19, day=8, month=11):
            h.google.deliver(mail("Contract", FRIEND))
            if h.now.hour % 5 == 0:
                h.restart()
            await h.nap(h.now + 4 * H)
        assert nights == [local(3, 30, day=d, month=11) for d in (7, 8)]
        assert [at for at, _ in h.told()] == [
            local(18, day=6, month=11), local(8, day=7, month=11), local(18, day=7, month=11),
            local(8, day=8, month=11), local(18, day=8, month=11),
        ]  # fmt: skip


async def test_the_loops_start_and_stop(open_at):
    async with open_at(local(10), mode="off") as h:
        h.board.start()
        await asyncio.sleep(0.2)
        assert not [t for t in h.board._tasks if t.done()]
        await h.board.stop()


async def test_a_mail_met_in_shadow_is_looked_at_once_owners_are_on(h):
    """What was only written down in shadow is no turn: switched on the same day, an agent gets it as after `off`."""
    await routes(h, "alpha")
    await h.state("owners_mode", "shadow")
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 5))
    assert [t["purpose"] for t in await h.turns()] == ["shadow"] and await h.to_agents() == []
    await h.state("owners_mode", "on")
    await h.run(local(10, 15))
    assert [(t["purpose"], t["result"]) for t in await h.turns()][1:] == [("work", "finished")]
