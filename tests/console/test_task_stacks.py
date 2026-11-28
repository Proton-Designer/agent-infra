"""ALL-TASKS-STACKS: every team's tasks in one pipeline: team chips and filter, per-team stacks in a column, the stale fold, the
list's team column, the drawer for a team's task."""

from __future__ import annotations

import pytest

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
    face = col[col.index("<summary>") : col.index("</summary>")]
    assert " · 3</b>" in face and "card a" in face and "card b" in face and "card c" not in face
    assert "+ 1 more · open" in face and "Collapse" in face
    inside = col[col.index("</summary>") : col.index("</details>")]
    assert all(f'data-drawer="/dashboard/work/loose/{t[k]}"' in inside for k in "abc")
    outside = col[: col.index('<details class="lstack ')] + col[col.index("</details>") :]
    assert f'data-task="{t["solo"]}"' in outside and 'class="lteam c-slate">No team<' in outside
    assert '<span class="n">5</span>' in col  # the count includes the stale one


async def test_stale_cards_fold_by_default_and_can_be_unfolded(hub):
    c, t = await seed(hub)
    col = review_column(await frag(c))
    fold = col[col.index('<details class="lfold"') :]
    assert "+ 1 stale (untouched 24 h+)" in fold and "card old" in fold
    assert "card old" not in col[: col.index('<details class="lfold"')]
    col = review_column(await frag(c, "?fold=0&fold=0"))
    assert "lfold" not in col and " · 4</b>" in col  # unticked: it joins its team's stack
    assert "lfold" in review_column(await frag(c, "?fold=0&fold=1"))  # ticked: the last value wins


async def test_team_chips_filter_the_board_and_the_list(hub):
    c, _ = await seed(hub)
    h = await frag(c)
    assert "5 open · all teams" in h and "All teams <b>5</b>" in h and "No team <b>1</b>" in h
    assert 'name="team" value="real1"' in h and "<b>4</b>" in h
    assert "card gone" not in h and "Dead team" not in h  # an archived team's tasks are left out
    assert '<th scope="col">Team</th>' in h and 'data-label="Team"' in h
    one = await frag(c, "?team=real1")
    assert "4 open · " in one and "all teams</span></h3>" not in one
    assert "card solo" not in one and "card a" in one
    assert "All teams <b>5</b>" in one  # the chips still count everything
    none = await frag(c, "?team=none")
    assert "card solo" in none and "card a" not in none and "1 open · No team" in none
    assert "5 open · all teams" in await frag(c, "?team=dead")  # unknown or gone: all teams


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
