"""BOARD B: every press of the new Home does what it says, once, on what he saw, and says why when it does not."""

# ruff: noqa: F811 (the `c` fixture is imported and then named by each test)

from __future__ import annotations

import html as html_lib
import re
from typing import Any

import httpx
import pytest

from hub.projects import service as projects
from tests.console.test_console import HX
from tests.console.test_home_next import (  # noqa: F401 (the `c` fixture)
    URL,
    c,
    get,
    hidden,
    panel,
    plain,
    project,
    question,
    rows,
)
from tests.delivery.conftest import add_message

PANEL = {**HX, "X-Home-Panel": "1"}


async def press(
    c: httpx.AsyncClient,
    path: str,
    data: dict[str, Any],
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    r = await c.post(f"{URL}/{path}", data=data, headers=headers or HX)
    assert r.status_code == status, (path, r.status_code, plain(r.text)[:600])
    assert "style=" not in r.text
    return r


def undo_of(r: httpx.Response) -> str:
    return hidden(r.text[r.text.index('id="hx-toast"') :])["change"]


def in_panel(r: httpx.Response) -> bool:
    return r.headers.get("hx-retarget") == "#hx-panel" and 'id="hx-panel"' in r.text


def seen_of(page: str, key: str) -> dict[str, str]:
    """The fields of the form that says what he saw of `key`."""
    for form in re.findall(r"<form\b.*?</form>", page, re.S):
        got = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
        if got.get("key") == key and "seen" in got:
            return {"key": key, "seen": got["seen"]}
    raise AssertionError(f"no stamped form for {key}")


async def more(hub, sender: str) -> None:
    lo, hi = sorted(("ayman", sender))
    await add_message(hub, sender, room=f"dm:{lo}:{hi}", body="And one more.")


async def card(hub, title: str, **kw: Any) -> str:
    from tests.console.test_needs_card import card_task

    return await card_task(hub, title, **kw)


async def test_the_task_buttons_act_on_what_he_saw(hub, c):
    from tests.console.test_needs_card import setup

    await setup(hub)
    review = await card(hub, "Three briefs", state="review", poster="ayman")
    do = await card(hub, "Sign in", reason="Sign in once on the Mac.")
    old = hidden(await panel(c, f"task:{do}"), task_id=do)

    ok = hidden(await panel(c, f"task:{review}"), task_id=review)
    r = await press(c, "act", ok | {"action": "approve", "note": ""}, headers=PANEL)
    assert f"task:{review}" not in rows(r.text)

    async with hub.db.write() as cx:  # the task says something else now
        await cx.execute("UPDATE task_blockers SET reason='Another step.' WHERE task_id=?", (do,))
        await cx.execute("UPDATE tasks SET updated_at='2099-01-01T00:00:00.000Z' WHERE message_id=?", (do,))  # fmt: skip
    r = await press(c, "act", old | {"action": "done", "note": "did it"}, 409, headers=PANEL)  # fmt: skip
    assert in_panel(r) and "Not done:" in plain(r.text) and "Another step." in plain(r.text)
    assert f"task:{do}" in rows(await get(c, "/body"))


async def test_one_tap_answers_the_question(hub, c):
    ask = await question(hub)
    p = await panel(c, f"ask:{ask}")
    assert hidden(p, ask_id=ask)
    r = await press(c, "answer", {"ask_id": ask, "choice": "1"}, headers=PANEL)
    assert "Answer sent." in plain(r.text) and f"ask:{ask}" not in rows(r.text)
    row = await hub.db.fetchone("SELECT answered_at FROM owner_asks WHERE id=?", (ask,))
    assert row["answered_at"]
    r = await press(c, "answer", {"ask_id": ask, "choice": "0"}, 409, headers=PANEL)
    assert in_panel(r)


async def test_his_own_words_leave_the_question_open(hub, c):
    ask = await question(hub)
    key = f"ask:{ask}"
    form = seen_of(await panel(c, key), key)
    r = await press(c, "reply", form | {"text": "What does it cost?"}, headers=PANEL)
    assert "Sent." in plain(r.text)
    row = await hub.db.fetchone("SELECT answered_at FROM owner_asks WHERE id=?", (ask,))
    assert row["answered_at"] is None and key in rows(await get(c, "/body"))
    got = await hub.db.fetchone("SELECT sender_id, body FROM messages ORDER BY rowid DESC LIMIT 1")
    assert got["sender_id"] == "ayman" and "What does it cost?" in got["body"]
    r = await press(c, "reply", form | {"text": "  "}, 422)
    assert in_panel(r) and "Not sent: write something first" in plain(r.text)


async def test_a_reply_to_an_agents_messages_clears_the_row(hub, c):
    from tests.console.test_calm import dm

    await hub.make("pal")
    await dm(hub, "pal", 2, make=False)
    old = seen_of(await panel(c, "agent:pal"), "agent:pal")
    await more(hub, "pal")  # something new since he looked
    r = await press(c, "reply", old | {"text": "Thanks"}, 409)
    assert in_panel(r) and 'value="Thanks"' in r.text  # his words are kept
    r = await press(c, "reply", seen_of(r.text, "agent:pal") | {"text": "Thanks"})
    assert "agent:pal" not in rows(r.text) and "Sent." in plain(r.text)


@pytest.mark.guard
async def test_snooze_dismiss_and_dismiss_all(hub, c):
    from tests.console.test_calm import dm

    for who in ("pal", "kit", "bo", "dee"):
        await hub.make(who)
        await dm(hub, who, 1, make=False)

    async def form(key: str) -> dict[str, str]:
        return seen_of(await panel(c, key), key)

    r = await press(c, "snooze", await form("agent:pal") | {"until": "1h"})
    assert "agent:pal" not in rows(r.text) and "agent:kit" in rows(r.text)
    r = await press(c, "done", await form("agent:kit"))
    assert sorted(rows(r.text)) == ["agent:bo", "agent:dee"]
    stale = re.findall(r'name="item" value="(agent:[^"]*)"', r.text)
    assert len(stale) == 2
    items = {"item": [html_lib.unescape(x) for x in stale]}
    await more(hub, "bo")
    r = await press(c, "dismiss-all", items, 409)
    assert "changed since you saw them" in plain(r.text) and rows(r.text) == ["agent:bo"]
    fresh = hidden(await panel(c, "agent:bo"), key="agent:bo")
    r = await press(c, "dismiss-all", {"item": [f"agent:bo|{fresh['seen']}"]})
    assert rows(r.text) == []


async def test_give_takes_an_unowned_project_once(hub, c):
    await project(hub, "P2", "Book the dentist")
    r = await press(c, "give", {"project": "P2", "owner": "agent:atlas"})
    assert "atlas has it now." in plain(r.text) and "assign:P2" not in rows(r.text)
    again = await press(c, "give", {"project": "P2", "owner": "agent:sage"}, 409)
    assert in_panel(again)
    assert [o.id for o in (await projects.get(hub.db, "P2")).owners] == ["atlas"]  # type: ignore[union-attr]
    r = await press(c, "undo", {"change": undo_of(r)})
    assert "Undone." in plain(r.text) and "assign:P2" in rows(r.text)


async def test_owners_domain_done_delete_and_undo(hub, c):
    await project(hub, "P1", "Alpha", owners=("sage",))

    async def now_() -> Any:
        return await projects.get(hub.db, "P1")

    r = await press(
        c,
        "owners",
        {"project": "P1", "op": "add", "owner": "agent:atlas"},
        headers={**HX, "X-Home-Part": "work"},
    )
    assert {o.id for o in (await now_()).owners} == {"sage", "atlas"}
    assert "have it now." in plain(r.text)
    r = await press(c, "owners", {"project": "P1", "op": "remove", "owner": "agent:sage", "panel": "tasks"}, headers={**HX, "X-Home-Part": "work"})  # fmt: skip
    assert 'id="hx-panel"' in r.text and "hx-swap-oob" in r.text
    assert [o.id for o in (await now_()).owners] == ["atlas"]

    dom = await hub.db.fetchone("SELECT id FROM domains WHERE name='Personal'")
    r = await press(
        c, "domain", {"project": "P1", "domain": dom["id"]}, headers={**HX, "X-Home-Part": "work"}
    )
    assert "Saved." in plain(r.text) and (await now_()).domain == "Personal"
    await press(c, "undo", {"change": undo_of(r)}, headers={**HX, "X-Home-Part": "work"})
    assert (await now_()).domain == ""
    r = await press(
        c, "domain", {"project": "P1", "domain": "nope"}, 404, headers={**HX, "X-Home-Part": "work"}
    )
    assert in_panel(r) and "Nothing changed:" in plain(r.text)

    r = await press(
        c, "done-project", {"project": "P1", "to": "done"}, headers={**HX, "X-Home-Part": "work"}
    )
    assert "Marked as done." in plain(r.text) and "Done: 1" in plain(r.text)
    await press(c, "undo", {"change": undo_of(r)}, headers={**HX, "X-Home-Part": "work"})
    assert (await now_()).state == "open"

    r = await press(c, "delete", {"project": "P1"}, headers={**HX, "X-Home-Part": "work"})
    assert "Deleted." in plain(r.text) and 'id="pr-P1"' not in r.text and await now_() is None
    change = undo_of(r)
    r = await press(c, "undo", {"change": change}, headers={**HX, "X-Home-Part": "work"})
    assert 'id="pr-P1"' in r.text and await now_() is not None
    r = await press(c, "undo", {"change": change}, 409, headers={**HX, "X-Home-Part": "work"})
    assert "Not undone:" in plain(r.text)
    r = await press(
        c,
        "done-project",
        {"project": "nope", "to": "done"},
        404,
        headers={**HX, "X-Home-Part": "work"},
    )
    assert in_panel(r)


async def test_a_task_and_a_message_to_the_lead(hub, c):
    await project(hub, "P1", "Alpha", owners=("sage",))
    r = await press(c, "task", {"project": "P1", "title": "Draft the outline"})
    assert "Draft the outline" in plain(r.text) and "hx-swap-oob" in r.text
    assert [t.title for t in await projects.tasks(hub.db, "P1")] == ["Draft the outline"]
    r = await press(c, "task", {"project": "P1", "title": ""}, 422)
    assert in_panel(r) and "Not added:" in plain(r.text)

    r = await press(c, "message", {"project": "P1", "text": "How is it going?"})
    assert "Sent." in plain(r.text) and "How is it going?" in plain(r.text)
    r = await press(c, "message", {"project": "P1", "text": ""}, 422)
    assert in_panel(r) and "Not sent:" in plain(r.text)


async def test_a_new_project(hub, c):
    dom = await hub.db.fetchone("SELECT id FROM domains WHERE name='Personal'")
    words = {"name": "Plant the garden\nTomatoes first.", "domain": dom["id"], "owner": "agent:atlas",
             "due": "2027-03-01", "done_when": "It grows."}  # fmt: skip
    r = await press(c, "project/new", words, headers={**HX, "X-Home-Part": "work"})
    assert "Started. atlas has it." in plain(r.text) and "Plant the garden" in plain(r.text)
    (got,) = await projects.list_projects(hub.db)
    assert got.name == "Plant the garden" and got.done_when == "It grows."
    assert [o.id for o in got.owners] == ["atlas"]
    r = await press(c, "project/new", words, 409, headers={**HX, "X-Home-Part": "work"})
    assert in_panel(r) and "Not started:" in plain(r.text) and "Tomatoes first." in r.text
    r = await press(c, "project/new", {"name": "  "}, 422, headers={**HX, "X-Home-Part": "work"})
    assert in_panel(r)


async def test_on_home_is_the_new_one_and_the_counts_agree(hub, c):
    await project(hub, "P2", "Book the dentist")
    await add_message(hub, "ayman", kind="task", task=True, body="Loose")
    hub.app.state.settings.board = "on"
    page = (await c.get("/dashboard")).text
    assert 'id="hx-root"' in page and rows(page) == ["assign:P2"]
    assert re.search(r'data-count="1"|>1</', page)
    hub.app.state.settings.board = "shadow"
    assert 'id="hx-root"' not in (await c.get("/dashboard")).text
