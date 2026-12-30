"""The sorter's results on the board: what a category rings, one open question per conversation, corrections that lead somewhere."""

from __future__ import annotations

from typing import Any

import pytest

from hub.items import store
from hub.sorter import alerts, service
from tests.sorter.conftest import MIN, Category, Domain, House, answer, local
from tests.sorter.test_service import HIM


def kinds(house: House, *effects: str, builtin: str | None = None) -> None:
    house.domains.kinds = [
        Category(f"k{n}", f"Kind {n}", effect=e, builtin=builtin) for n, e in enumerate(effects)
    ]
    ids = [k.id for k in house.domains.kinds]
    house.sorter.say = lambda b: [answer(c.key, categories=ids) for c in b.conversations]


async def notices(house: House) -> list[dict[str, Any]]:
    return await house.rows(
        "SELECT class, critical, text, full, send_at FROM item_outbox ORDER BY rowid"
    )


@pytest.mark.parametrize(
    ("effects", "cls", "critical"),
    [
        (("digest", "night", "now"), "now", 1),
        (("board", "now"), "now", 0),
        (("digest",), "digest", 0),
    ],
)
async def test_the_strongest_effect_counts_once(house: House, effects, cls, critical):
    kinds(house, *effects)
    await house.arrive("m1", text="the secret OSPREY words")
    await house.turn(6 * MIN)
    [n] = await notices(house)
    assert (n["class"], n["critical"]) == (cls, critical)
    assert "A client asks something" in n["full"] and "OSPREY" not in n["full"]
    if cls == "now":  # titles are off: what leaves the Mini has no outside word and no name of his
        assert n["text"] == alerts.BARE
    await house.arrive("m1b", "t-m1")  # the next message of the conversation is news again
    await house.turn(6 * MIN)
    assert len(await notices(house)) == 2


async def test_board_only_and_the_trial_ring_nothing(house: House):
    kinds(house, "board")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    kinds(house, "night")
    await house.state(service.MODE_KEY, "shadow")
    await house.arrive("m2")
    await house.turn(6 * MIN)
    assert len(await house.results()) == 2 and await notices(house) == []


async def test_at_night_only_the_night_effect_rings(house: House):
    house.now = local(23, 30)
    kinds(house, "now")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    kinds(house, "night")
    await house.arrive("m2")
    await house.turn(6 * MIN)
    late, night = await notices(house)
    assert late["send_at"] > store.iso(house.now) and night["send_at"] <= store.iso(house.now)


async def test_many_rings_a_day_become_lines_of_the_digest(house: House):
    kinds(house, "night")
    for n in range(alerts.MAX_A_DAY + 2):
        await house.arrive(f"m{n}")
        await house.turn(6 * MIN)
    assert [n["class"] for n in await notices(house)] == ["now"] * alerts.MAX_A_DAY + ["digest"] * 2


async def test_what_the_mail_rules_told_is_not_told_again(house: House):
    kinds(house, "now", builtin="critical")
    async with house.db.write() as c:
        seen = store.Seen(kind="mail", aliases=(("gmail", "m1"),), seen_at=house.now)
        await store.upsert(c, seen, house.now)
    await house.arrive("m1")
    await house.arrive("m2")
    await house.turn(6 * MIN)
    await house.turn(MIN)
    assert len(await house.results()) == 2 and len(await notices(house)) == 1


async def test_a_stop_before_the_commit_tells_nothing_twice(house: House):
    kinds(house, "now")
    house.faults.die.add("after_land")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert await notices(house) == []
    for _ in range(4):
        await house.turn(10 * MIN)
    assert len(await notices(house)) == 1


async def test_a_second_unclear_message_joins_the_open_question(house: House):
    from hub.sorter.ports import ProjectChoice

    house.sorter.say = lambda b: [
        answer(c.key, verdict="unclear", new_project="Something", project_id=None)
        for c in b.conversations
    ]
    await house.arrive("m1", "t")
    await house.turn(6 * MIN)
    [first] = await house.results()
    house.projects.every.append(ProjectChoice(first["project_id"], "Something", None, unclear=True))
    await house.arrive("m2", "t")
    await house.arrive("m3", "another")
    for _ in range(3):
        await house.turn(6 * MIN)
    by = {r["thread_id"]: r["project_id"] for r in await house.results()}
    assert [s.project_id for s in house.projects.lands if s.aliases[0][1] == "m2"] == [
        first["project_id"]
    ]
    assert by["another"] != first["project_id"]
    # he decided: it is an ordinary project now, and doubt does not go into it
    house.projects.every[-1] = ProjectChoice(first["project_id"], "Something", "work")
    await house.arrive("m4", "t")
    await house.turn(6 * MIN)
    assert house.projects.lands[-1].project_id is None


async def test_a_correction_never_leads_to_what_is_gone(house: House):
    house.domains.every.append(Domain("old", "Old"))
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    await house.sorting.learn(HIM, r["id"], house.now, domain_id="old", project_id="p-grant")
    await house.sorting.learn(HIM, r["id"], house.now, domain_id="old", project_id="p-grant")
    assert len(await house.rows("SELECT * FROM sort_examples WHERE active=1")) == 1
    house.domains.every.pop()
    house.projects.every.clear()
    await house.arrive("m2")
    await house.turn(6 * MIN)
    [x] = house.sorter.batches[-1].corrections
    assert (x["domain_id"], x["project_id"]) == (None, None)


async def test_what_rings_for_less_cannot_use_up_the_night(house: House):
    kinds(house, "now")
    for n in range(alerts.MAX_A_DAY + 1):
        await house.arrive(f"m{n}")
        await house.turn(6 * MIN)
    kinds(house, "night")
    await house.arrive("urgent")
    await house.turn(6 * MIN)
    assert [(n["class"], n["critical"]) for n in await notices(house)][-2:] == [
        ("digest", 0),
        ("now", 1),
    ]
