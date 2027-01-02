"""NIGHT item 26, About you: one thing agents know is changed or removed where it stands and can be undone; a name on a list is
added or removed without retyping the list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.facts import service as facts
from tests.console.test_board_settings import put
from tests.console.test_console import HX, login

pytestmark = pytest.mark.asyncio
HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")


async def press(c, what: str, **data) -> str:
    r = await c.post("/dashboard/board-do/" + what, data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="board-root"' in r.text and "style=" not in r.text and "<script" not in r.text
    return r.text


class Forms(HTMLParser):
    """What each of the page's forms would send: its fields as they stand, and its buttons."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self.form: dict | None = None
        self.select = ""
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self.form = {"to": a.get("hx-post", ""), "data": {}, "buttons": []}
            self.forms.append(self.form)
        if self.form is None:
            return
        if tag == "input" and a.get("name") and a.get("type") not in ("checkbox", "radio"):
            had = self.form["data"].get(a["name"])
            many = a["name"] == "entries" and had is not None
            self.form["data"][a["name"]] = (
                [*([had] if isinstance(had, str) else had or []), a.get("value", "")]
                if many
                else a.get("value", "")
            )
        elif tag == "select":
            self.select = a["name"]
        elif tag == "option" and (self.select not in self.form["data"] or "selected" in a):
            self.form["data"][self.select] = a.get("value", "")
        elif tag == "button":
            self.form["buttons"].append(a)

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None


def form(page: str, what: str, to: str, **holds) -> dict:
    """The fields of the one form that posts to `what` and holds these values; `to`: the button pressed."""
    found = [
        f for f in Forms(page).forms
        if f["to"].endswith("/board-do/" + what) and all(f["data"].get(k) == v for k, v in holds.items())
        and (not to or f["data"].get("to") == to or any(b.get("value") == to for b in f["buttons"]))
    ]  # fmt: skip
    assert len(found) == 1, (what, to, holds, found)
    data = dict(found[0]["data"])
    for b in found[0]["buttons"]:
        if to and b.get("value") == to:
            data[b["name"]] = to
    return data


async def test_the_rows_own_forms_change_remove_and_keep_the_end_date(hub):
    await put(hub, "board_mode", "on")
    await put(hub, facts.MODE_KEY, "on")
    cfg = facts.Config(mode="on", tz="America/Chicago")
    now = datetime.now(UTC)
    await facts.add_subject(hub.db, HIM, "Blue Kite", "venture", [], now)
    for req in (
        facts.Remember("Blue Kite", "status", "live", facts.Category.VENTURE),
        facts.Remember(
            facts.OWNER,
            "location",
            "Lisbon",
            facts.Category.TEMPORARY,
            valid_to=now + timedelta(days=9),
        ),
    ):
        assert (await facts.remember(hub.db, HIM, req, now, cfg)).result == "saved"
    c = await login(hub)
    page = (await c.get("/dashboard/board/about")).text
    change = form(page, "fact", "change", attribute="status")
    said = await press(c, "fact", **change | {"value": "paused"})
    assert "Blue Kite is paused." in said
    away = form(page, "fact", "change", attribute="location")
    assert away["until"] and away["value"] == "Lisbon"
    said = await press(c, "fact", **away | {"value": "Porto"})
    assert "Away: Porto until " in said  # the end date is still there
    assert form(said, "fact", "change", attribute="location")["until"] == away["until"]
    said = await press(c, "fact", **form(said, "fact", "remove", attribute="status"))
    assert (
        "Blue Kite is paused."
        not in said.split('data-qa="board-facts"')[1].split("Saved lately")[0]
    )
    await press(c, "list", name="named", entries="dana@kite.example")
    page = (await c.get("/dashboard/board/about")).text
    add = next(
        f["data"]
        for f in Forms(page).forms
        if f["to"].endswith("/list") and f["data"].get("name") == "named" and "add" in f["data"]
    )
    said = await press(c, "list", **add | {"add": "lee@kite.example"})
    assert (
        'aria-label="Remove lee@kite.example"' in said
        and 'aria-label="Remove dana@kite.example"' in said
    )
    page = (await c.get("/dashboard/board/about")).text
    drop = next(
        f["data"] for f in Forms(page).forms
        if any(b.get("aria-label") == "Remove dana@kite.example" for b in f["buttons"])
    )  # fmt: skip
    said = await press(c, "list", **drop)
    assert 'aria-label="Remove lee@kite.example"' in said and "Remove dana@kite.example" not in said


async def test_a_thing_is_changed_removed_and_brought_back_where_it_stands(hub):
    await put(hub, "board_mode", "on")
    await put(hub, facts.MODE_KEY, "on")
    cfg = facts.Config(mode="on", tz="America/Chicago")
    await facts.add_subject(hub.db, HIM, "Blue Kite", "venture", [], datetime.now(UTC))
    out = await facts.remember(hub.db, HIM, facts.Remember("Blue Kite", "status", "live", facts.Category.VENTURE), datetime.now(UTC), cfg)  # fmt: skip
    assert out.result == "saved", out
    c = await login(hub)
    page = (await c.get("/dashboard/board/about")).text
    assert "Blue Kite is live." in page and 'aria-label="Remove: Blue Kite is live."' in page
    said = await press(
        c, "fact", subject="Blue Kite", attribute="status", to="change", value="paused", at="fact-0"
    )
    assert "Blue Kite is paused." in said and 'data-at="fact-0"' in said
    said = await press(c, "fact", subject="Blue Kite", attribute="status", to="remove")
    assert 'data-qa="board-known"' not in said and "Removed. Undo it under Saved lately." in said
    change = said.split('name="change_id" value="')[1].split('"')[0]
    assert "Blue Kite is paused." in await press(c, "undo", change_id=change)
    assert "no longer there" in await press(
        c, "fact", subject="Nobody", attribute="status", to="remove"
    )


async def test_a_name_is_added_and_removed_without_retyping_the_list(hub):
    await put(hub, "board_mode", "on")
    c = await login(hub)
    await press(c, "list", name="named", entries="dana@kite.example", add="lee@kite.example")
    page = (await c.get("/dashboard/board/about")).text
    assert 'placeholder="like pat@example.com"' in page  # "Named people" takes addresses
    assert (
        'aria-label="Remove dana@kite.example"' in page
        and 'aria-label="Remove lee@kite.example"' in page
    )
    said = await press(
        c, "list", name="named", entries="lee@kite.example"
    )  # what Dana's Remove sends
    assert (
        'aria-label="Remove lee@kite.example"' in said
        and 'aria-label="Remove dana@kite.example"' not in said
    )
    said = await press(c, "list", name="named", entries="lee@kite.example", add="not an address")
    assert (
        "is not a mail address" in said and 'value="not an address"' in said
    )  # what was typed stays


async def test_every_stored_fact_is_listed_and_a_noticed_one_takes_one_yes(hub):
    await put(hub, "board_mode", "on")
    await put(hub, facts.MODE_KEY, "on")
    cfg = facts.Config(mode="on", tz="America/Chicago")
    now = datetime.now(UTC)
    await facts.add_subject(hub.db, HIM, "Blue Kite", "venture", [], now)
    for attribute, value in (("status", "live"), ("stage", "first sales"), ("place", "Austin")):
        out = await facts.remember(hub.db, HIM, facts.Remember("Blue Kite", attribute, value, facts.Category.VENTURE), now, cfg)  # fmt: skip
        assert out.result == "saved", out
    c = await login(hub)
    page = (await c.get("/dashboard/board/about")).text
    assert "Blue Kite · stage: first sales." in page and "Blue Kite · place: Austin." in page
    assert 'data-qa="board-group">Blue Kite</h3>' in page
    said = await press(
        c,
        "fact",
        **form(page, "fact", "change", attribute="stage") | {"value": "growing", "at": "x"},
    )
    assert "Blue Kite · stage: growing." in said
    # what an agent picked up is offered, and one yes makes it a fact
    async with hub.db.write() as w:
        await w.execute(
            "INSERT INTO facts(id, subject_id, attribute, value, category, kind, source, state, said_by, said_at, created_at)"
            " SELECT 'claim1', subject_id, 'partner', 'Dana', category, kind, 'guess', 'claim', 'jarvis', ?, ? FROM facts WHERE attribute='stage' AND state='current'",
            (facts.iso(now), facts.iso(now)),
        )
    page = (await c.get("/dashboard/board/about")).text
    assert 'data-qa="board-noticed"' in page and 'aria-label="Yes: Blue Kite · partner: Dana."' in page  # fmt: skip
    said = await press(c, "fact", **form(page, "fact", "change", attribute="partner"))
    assert 'data-qa="board-noticed"' not in said and "Blue Kite · partner: Dana." in said


async def test_with_nothing_saved_the_hubs_own_names_are_offered_one_tap_each(hub):  # noqa: F811
    await put(hub, "board_mode", "on")
    c = await login(hub)
    at = "2026-01-01T00:00:00.000Z"
    async with hub.db.write() as w:
        await w.execute("INSERT INTO domains(id, name, created_at, updated_at) VALUES ('d1', 'Blue <Kite>', ?, ?)", (at, at))  # fmt: skip
    assert await hub.db.fetchone("SELECT 1 FROM facts") is None
    page = (await c.get("/dashboard/board/about")).text
    assert 'data-qa="board-offers"' in page and "Blue &lt;Kite&gt;" in page
    assert (
        await hub.db.fetchone("SELECT 1 FROM fact_subjects WHERE kind='venture'") is None
    )  # nothing without the tap
    r = await c.post(
        "/dashboard/board-do/subject", data={"name": "Blue <Kite>", "kind": "venture"}, headers=HX
    )
    assert r.status_code == 200 and 'aria-label="Keep Blue' not in r.text
    assert await hub.db.fetchone("SELECT 1 FROM fact_subjects WHERE kind='venture'") is not None
    # kept is counted and seen, right after the tap and after a reload
    for said in (r.text, (await c.get("/dashboard/board/about")).text):
        box = said.split('data-qa="board-facts"')[1].split('data-qa="board-offers"')[0].split("Saved lately")[0]  # fmt: skip
        assert (
            'data-qa="board-kept"' in box
            and "Blue &lt;Kite&gt;" in box
            and "Nothing yet" not in box
        )
        assert "1 thing agents know about you" in said
