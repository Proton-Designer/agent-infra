# ruff: noqa: F811
"""RM-6 step 2: a member its host closed to sleep is "asleep" everywhere it is shown, never "offline", and only a
supervisor says so."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.delivery import ladder, queue
from hub.rules import service as rules
from hub.teams import wake_rules
from tests.console.test_console import HX, login
from tests.teams.conftest import hub, make_team  # noqa: F401

E1 = "kg2-engineer-1"


async def sleeper(team, who: str = "director", agent: str = E1, asleep: bool = True, host="mini"):
    body = {"asleep": asleep, "host": host}
    return await team.call(who, "PUT", f"/v1/sleepers/{agent}", json=body)


async def shown(hub, team) -> tuple[str, str, str]:
    """(the agent list, the team's members, what a sender would be told) for E1."""
    listed = (await team.call("owner", "GET", "/v1/agents")).json()
    rows = listed if isinstance(listed, list) else listed["agents"]
    a = next(x for x in rows if x["id"] == E1)
    t = (await team.call("owner", "GET", "/v1/teams/kg2")).json()
    m = next(x for x in t["members"] if x["agent_id"] == E1)
    return a["presence"]["status"], m["status"], (await queue.delivery(hub.db, E1, 0))["state"]


async def test_asleep_is_shown_as_asleep_and_not_offline_until_it_is_opened_again(hub):
    team = await make_team(hub)
    before = await shown(hub, team)
    assert "asleep" not in before
    r = await sleeper(team)
    assert r.status_code == 200 and r.json() == {"agent": E1, "asleep": True, "changed": True}, r.text  # fmt: skip
    assert (await sleeper(team)).json()["changed"] is False
    assert await shown(hub, team) == ("asleep", "asleep", "asleep")
    # its window is gone: long after the last sign of it, the sweep neither switches it off nor says so
    long_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip
    async with hub.db.write() as c:
        await c.execute("UPDATE presence SET status='idle', connected=0, heartbeat_at=? WHERE agent_id=?", (long_ago, E1))  # fmt: skip
    assert E1 not in await hub.app.state.presence.sweep_stale()
    assert await shown(hub, team) == ("asleep", "asleep", "asleep")
    assert (await sleeper(team, asleep=False)).json()["changed"] is True
    assert "asleep" not in await shown(hub, team)
    done = await hub.db.fetchall("SELECT action FROM audit_log WHERE target=? AND action LIKE 'sleep.%' ORDER BY rowid", (E1,))  # fmt: skip
    assert [r["action"] for r in done] == ["sleep.asleep", "sleep.awake"]


async def test_only_a_supervisor_says_who_sleeps_and_only_of_its_machines_members(hub):
    team = await make_team(hub)
    for who in ("e1", "e2", "lead", "outsider", "noscope"):
        assert (await sleeper(team, who)).status_code == 403, who
    assert (await sleeper(team, agent="outsider")).status_code == 404
    assert (await sleeper(team, host="elsewhere")).status_code == 404
    assert (await team.call("director", "PUT", f"/v1/sleepers/{E1}", json={"asleep": "yes"})).status_code == 422  # fmt: skip
    assert await hub.db.fetchone("SELECT 1 FROM asleep") is None


async def test_the_team_card_says_asleep(hub):
    team = await make_team(hub)
    await sleeper(team)
    c = await login(hub)
    grid = (await c.get("/dashboard/fragments/work/teams/kg2/agents")).text
    assert "data-asleep" in grid and "t-dot s-asleep" in grid


async def test_nothing_rings_a_sleeper_and_nothing_gives_up_on_it(hub):
    team = await make_team(hub)
    await ladder.sweep(hub.db)  # the ladder starts at what is newest now
    await sleeper(team)
    r = await team.call("lead", "POST", f"/v1/dm/{E1}/messages", json={"body": "from a lead"})
    assert r.status_code == 201, r.text
    assert await rules.hold_wake(hub.db, E1), "its host opens it, no ring does"

    async def rung() -> tuple[int, str | None]:
        sql = "SELECT rung, undeliverable FROM ladder_items WHERE agent_id=?"
        row = await hub.db.fetchone(sql, (E1,))
        return row["rung"], row["undeliverable"]

    for hours in (1, 5, 30):
        await ladder.sweep(hub.db, datetime.now(UTC) + timedelta(hours=hours))
    assert await rung() == (1, None)
    assert await ladder.collect_doorbells(hub.db, [E1]) == []
    await sleeper(team, asleep=False)
    assert not await rules.hold_wake(hub.db, E1)
    await ladder.sweep(hub.db, datetime.now(UTC) + timedelta(hours=31))
    assert (await rung())[0] > 1, "the rungs go on"


async def test_aymans_own_words_keep_the_path_they_had(hub):
    team = await make_team(hub)
    await ladder.sweep(hub.db)
    await sleeper(team)
    r = await team.call("owner", "POST", f"/v1/dm/{E1}/messages", json={"body": "are you there"})
    assert r.status_code == 201, r.text
    assert not await rules.hold_wake(hub.db, E1)
    await ladder.sweep(hub.db, datetime.now(UTC) + timedelta(hours=1))
    row = await hub.db.fetchone("SELECT rung FROM ladder_items WHERE agent_id=?", (E1,))
    assert row["rung"] > 1


async def test_the_wake_button_is_the_owners_and_counts_before_any_message(hub):
    team = await make_team(hub)
    url = f"/dashboard/agents/teams/kg2/member/wake?node={E1}"
    c = await login(hub)
    assert (await c.post(url, headers=HX)).status_code == 409, "it is not asleep"
    await sleeper(team)
    await sleeper(team, agent="kg2-engineer-2")
    r = await team.call("owner", "POST", "/v1/dm/kg2-engineer-2/messages", json={"body": "hi"})
    assert r.status_code == 201, r.text
    assert (await c.post(url)).status_code == 403  # no CSRF header
    drawer = (await c.get(f"/dashboard/agents/teams/kg2/members/{E1}")).text
    assert 'data-qa="member-wake"' in drawer
    assert (await c.post(url, headers=HX)).status_code == 200
    got = (await team.call("director", "GET", "/v1/sleepers?host=mini")).json()["sleepers"]
    assert [(s["agent"], s["wake"]) for s in got] == [
        (E1, wake_rules.BUTTON),
        ("kg2-engineer-2", wake_rules.FROM_AYMAN),
    ]
