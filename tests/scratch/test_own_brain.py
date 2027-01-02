"""Item 11: what the router is told about each, what it scores, and a correction measured on notes held back."""

from __future__ import annotations

from hub.scratch.router import Lesson, Question
from hub.sorter.session import SorterDown
from scripts import router_replay
from scripts.router_cases import CASES
from tests.console.test_console import HX, login
from tests.scratch.conftest import HIM, answer
from tests.scratch.test_chain import LATER, NOW, sql

TRIAL = "/dashboard/board/trial"


async def told(pad) -> dict[str, str]:
    return {w.key: w.what for w in await pad.who()}


async def blank_team_with_a_project(pad) -> None:
    await sql(pad, "UPDATE teams SET purpose='' WHERE id='build'")
    await sql(
        pad,
        "INSERT INTO goals(id, title, status, team_id, created_at, updated_at)"
        " VALUES ('g1','The booking page','active','build','','')",
    )


async def test_a_team_without_a_sentence_gets_one_from_what_is_written(pad):
    await blank_team_with_a_project(pad)
    assert (await told(pad))["team:build"] == "Suggested: works on The booking page."
    await sql(pad, "UPDATE teams SET purpose='builds the hub' WHERE id='build'")
    assert (await told(pad))["team:build"] == "builds the hub"


async def test_ayman_changes_the_sentence_where_the_rules_stand_also_with_sorting_off(pad):
    await blank_team_with_a_project(pad)
    await sql(pad, "INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
    c = await login(pad.hub)
    page = (await c.get(TRIAL)).text
    assert 'data-qa="router-who"' in page and "suggested" in page and "The booking page" in page
    assert f'href="{TRIAL}"' in (await c.get("/dashboard/setup")).text
    head = {**HX, "X-CSRF-Token": c.cookies.get("hub_csrf") or ""}
    for key, said in (
        ("team:build", "builds the booking site"),
        ("agent:solo", "keeps the figures"),
    ):
        r = await c.post("/dashboard/board-trial/purpose", data={"key": key, "text": said}, headers=head)  # fmt: skip
        assert r.status_code == 200, r.text
    got = await told(pad)
    assert (got["team:build"], got["agent:solo"]) == (
        "builds the booking site",
        "keeps the figures",
    )


async def test_a_question_back_counts_as_not_decided(pad):
    pad.haiku.says = [answer()]
    await pad.add(HIM, "one", NOW)
    await pad.turn(LATER)
    assert await pad.score(LATER) == (1, 1)
    pad.haiku.says = [answer(sure=False)]
    await pad.add(HIM, "two", NOW)
    await pad.turn(LATER)
    assert await pad.score(LATER) == (1, 2)
    route = next(r for n in await pad.notes(LATER) for r in n.routes if r.state == "ask")
    await pad.choose(HIM, route.id, "team:build", LATER)
    assert await pad.score(LATER) == (1, 2)  # answered, it is still one it did not decide


async def test_the_forty_notes_are_held_back_from_the_corrections():
    forty = [note for _, _, notes in CASES.values() for note in notes]
    learned = router_replay.lessons()
    assert len(forty) == 40 == len(set(forty))
    assert not {x.about for x in learned} & set(forty)

    class Follows:
        """Right only where the nearest correction is of the note's kind."""

        async def ask(self, q: Question) -> list:
            first: Lesson | None = q.lessons[0] if q.lessons else None
            return [answer(to=first.chosen if first else None, sure=bool(first))]

    assert (await router_replay.replay(Follows(), []))["asked"] == 40
    after = await router_replay.replay(Follows(), learned)
    assert after["asked"] == 0 and after["right"] > 20


async def stored(pad, table: str, who: str) -> str:
    return (await pad.hub.db.fetchone(f"SELECT purpose AS p FROM {table} WHERE id=?", (who,)))[
        "p"
    ] or ""  # noqa: S608


async def test_save_with_nothing_typed_writes_nothing_and_never_cuts_a_sentence(pad):
    long = "builds the booking site. " * 30 + "Never send to a customer."
    await sql(pad, "INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
    await sql(pad, "UPDATE teams SET purpose=? WHERE id='build'", long)
    await sql(pad, "UPDATE agents SET purpose=? WHERE id='solo'", long)
    c = await login(pad.hub)
    page = (await c.get(TRIAL)).text
    assert page.count(f'value="{long}"') == 2 and 'maxlength="2000"' in page
    head = {**HX, "X-CSRF-Token": c.cookies.get("hub_csrf") or ""}

    async def save(key: str, text: str, was: str) -> None:
        data = {"key": key, "text": text, "was": was}
        r = await c.post("/dashboard/board-trial/purpose", data=data, headers=head)
        assert r.status_code == 200 and "Not saved" not in r.text, r.text

    await save("team:build", long, long)
    await save("agent:solo", long, long)
    assert (await stored(pad, "teams", "build"), await stored(pad, "agents", "solo")) == (
        long,
        long,
    )
    assert all(len(w.what) <= 400 for w in await pad.who())
    await save("team:build", long + " Ask first.", long)
    assert await stored(pad, "teams", "build") == long + " Ask first."
    # a page that is older than the sentence: nothing typed on it, so the newer one stays
    await save("team:build", long, long)
    assert await stored(pad, "teams", "build") == long + " Ask first."


async def test_save_on_an_untouched_suggestion_keeps_it_following_the_projects(pad):
    await blank_team_with_a_project(pad)
    await sql(pad, "INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
    c = await login(pad.hub)
    head = {**HX, "X-CSRF-Token": c.cookies.get("hub_csrf") or ""}
    shown = "works on The booking page"
    data = {"key": "team:build", "text": shown, "was": shown}
    r = await c.post("/dashboard/board-trial/purpose", data=data, headers=head)
    assert r.status_code == 200 and await stored(pad, "teams", "build") == ""


async def test_a_measurement_without_haiku_is_not_a_result(capsys):
    class Down:
        async def ask(self, q: Question) -> list:
            raise SorterDown("limit")

    got = await router_replay.replay(Down(), [])
    assert (got["failed"], got["asked"]) == (40, 0)
    assert "not a result" in router_replay.line("before", got)
    assert "not a result" not in router_replay.line(
        "x", {"right": 37, "asked": 1, "wrong": 0, "failed": 2}
    )
