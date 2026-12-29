"""ALL-TASKS-STACKS: every team's tasks in one pipeline: team chips and filter, per-team stacks in a column, the stale fold, the
list's team column, the drawer for a team's task."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from hub.console import loose, timefmt
from tests.console.test_console import fake_probe, login
from tests.console.test_loose_tasks import frag
from tests.console.test_teams_db import make_team
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


async def seed(hub):
    """Team real1 (3 fresh reviews, 1 stale one), 1 fresh review of no team, and one task of an archived team."""
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    c = await login(hub)
    await make_team(c)
    t = {}
    for key in ("a", "b", "c", "old", "solo", "gone"):
        t[key], _ = await add_message(hub, "w1", body=f"card {key}", kind="task", task=True)
    async with hub.db.write() as db:
        await db.execute("UPDATE tasks SET state='review'")
        await db.execute(
            "UPDATE tasks SET team_id='real1' WHERE message_id IN (?,?,?,?)",
            (t["a"], t["b"], t["c"], t["old"]),
        )
        for i, key in enumerate(("c", "b", "a")):  # a is the newest
            await db.execute(
                "UPDATE tasks SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now',?) WHERE message_id=?",
                (f"-{3 - i} minutes", t[key]),
            )
        await db.execute(
            "UPDATE tasks SET updated_at='2020-01-01T00:00:00.000Z' WHERE message_id=?", (t["old"],)
        )
        await db.execute(
            "INSERT INTO teams(id,name,host,status,created_at,updated_at) VALUES ('dead','Dead team','h','archived','x','x')"
        )
        await db.execute("UPDATE tasks SET team_id='dead' WHERE message_id=?", (t["gone"],))
    return c, t


def review_column(h: str) -> str:
    board = h[h.index('<div class="t-lboard') :]
    return board[
        board.index('<section class="col s-review"') : board.index(
            '<section class="col s-complete"'
        )
    ]


async def test_a_teams_cards_stack_in_a_column_and_a_single_one_stays_a_card(hub):
    c, t = await seed(hub)
    col = review_column(await frag(c))
    assert col.count('<details class="lstack ') == 1 and 'data-key="stack:review:real1"' in col
    face = col[col.index("<summary ") : col.index("</summary>")]
    assert '<span class="cnt">3</span>' in face and all(f"card {k}" in face for k in "abc")
    assert "Open ▾" in face and "Collapse ▴" in face and face.count('class="dk-row"') == 3
    inside = col[col.index("</summary>") : col.index("</details>")]
    assert all(f'data-drawer="/dashboard/work/loose/{t[k]}"' in inside for k in "abc")
    outside = col[: col.index('<details class="lstack ')] + col[col.index("</details>") :]
    assert f'data-task="{t["solo"]}"' in outside and 'title="No team"' in outside
    assert '<span class="n">5</span>' in col  # the count includes the stale one


async def test_stale_cards_fold_by_default_and_can_be_unfolded(hub):
    c, t = await seed(hub)
    col = review_column(await frag(c))
    fold = col[col.index('<details class="lfold"') :]
    assert "+ 1 untouched 24 h+ ▾" in fold and "card old" in fold
    assert "card old" not in col[: col.index('<details class="lfold"')]
    col = review_column(await frag(c, "?fold=0&fold=0"))
    assert (
        "lfold" not in col and '<span class="cnt">4</span>' in col and "Show all 4 ▾" in col
    )  # unticked
    assert "lfold" in review_column(await frag(c, "?fold=0&fold=1"))  # ticked: the last value wins


async def test_team_chips_filter_the_board_and_the_list(hub):
    c, _ = await seed(hub)
    h = await frag(c)
    assert (
        "5 open · all teams and agents" in h
        and "Everyone <b>5</b>" in h
        and "No team <b>1</b>" in h
    )
    assert 'name="team" value="real1"' in h and "<b>4</b>" in h
    assert "card gone" not in h and "Dead team" not in h  # an archived team's tasks are left out
    assert '<th scope="col">Project</th>' in h and 'data-label="Who"' in h
    one = await frag(c, "?team=real1")
    assert "4 open · " in one and "all teams and agents</span></h3>" not in one
    assert "card solo" not in one and "card a" in one
    assert "Everyone <b>5</b>" in one  # the chips still count everything
    none = await frag(c, "?team=none")
    assert "card solo" in none and "card a" not in none and "1 open · No team" in none
    assert "5 open · all teams and agents" in await frag(
        c, "?team=dead"
    )  # unknown or gone: all teams


async def test_a_blocked_team_task_sits_where_the_team_pipeline_puts_it_and_has_a_drawer(hub):
    c, t = await seed(hub)
    async with hub.db.write() as db:
        await db.execute("UPDATE tasks SET state='input_required' WHERE message_id=?", (t["a"],))
    h = await frag(c, "?stage=in_progress")  # waiting for input without a blocker: in progress
    assert "card a" in h
    r = await c.get(f"/dashboard/work/loose/{t['a']}")
    assert r.status_code == 200 and "TASK · " in r.text
    assert "LOOSE TASK" in (await c.get(f"/dashboard/work/loose/{t['solo']}")).text
    assert (await c.get(f"/dashboard/work/loose/{t['gone']}")).status_code == 404


async def test_the_choices_survive_a_reload_and_a_live_refresh(hub):
    c, _ = await seed(hub)
    js = (await c.get("/dashboard/static/loose.js")).text
    assert "loose.team" in js and 'field.name = "team"' in js and "data-key" in js
    h = await frag(c)
    form = h[h.index('<form class="t-loosef') : h.index("</form>")]
    assert 'name="team"' in form and 'name="fold"' in form  # so every refetch sends them


def column_of(h: str, stage: str) -> str:
    board = h[h.index('<div class="t-lboard') :]
    return board[board.index(f'<section class="col s-{stage}"') :].split("</section>")[0]


async def test_blocked_cards_never_stack_or_fold_and_say_who_they_wait_on(hub):
    c, t = await seed(hub)
    async with hub.db.write() as db:
        await db.execute(
            "UPDATE tasks SET state='input_required' WHERE message_id<>?", (t["gone"],)
        )
        for key in ("a", "b", "old"):
            await db.execute(
                "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at)"
                " VALUES (?,?,?,?,'r','w1','2020-01-01')",
                (f"b-{key}", t[key], "owner" if key == "old" else "agent", "ayman"),
            )
    col = column_of(await frag(c), "blocked")
    assert "lstack" not in col and "lfold" not in col and "card old" in col
    old = col[col.index(f'data-task="{t["old"]}"') :].split("</article>")[0]
    assert "needs you" in old and col.count("needs you") == 1


def pin_the_page_clock(monkeypatch, wall: str) -> datetime:
    """The page's "now" becomes today at this local wall time."""
    h, m, s = (int(x) for x in wall.split(":"))
    at = datetime.now(ZoneInfo(timefmt.zone_name())).replace(
        hour=h, minute=m, second=s, microsecond=0
    )

    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

    monkeypatch.setattr(loose, "datetime", Pinned)
    return at


# "done today" counts since LOCAL midnight: cards dated "a few minutes ago" by the database's clock were yesterday's whenever
# the test ran just after (or across) midnight. The page's clock is pinned and the cards are dated between that midnight and it.
@pytest.mark.parametrize("wall", ["00:00:01", "12:00:00", "23:59:59"])
async def test_done_shows_the_latest_three_and_the_counts_never_a_stale_fold(
    hub, monkeypatch, wall
):
    c, t = await seed(hub)
    now = pin_the_page_clock(monkeypatch, wall)
    midnight = now.replace(hour=0, minute=0, second=0)
    async with hub.db.write() as db:
        await db.execute("UPDATE tasks SET state='completed' WHERE message_id<>?", (t["gone"],))
        for i, key in enumerate(("c", "b", "a", "solo"), 1):  # the seed's order: solo is the newest
            at = (midnight + (now - midnight) * i / 4).astimezone(UTC)
            await db.execute(
                "UPDATE tasks SET updated_at=? WHERE message_id=?",
                (at.isoformat(timespec="milliseconds").replace("+00:00", "Z"), t[key]),
            )
    col = column_of(await frag(c), "complete")
    assert col.count("<article ") == 3 and "lfold" not in col and "lstack" not in col
    # the fifth finished over a week ago: off the counts (cardtruth.DONE_DAYS) until older ones are asked for
    assert "4 done today · 4 in all, last 7 days" in col and "card old" not in col
    assert "4 done today · 5 in all" in column_of(await frag(c, "?older=1"), "complete")


async def test_a_card_reads_title_first_with_its_code_owner_and_verdict(hub):
    from hub.console.loose import changes_asked, initials, split_code

    assert split_code("PIPELINE-TRUTH: board follows the work") == (
        "PIPELINE-TRUTH",
        "Board follows the work",
    )
    assert split_code("EVIDENCE-GATES P2: ledger")[0] == "EVIDENCE-GATES P2"
    for plain in ("Review NEEDS-SIGNAL @8c698a0", "Note: this is prose", "plain title"):
        assert split_code(plain) == ("", plain), plain
    ids = ("agent-hub-eng2", "gtm-engineer-1", "lead", "kg-lead-1", "librarian", None)
    assert [initials(a) for a in ids] == ["E2", "E1", "LD", "LD", "LI", "\u2013"]
    assert changes_asked("CHANGES on eng1 @abc (2 MUSTs)") and changes_asked(
        "task review: CHANGES on x"
    )
    assert [initials(a) for a in ("cc-mini-dev", "cc-macbook-dev-1a2b")] == ["MI", "MA"]
    assert not changes_asked("eng1 APPROVE after CHANGES on x, fixed")
    assert not changes_asked("CHANGES on x fixed; delta APPROVE")
    assert not changes_asked("APPROVE; no changes needed") and not changes_asked(
        "fixed the requested changes"
    )
    c, t = await seed(hub)
    async with hub.db.write() as db:
        await db.execute(
            "UPDATE tasks SET title='NITS-3: remaining notes', assignee_id='w1' WHERE message_id=?",
            (t["solo"],),
        )
        await db.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, data, thread_root, created_at)"
            " SELECT 'upd1', room_id, 'w1', 'task_update', 'x', json_object('note', 'CHANGES on it'), id, created_at"
            " FROM messages WHERE id=?",
            (t["solo"],),
        )
    h = await frag(c)
    board = h[h.index('<div class="t-lboard') :]
    card = board[board.index(f'data-task="{t["solo"]}"') :].split("</article>")[0]
    assert (
        card.index("Remaining notes") < card.index('class="lcode">NITS-3<')
        and "changes asked" in card
    )
    assert 'title="w1">W1<' in card


async def test_the_console_s_styles_and_scripts_are_asked_about_on_every_use(hub):
    """The live "run-together stack" bug: new markup drawn with a stylesheet the browser had kept."""
    c, _ = await seed(hub)
    for path in ("/dashboard/static/teams.css", "/dashboard/static/loose.js"):
        r = await c.get(path)
        assert r.headers["cache-control"] == "no-cache", path
        again = await c.get(path, headers={"If-None-Match": r.headers["etag"]})
        assert again.status_code == 304 and again.headers["cache-control"] == "no-cache", path
    css = (await c.get("/dashboard/static/teams.css")).text
    for cls in (".dk-head", ".dk-row", ".dk-foot", ".lcode", ".lav", ".lflag"):
        assert cls in css, cls
    # a row's title must not share a class with the org chart's absolutely placed boxes (it drew every title in the page corner)
    assert (
        ".dk-row .dk-t" in css
        and 'class="dk-t"' in await frag(c)
        and 'class="tt"' not in await frag(c)
    )
