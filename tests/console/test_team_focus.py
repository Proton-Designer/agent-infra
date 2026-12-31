"""NIGHT-2 A5: a team's focus can be changed (and cleared) on its page; before, only the New team wizard wrote it."""

from tests.console.test_console import HX, login


async def test_the_focus_is_changed_on_the_team_page(hub):
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id,name,host,status,focus,home_dir,created_at,updated_at)"
            " VALUES ('one','One','mini','running','old words','/tmp/x','t','t')"
        )
    c = await login(hub)
    assert "old words" in (await c.get("/dashboard/work/teams/one")).text
    said = await c.post(
        "/dashboard/work/teams/one/focus", data={"focus": " the portal "}, headers=HX
    )
    assert said.status_code == 200 and "the portal" in said.text and "old words" not in said.text
    assert (await hub.db.fetchone("SELECT focus FROM teams WHERE id='one'"))[
        "focus"
    ] == "the portal"
    assert (
        "No focus set"
        in (await c.post("/dashboard/work/teams/one/focus", data={"focus": ""}, headers=HX)).text
    )
    assert (await c.post("/dashboard/work/teams/one/focus", data={"focus": "x"})).status_code == 403
