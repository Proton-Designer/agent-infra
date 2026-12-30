"""BOARD A: domains, owners and categories (hub/domains/service.py)."""

from __future__ import annotations

import json
import shutil

import pytest

from hub.auth.deps import AuthContext
from hub.db import migrate as migrations
from hub.db.conn import Database
from hub.domains import service as d
from hub.domains.mode import board_mode
from hub.domains.service import Owner
from hub.rooms.errors import HubError
from tests.at_once import at_once
from tests.domains.conftest import HIM, NOW, agent, count, team

ATLAS, SAGE, ME = Owner("agent", "atlas"), Owner("agent", "sage"), Owner("me", "ayman")
TABLES = ("domains", "domain_owners", "board_categories", "audit_log")


async def seeded(db: Database) -> dict[str, d.Domain]:
    await d.ensure_seeded(db, "shadow", NOW)
    async with db.write() as c:
        return {x.name: x for x in await d.tree(c)}


async def test_off_writes_nothing_and_hub_state_overrides_the_setting(db):
    before = [await count(db, t) for t in (*TABLES, "hub_state")]
    await d.ensure_seeded(db, "off", NOW)
    assert [await count(db, t) for t in (*TABLES, "hub_state")] == before
    assert await board_mode(db, "off") == "off" and await board_mode(db, "nonsense") == "off"
    async with db.write() as c:
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")  # fmt: skip
    assert await board_mode(db, "off") == "on"


async def test_the_starting_content_comes_once_and_what_he_deletes_stays_gone(db):
    got = await seeded(db)
    assert [x.path for x in got.values()] == [
        "School", "Work", "Business", "Business › Tenure", "Business › Yuen AI", "Business › Brew Grit",
        "Agent Hub", "Personal",
    ]  # fmt: skip
    assert all(x.description and not x.owners and not x.auto for x in got.values())
    async with db.write() as c:
        cats = await d.categories(c)
    assert [(x.name, x.effect, x.builtin, x.values) for x in cats] == [
        ("Important senders", "now", "critical", ()), ("Important people", "board", "named", ()),
        ("Critical words", "night", "words", ()),
    ]  # fmt: skip
    await d.remove_domain(db, HIM, got["Business"].id)
    assert "Business" not in (names := await seeded(db)) and "Tenure" not in names
    for x in names.values():
        await d.remove_domain(db, HIM, x.id)
    assert await seeded(db) == {}


async def test_seeding_twice_at_once_makes_one_of_each(db):
    got = await at_once(db, d.ensure_seeded(db, "on", NOW), d.ensure_seeded(db, "on", NOW))
    assert got == [None, None]
    assert await count(db, "domains") == 8 and await count(db, "board_categories") == 3


async def test_a_database_from_before_the_tables_migrates(tmp_path, monkeypatch):
    old = tmp_path / "sql"
    old.mkdir()
    for p in migrations.MIGRATIONS_DIR.glob("*.sql"):
        if int(p.name.split("_")[0]) < 80:
            shutil.copy(p, old)
    db = await Database.open(str(tmp_path / "old.db"))
    try:
        with monkeypatch.context() as m:
            m.setattr(migrations, "MIGRATIONS_DIR", old)
            await migrations.migrate(db)
        async with db.write() as c:
            await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('collect_critical_words','[\"board meeting\"]','')")  # fmt: skip
        assert 80 in await migrations.migrate(db)
        await d.ensure_seeded(db, "shadow", NOW)
        async with db.write() as c:
            assert (await d.categories(c))[2].values == ("board meeting",)
            assert len(await d.tree(c)) == 8
    finally:
        await db.close()


async def test_a_part_beats_its_domain_and_nobody_is_not_the_same_as_the_domain(db):
    got = await seeded(db)
    top, part = got["Business"].id, got["Tenure"].id

    async def of(i: str | None) -> tuple[Owner, ...]:
        async with db.write() as c:
            return await d.owners_of(c, i)

    assert await of(part) == () and await of(None) == () and await of("nothing") == ()
    await d.set_owners(db, HIM, top, [SAGE], NOW)
    assert await of(part) == (SAGE,) == await of(top)
    await d.set_owners(db, HIM, part, [ATLAS, ME], NOW)
    assert await of(part) == (ATLAS, ME)
    await d.set_owners(db, HIM, part, [], NOW)  # his choice: nobody, although Business has one
    assert await of(part) == ()
    await d.set_owners(db, HIM, part, None, NOW)
    assert await of(part) == (SAGE,)
    await d.set_owners(db, HIM, top, [], NOW)  # a domain with nobody is not decided
    assert await of(top) == ()
    async with db.write() as c:
        assert top not in await d.own_lists(c)
    await d.set_owners(db, HIM, d.REST, [ATLAS], NOW)
    assert await of(None) == (ATLAS,)


async def test_who_is_asked_and_who_is_offered(db):
    await agent(db, "gone", revoked_at="2027-01-01T00:00:00.000Z")
    await agent(db, "old", expires_at="2027-01-02T00:00:00.000Z")
    await agent(db, "far", trust_tier="external")
    await agent(db, "temp", lifecycle="session")
    await team(db, "crew", "lead")
    await team(db, "nolead", None)
    await team(db, "over", "lead", "archived")
    async with db.write() as c:
        offered = [(x.kind, x.id) for x in await d.choices(c, NOW)]
        asked = await d.agents_for(
            c,
            [ME, Owner("agent", "gone"), Owner("team", "crew"), SAGE, Owner("agent", "lead"),
             Owner("team", "nolead"), Owner("team", "over"), Owner("agent", "old")],
            NOW,
        )  # fmt: skip
    assert offered == [
        ("me", "ayman"), ("agent", "atlas"), ("agent", "lead"), ("agent", "sage"), ("team", "crew"),
        ("team", "nolead"),
    ]  # fmt: skip
    assert asked == ["lead", "sage"]


async def test_presses_work_out_the_new_list(db):
    got = await seeded(db)
    top, part = got["Business"].id, got["Tenure"].id

    async def press(i: str, op: d.Op, who: Owner | None = None) -> tuple[Owner, ...]:
        await d.change_owners(db, HIM, i, op, who, NOW)
        async with db.write() as c:
            return await d.owners_of(c, i)

    assert await press(top, "add", SAGE) == (SAGE,)
    assert await press(top, "add", SAGE) == (SAGE,)
    assert await press(part, "own") == (SAGE,)  # unticking "Same as": starts from what it had
    assert await press(part, "add", ATLAS) == (SAGE, ATLAS)
    assert await press(part, "lead", ATLAS) == (ATLAS, SAGE)
    assert await press(part, "remove", ATLAS) == (SAGE,)
    assert await press(part, "same") == (SAGE,)
    # an untick from a page that is out of date: the part stays "same as", it does not end up with nobody
    assert await press(part, "remove", SAGE) == (SAGE,)
    async with db.write() as c:
        assert part not in await d.own_lists(c)
    assert await press(part, "add", ATLAS) == (ATLAS,)  # ticking on "same as" chooses others
    for i, op, who in ((top, "same", None), (top, "lead", ME), (top, "add", None)):
        with pytest.raises(HubError):
            await press(i, op, who)  # type: ignore[arg-type]


async def test_only_what_the_menu_offers_can_be_ticked_and_a_gone_one_can_be_unticked(db):
    got = await seeded(db)
    top = got["School"].id
    bad = [Owner("agent", "nobody"), Owner("me", "atlas"), Owner("team", "atlas"), Owner("agent", "ayman")]  # fmt: skip
    for o in bad:
        with pytest.raises(HubError):
            await d.set_owners(db, HIM, top, [o], NOW)
    with pytest.raises(HubError):
        await d.set_owners(db, HIM, "nothing", [ATLAS], NOW)
    await d.set_owners(db, HIM, top, [ATLAS, SAGE, ATLAS], NOW)
    async with db.write() as c:
        await c.execute("UPDATE agents SET revoked_at='2027-01-01T00:00:00.000Z' WHERE id='atlas'")
    await d.change_owners(db, HIM, top, "lead", SAGE, NOW)  # the gone one may stay
    async with db.write() as c:
        assert await d.owners_of(c, top) == (SAGE, ATLAS)
    await d.add_domain(db, HIM, "Lab", NOW, parent_id=top)
    async with db.write() as c:
        lab = next(x.id for x in await d.tree(c) if x.name == "Lab")
    await d.change_owners(db, HIM, lab, "own", None, NOW)  # copying its domain's, one of them gone
    async with db.write() as c:
        assert await d.owners_of(c, lab) == (SAGE, ATLAS)
    await d.change_owners(db, HIM, top, "remove", ATLAS, NOW)
    with pytest.raises(HubError):
        await d.change_owners(db, HIM, top, "add", ATLAS, NOW)


async def test_two_presses_at_once_both_count(db):
    got = await seeded(db)
    top = got["School"].id
    res = await at_once(
        db,
        d.change_owners(db, HIM, top, "add", ATLAS, NOW),
        d.change_owners(db, HIM, top, "add", SAGE, NOW),
    )
    assert res == [None, None]
    async with db.write() as c:
        assert set(await d.owners_of(c, top)) == {ATLAS, SAGE}


async def test_two_writers_of_one_name_make_one(db):
    got = await seeded(db)
    res = await at_once(db, d.add_domain(db, HIM, "Garden", NOW), d.add_domain(db, HIM, "GARDEN", NOW))  # fmt: skip
    assert sorted(isinstance(x, HubError) for x in res) == [False, True]
    top = got["Business"].id
    res = await at_once(
        db,
        d.add_domain(db, HIM, "Kite", NOW, parent_id=top),
        d.add_domain(db, HIM, "kite", NOW, parent_id=top),
    )
    assert sorted(isinstance(x, HubError) for x in res) == [False, True]
    res = await at_once(
        db,
        d.change_entry(db, HIM, await category(db, "words"), "add", "demo day", NOW),
        d.change_entry(db, HIM, await category(db, "words"), "add", "board meeting", NOW),
    )
    assert sorted(res) == [1, 2]


async def category(db: Database, builtin: str) -> str:
    async with db.write() as c:
        return next(x.id for x in await d.categories(c) if x.builtin == builtin)


async def test_names_are_cleaned_and_compared_without_case(db):
    got = await seeded(db)
    new = await d.add_domain(db, HIM, "  Gar‮den​ \n\t Plot\x00 ", NOW, description="a​b")  # fmt: skip
    async with db.write() as c:
        made = next(x for x in await d.tree(c) if x.id == new)
    assert (made.name, made.description) == ("Garden Plot", "ab")
    for bad in ("", "​‮", "x" * 61, "work", "WORK", "Ｗｏｒｋ", "Wo​rk", "A › B"):
        with pytest.raises(HubError):
            await d.add_domain(db, HIM, bad, NOW)
        with pytest.raises(HubError):
            await d.edit_domain(db, HIM, new, NOW, name=bad)
    with pytest.raises(HubError):
        await d.edit_domain(db, HIM, new, NOW, description="x" * 201)
    with pytest.raises(HubError):  # parts have no parts
        await d.add_domain(db, HIM, "Deeper", NOW, parent_id=got["Tenure"].id)
    await d.add_domain(db, HIM, "Work", NOW, parent_id=got["Business"].id)  # a part may share it
    await d.edit_domain(db, HIM, new, NOW, name="garden plot")  # its own name, another case


async def test_removing_a_domain_takes_its_parts_and_their_owners(db):
    got = await seeded(db)
    await d.set_owners(db, HIM, got["Business"].id, [SAGE], NOW)
    await d.set_owners(db, HIM, got["Tenure"].id, [ATLAS], NOW)
    await d.set_owners(db, HIM, d.REST, [ATLAS], NOW)
    assert await d.remove_domain(db, HIM, got["Business"].id) == 4
    assert await count(db, "domains") == 4 and await count(db, "domain_owners") == 1


async def test_categories(db):
    await seeded(db)
    senders = await category(db, "critical")
    await d.change_entry(db, HIM, senders, "add", "@Bank.Example.COM", NOW)
    row = await db.fetchone("SELECT value FROM hub_state WHERE key='collect_critical_senders'")
    assert json.loads(row["value"]) == ["bank.example.com"]  # where the collectors read it
    with pytest.raises(HubError, match="not a mail address"):
        await d.change_entry(db, HIM, senders, "add", "not an address", NOW)
    assert await d.change_entry(db, HIM, senders, "remove", "bank.example.com", NOW) == 0

    new = await d.add_category(db, HIM, "Deadlines", "exams, due dates", "now", NOW)
    await d.change_entry(db, HIM, new, "add", "final  no​tice", NOW)
    await d.change_entry(db, HIM, new, "add", "FINAL NOTICE", NOW)
    await d.set_effect(db, HIM, new, "digest")
    async with db.write() as c:
        mine = (await d.categories(c))[-1]
    assert (mine.effect, mine.values, mine.builtin) == ("digest", ("final notice",), None)
    for call in (
        d.add_category(db, HIM, "deadlines", "", "now", NOW),
        d.add_category(db, HIM, "Other", "", "shout", NOW),
        d.set_effect(db, HIM, new, "shout"),
        d.remove_category(db, HIM, senders),
        d.change_entry(db, HIM, new, "add", "x" * 81, NOW),
        d.change_entry(db, HIM, "nothing", "add", "x", NOW),
    ):
        with pytest.raises(HubError):
            await call
    await d.remove_category(db, HIM, new)
    assert await count(db, "board_categories") == 3


async def test_the_clash_setting(db):
    async with db.write() as c:
        assert await d.clash(c) == "first"
    await d.set_clash(db, HIM, "ask", NOW)
    async with db.write() as c:
        assert await d.clash(c) == "ask"
    with pytest.raises(HubError):
        await d.set_clash(db, HIM, "both", NOW)


async def test_only_ayman_writes_and_the_audit_holds_no_words(db):
    got = await seeded(db)
    top = got["School"].id
    cat = await category(db, "words")
    pal = AuthContext("atlas", "sdk_worker", "owner", "permanent", None, frozenset({"admin"}), "t")
    connector = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t", door_id="x")  # fmt: skip
    tree = await seeded(db)
    for who in (pal, connector):
        for call in (
            d.add_domain(db, who, "Zebraquartz", NOW),
            d.edit_domain(db, who, top, NOW, name="Zebraquartz"),
            d.remove_domain(db, who, top),
            d.set_auto(db, who, top, True, NOW),
            d.set_owners(db, who, top, [ATLAS], NOW),
            d.change_owners(db, who, top, "add", ATLAS, NOW),
            d.set_clash(db, who, "ask", NOW),
            d.add_category(db, who, "Zebraquartz", "", "now", NOW),
            d.remove_category(db, who, cat),
            d.set_effect(db, who, cat, "now"),
            d.change_entry(db, who, cat, "add", "Zebraquartz", NOW),
        ):
            with pytest.raises(HubError) as e:
                await call
            assert e.value.status_code == 403
    assert await seeded(db) == tree and await count(db, "domain_owners") == 0
    new = await d.add_domain(db, HIM, "Zebraquartz", NOW, description="Zebraquartz")
    await d.set_auto(db, HIM, new, True, NOW)
    await d.change_entry(db, HIM, cat, "add", "zebraquartz", NOW)
    async with db.write() as c:
        assert next(x for x in await d.tree(c) if x.id == new).auto
    rows = await db.fetchall("SELECT action, target, detail FROM audit_log")
    assert "board.domain.add" in {r["action"] for r in rows}
    assert "zebraquartz" not in json.dumps([dict(r) for r in rows]).lower()
