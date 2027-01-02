"""BOARD F: the Trial tab in a real browser, at laptop and phone width: nothing scrolls sideways, targets are big enough on the
phone, a mark is given by keyboard and the keyboard stays where it was, the switch asks, and the content policy refuses nothing.
With BOARD_SHOTS=<folder> it also takes pictures in light and dark."""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_board_owners_page import AT, key
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SIZES = ((1280, 900, False), (390, 844, True))
LONG = "Anunbrokenwordthatgoesonandonwithoutanyplaceatalltobreakit" * 2


def made_up(con: sqlite3.Connection) -> None:
    """Every kind of row."""
    now = datetime.now(UTC)

    def at(minutes: int) -> str:
        return (now - timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip

    def put(table: str, **row: Any) -> None:
        con.execute(f"INSERT INTO {table}({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))  # noqa: S608  # fmt: skip

    put("hub_state", key="board_mode", value="shadow", updated_at="")
    put("hub_state", key="board_seeded", value="1", updated_at="")
    for n, (ident, parent, name, auto) in enumerate(
        (
            ("school", None, "School", 1),
            ("business", None, "Business", 0),
            ("yuen", "business", "Yuen AI", 0),
            ("personal", None, "Personal", 0),
        )
    ):
        put("domains", id=ident, parent_id=parent, name=name, description="", position=n, auto=auto, created_at="", updated_at="")  # fmt: skip
    for domain in ("school", "business"):
        put("domain_owners", domain_id=domain, position=0, owner_kind="agent", owner_id="pal")
        con.execute("UPDATE domains SET own_owners=1 WHERE id=?", (domain,))
    put("board_categories", id="due", name="Deadlines", what="", effect="now", position=0, created_at="")  # fmt: skip
    for sid, kind, label in (
        ("gmail-personal", "gmail", "Personal Gmail"),
        ("drive", "drive", "Google Drive"),
    ):
        put("sources", id=sid, kind=kind, label=label, account=sid, state="on", collector=sid, created_at="", updated_at="")  # fmt: skip
    for gid, title, agent in (("g1", "Grant report", "pal"), ("g2", "Kitchen repairs", None)):
        put("goals", id=gid, title=title, why="", status="active", brain_refs="[]", created_at=at(9000), updated_at=at(9000), definition_of_done="")  # fmt: skip
        put("project_info", goal_id=gid, updated_at=at(9000))
        if agent:
            put("goal_assignees", goal_id=gid, agent_id=agent)

    def result(n: int, **over: Any) -> None:
        row: dict[str, Any] = {
            "id": f"r{n:02d}", "batch_id": "b", "source_id": "gmail-personal", "thread_id": f"t{n}",
            "outside_ids": json.dumps([f"m{n}"]), "verdict": "task", "domain_id": "school", "project_id": None,
            "new_project": None, "summary": "Asks to hand in the signed form by Friday", "why": "asks for a form",
            "sure": 1, "sender": "Registrar <registrar@example.test>", "at": at(n), "sorted_at": at(n),
        }  # fmt: skip
        put("sort_results", **(row | over))

    result(1, new_project="Signed form", categories='["due"]')
    result(2, domain_id="business", new_project="Supplier quote", summary="A supplier asks which quote to take", sender="Kim")  # fmt: skip
    result(3, sure=0, new_project="Exam seat", summary="The exam room may have changed", sender="")
    result(4, verdict="unclear", domain_id=None, guesses='["school","yuen"]', sure=0, summary="Asks about a talk: class or client?", sender="Alex Rivera")  # fmt: skip
    result(5, project_id="g1", summary="The draft of the report is shared with you", source_id="drive", sender="Sam", domain_id="school")  # fmt: skip
    result(6, verdict="context", project_id="g2", summary="The plumber comes on Tuesday", domain_id="personal", sender="Plumber")  # fmt: skip
    result(7, verdict="skip", domain_id=None, summary="A shop’s weekly offers", why="advertising", sender="Shop News")  # fmt: skip
    result(8, domain_id="yuen", new_project=LONG[:60], summary=LONG[:160], why=LONG[:120], sender=LONG[:120])  # fmt: skip
    for n in range(20, 29):
        result(n, mark="right", marked_at=at(1), new_project="Old one", sorted_at=at(n * 60), at=at(n * 60))  # fmt: skip
    result(29, mark="wrong", marked_at=at(1), domain_id="school", new_project="Wrong one", sorted_at=at(3000), at=at(3000))  # fmt: skip
    put("sort_examples", id="e1", result_id="r29", source_id="gmail-personal", about="x", domain_id="personal", at=at(1))  # fmt: skip
    put("sort_batches", id="b1", state="done", started_at=at(5), lease_until="", conversations=8, result_code="ok", tokens_in=10400, tokens_out=720, seconds=24.0)  # fmt: skip
    put("sort_batches", id="b2", state="failed", started_at=at(6), lease_until="", conversations=1, result_code="timeout", seconds=120.0)  # fmt: skip
    put("sort_queue", source_id="gmail-personal", outside_id="q1", thread_id="q", arrived_at=at(1), queued_at=at(1))  # fmt: skip


def test_the_trial_tab_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="board-trial-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        con = sqlite3.connect(db)
        with con:  # the throwaway hub takes no HUB_* from here
            made_up(con)
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        def redrawn(what: str, do: Any) -> None:
            page.js("window.__old = document.getElementById('board-root'); 1")
            do()
            wait("document.getElementById('board-root') !== window.__old && !document.querySelector('.htmx-request')", what)  # fmt: skip

        def press(ident: str, name: str = "Enter") -> None:
            page.js(f"document.getElementById('{ident}').focus(); 1")
            assert page.js(AT) == ident, ident
            key(page, name)

        def fits(width: int) -> None:
            assert page.js("document.documentElement.scrollWidth") <= width
            wide = page.js(f"[...document.querySelectorAll('#board-root *')].filter(e => e.offsetParent && !e.closest('thead') && e.getBoundingClientRect().right > {width} + 1).map(e => e.className || e.tagName).slice(0, 5)")  # fmt: skip
            assert not wide, wide

        def small() -> Any:
            return page.js(
                "[...document.querySelectorAll('#board-root button, #board-root summary, #board-root select, #board-root a')]"
                ".filter(e => e.offsetParent && e.getBoundingClientRect().height > 0).filter(e => !e.matches('.n-sw') &&"
                " (e.getBoundingClientRect().height < 43.5 || e.getBoundingClientRect().width < 43.5))"
                ".map(e => (e.id || e.textContent.trim()) + ' ' + JSON.stringify(e.getBoundingClientRect()))"
            )

        for width, height, mobile in SIZES:
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard/board/trial", 1.0)
            fits(width)
            page.js("document.querySelectorAll('#board-root details').forEach(d => d.open = true); 1")  # fmt: skip
            fits(width)
            # the field of a sentence takes the room, Save is as wide as its word
            field, save, row = page.js(
                "(() => { const r = document.querySelector('[data-qa=who-row]'), w = e => e.getBoundingClientRect().width;"
                " return [w(r.querySelector('input[name=text]')), w(r.querySelector('button')), w(r)]; })()"
            )
            assert save < 120 and field > (row - 40 if mobile else row - save - 70), (field, save, row)  # fmt: skip
            if mobile:
                assert not small(), small()

        # keyboard: Right keeps the place on the row, Wrong opens and chooses, a filter keeps its button
        redrawn("marked", lambda: press("mk-r01-right"))
        wait(f"{AT} === 'ch-r01'", "on Change")
        press("mk-r02-wrong")
        wait("document.getElementById('mk-r02-wrong').parentElement.open", "the choice")
        redrawn("marked wrong", lambda: press("mk-r02-d-personal", " "))
        wait(f"{AT} === 'ch-r02'", "on Change")
        assert "it belongs to Personal" in page.js("document.querySelector('[data-qa-id=r02]').innerText")  # fmt: skip
        press("ch-r02")
        redrawn("taken back", lambda: press("mk-r02-clear"))
        wait(f"{AT} === 'mk-r02-right'", "on Right")
        redrawn("all", lambda: press("show-all"))
        wait(f"{AT} === 'show-all'", "still on the filter")
        redrawn("the switch asks", lambda: press("au-business", " "))
        wait(f"{AT} === 'ask-no'", "on the question")
        assert "Switch on anyway?" in page.js("document.querySelector('[data-qa=board-ask]').innerText")  # fmt: skip
        redrawn("on", lambda: press("ask-yes"))
        wait("document.getElementById('au-business').getAttribute('aria-checked') === 'true'", "on")
        page.js("document.getElementById('f-domain').focus(); 1")
        redrawn("by domain", lambda: page.select_option("#f-domain", "School"))
        wait(f"{AT} === 'f-domain'", "still on the domain")

        # after a visit elsewhere the screen works as before
        page.js("HubNav.go('/dashboard/board/owners')")
        wait("!!document.getElementById('bn-root')", "owners")
        page.js("HubNav.go('/dashboard/board/trial')")
        wait("!!document.getElementById('board-root')", "trial again")
        redrawn("marked again", lambda: press("mk-r03-right"))
        wait(f"{AT} === 'ch-r03'", "on Change")
        assert not page.problems, page.problems

        if shots:
            for width, height, mobile in SIZES:
                for scheme in ("light", "dark"):
                    page.send("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=2, mobile=mobile)  # fmt: skip
                    page.send("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": scheme}])  # fmt: skip
                    page.goto(f"{base}/dashboard/board/trial", 1.0)
                    name = f"trial-{width}-{scheme}"
                    full(page, Path(shots) / f"{name}.png", width, height, mobile)
                    page.js("document.querySelector('[data-qa-id=r04] details').open = true; 1")  # fmt: skip
                    redrawn("ask", lambda: page.js("document.getElementById('au-yuen').click()"))
                    page.js("document.querySelector('[data-qa-id=r04] details').open = true; 1")
                    full(page, Path(shots) / f"{name}-open.png", width, height, mobile)
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


def full(page: Any, path: Path, width: int, height: int, mobile: bool) -> None:
    """The console scrolls inside its own box: make the window as tall as the page to get all of it."""
    tall = page.js("Math.ceil(Math.max(document.documentElement.scrollHeight, document.getElementById('board-root').getBoundingClientRect().height + 200))")  # fmt: skip
    page.send("Emulation.setDeviceMetricsOverride", width=width, height=max(height, tall), deviceScaleFactor=2, mobile=mobile)  # fmt: skip
    page.pump(0.3)
    r = page.send("Page.captureScreenshot", format="png")
    path.write_bytes(base64.b64decode(r["data"]))
