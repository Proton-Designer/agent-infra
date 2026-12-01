"""R3 against the real owner API (hub.rules): what the screens send is accepted, and what comes back is shown."""

from __future__ import annotations

from hub.agents import service
from hub.rules import service as rules
from tests.console.test_console import HX, login


async def worker(hub, agent: str = "w1") -> None:
    await service.create_permanent(
        hub.app.state.db, None, id=agent, kind="claude_code", tier="local", scopes=[]
    )


async def test_the_seeded_rules_show_and_the_pages_answer(hub):
    await worker(hub)
    c = await login(hub)
    page = (await c.get("/dashboard/rules")).text
    for part in ("Default in force", 'data-preset="default"', 'data-preset="overnight-build"',
                 'data-preset="at-work"', "Every night 11:00 PM – 8:00 AM · everyone · off",
                 "Mon–Fri 9:00 AM – 5:00 PM · everyone · off", "Compact at", "55%", "Claude Code"):  # fmt: skip
        assert part in page, part
    assert "not available" not in page
    editor = (await c.get("/dashboard/rules?item=overnight-build")).text
    assert "No questions to the owner" in editor and "Add window" in editor
    got = (await c.get("/dashboard/rules-do/effective?agent=w1", headers=HX)).text
    assert "Compact at" in got and "Claude Code" in got
    tab = (await c.get("/dashboard/agents/w1/rules", headers=HX)).text
    assert (
        "has not loaded them yet" in tab
        and "/dashboard/rules?item=default&amp;layer=agent%3Aw1" in tab
    )


async def test_switch_add_override_schedule_and_remove_through_the_screens(hub):
    await worker(hub)
    c = await login(hub)
    r = await c.post("/dashboard/rules-do/activate", data={"ruleset": "overnight-build", "target": "all",
                     "until": "2027-06-01T08:00"}, headers=HX)  # fmt: skip
    # first it only says what would happen: the seeded night mode starts for the one agent
    assert (
        "Affects 1 agent</strong>: w1" in r.text
        and "No questions to the owner: on (1 agent)" in r.text
    ), r.text[:600]
    assert (await c.get("/dashboard/fragments/rules-pill")).text.strip() == ""
    r = await c.post("/dashboard/rules-do/activate", data={"ruleset": "overnight-build", "target": "all",
                     "until": "2027-06-01T08:00", "confirm": "yes"}, headers=HX)  # fmt: skip
    assert "Switched." in r.text and "Overnight build on everyone" in r.text, r.text[:400]
    assert (
        "Overnight build · everyone · until"
        in (await c.get("/dashboard/fragments/rules-pill")).text
    )
    r = await c.post("/dashboard/rules-do/deactivate", data={"target": "all"}, headers=HX)
    assert "<h4>Stops</h4>" in r.text and "Back to default." not in r.text
    r = await c.post(
        "/dashboard/rules-do/deactivate", data={"target": "all", "confirm": "yes"}, headers=HX
    )
    assert "Default in force" in r.text
    assert (await c.get("/dashboard/fragments/rules-pill")).text.strip() == ""

    rule = {"layer": "agent:w1", "rule_key": "report_max_lines", "value": "3", "note": "short"}
    r = await c.post("/dashboard/rules-do/default/rule", data=rule, headers=HX)
    assert "Affects 1 agent</strong>: w1" in r.text, r.text[:600]
    r = await c.post(
        "/dashboard/rules-do/default/rule", data={**rule, "confirm": "yes"}, headers=HX
    )
    assert "Saved." in r.text and 'data-rule="report_max_lines"' in r.text
    r = await c.post(
        "/dashboard/rules-do/default/rule", data={**rule, "confirm": "yes"}, headers=HX
    )
    assert "Nothing changed. that rule is already set" in r.text
    r = await c.post("/dashboard/rules-do/default/rule", data={"layer": "all", "custom_name": "Tidy up",
                     "value": "Leave the tree tidy.", "confirm": "yes"}, headers=HX)  # fmt: skip
    assert "Saved." in r.text and "tidy up" in r.text, r.text[:600]
    found = await hub.app.state.db.fetchone(
        "SELECT id FROM rules WHERE rule_key='report_max_lines'"
    )
    assert found is not None
    exceptions = (await c.get("/dashboard/rules?item=exceptions")).text
    assert "Report length: 3" in exceptions and "<strong>w1</strong>" in exceptions
    r = await c.post(
        "/dashboard/rules-do/remove-exception", data={"rule_id": found["id"]}, headers=HX
    )
    for part in ("Remove “Report length: 3” from Default?", "Affects 1 agent</strong>: w1", "<h4>Stops</h4>",
                 "<strong>w1</strong>"):  # fmt: skip
        assert part in r.text, part
    assert await hub.app.state.db.fetchone("SELECT 1 FROM rules WHERE id=?", (found["id"],))
    r = await c.post(
        "/dashboard/rules-do/remove-exception",
        data={"rule_id": found["id"], "confirm": "yes"},
        headers=HX,
    )
    assert "Exception removed." in r.text and "Report length: 3" not in r.text

    window = {
        "layer": "all",
        "days": ["sat"],
        "start": "10:00",
        "end": "11:00",
        "target": "all",
        "enabled": "1",
    }
    r = await c.post("/dashboard/rules-do/at-work/schedule", data=window, headers=HX)
    assert "Notifying the owner: urgent only" in r.text and "Schedule saved." not in r.text, r.text[
        :600
    ]
    window = {**window, "confirm": "yes"}
    r = await c.post("/dashboard/rules-do/at-work/schedule", data=window, headers=HX)
    assert "Schedule saved." in r.text and "Sat 10:00 AM – 11:00 AM" in r.text, r.text[:600]
    r = await c.post("/dashboard/rules-do/overnight-build/schedule", data=window, headers=HX)
    assert "Not saved." in r.text and "overlap" in r.text.lower(), r.text[:600]
    new = await hub.app.state.db.fetchone("SELECT id FROM rule_schedules WHERE start_hhmm='10:00'")
    r = await c.post(
        "/dashboard/rules-do/at-work/schedule-remove",
        data={"layer": "all", "schedule_id": new["id"]},
        headers=HX,
    )
    assert "Remove the window “Sat 10:00 AM – 11:00 AM · everyone” from At work?" in r.text, r.text[
        :600
    ]
    assert "Affects 1 agent" in r.text and "Schedule removed." not in r.text
    r = await c.post(
        "/dashboard/rules-do/at-work/schedule-remove",
        data={"layer": "all", "schedule_id": new["id"], "confirm": "yes"},
        headers=HX,
    )
    assert "Schedule removed." in r.text and "Sat 10:00 AM" not in r.text

    r = await c.post(
        "/dashboard/rules-do/rulesets", data={"name": "Locked down", "description": ""}, headers=HX
    )
    assert "Preset created." in r.text and 'data-preset="locked-down"' in r.text
    r = await c.post(
        "/dashboard/rules-do/locked-down/preset",
        data={"layer": "all", "name": "Lockdown"},
        headers=HX,
    )
    assert "Saved." in r.text and "Lockdown" in r.text
    r = await c.post("/dashboard/rules-do/locked-down/preset-delete", headers=HX)
    assert (
        "Delete the preset Lockdown?" in r.text
        and "Affects 0 agents" in r.text
        and "HX-Redirect" not in r.headers
    )
    assert "It is not on now" in r.text
    r = await c.post(
        "/dashboard/rules-do/locked-down/preset-delete", data={"confirm": "yes"}, headers=HX
    )
    assert r.headers["HX-Redirect"] == "/dashboard/rules"
    assert 'data-preset="locked-down"' not in (await c.get("/dashboard/rules")).text


async def test_a_layer_that_is_gone_writes_nothing(hub):
    await worker(hub)
    c = await login(hub)
    rows = "SELECT id FROM rules ORDER BY id"
    before = [r["id"] for r in await hub.app.state.db.fetchall(rows)]
    for layer in ("agent:gone", "", "agent:"):
        r = await c.post("/dashboard/rules-do/default/rule", data={"layer": layer, "rule_key": "no_subagents",
                         "value": "on", "confirm": "yes"}, headers=HX)  # fmt: skip
        assert r.status_code == 400, layer
    assert [r["id"] for r in await hub.app.state.db.fetchall(rows)] == before


async def test_removals_of_something_in_force_say_what_stops_now(hub):
    await worker(hub)
    c = await login(hub)

    async def post(path: str, **data: str):
        return await c.post(f"/dashboard/rules-do/{path}", data=data, headers=HX)

    # a mode that is on: deleting it stops its rules for its agents, and says what goes with it
    await post("activate", ruleset="overnight-build", target="all", confirm="yes")
    r = await post("overnight-build/preset-delete")
    for part in ("Affects 1 agent</strong>: w1", "Stops now for everyone", "Stops: No questions to the owner: on (1 agent)",
                 "Deleted with it", "Window: Every night 11:00 PM – 8:00 AM · everyone · off"):  # fmt: skip
        assert part in r.text, part
    assert await hub.app.state.db.fetchone("SELECT 1 FROM rulesets WHERE id='overnight-build'")
    # the window that is open now: removing it ends the mode at once
    await post("deactivate", target="all", confirm="yes")
    every_day = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    saved = await c.post("/dashboard/rules-do/at-work/schedule", headers=HX, data={
        "layer": "all", "days": every_day, "start": "00:00", "end": "23:59", "target": "all", "enabled": "1",
        "schedule_id": "seed-work", "confirm": "yes"})  # fmt: skip
    assert "Schedule saved." in saved.text, saved.text[:600]
    await rules.reconcile(hub.app.state.db)
    on = await rules.activations(hub.app.state.db)
    if on:  # (the one minute a day outside the window has none)
        r = await post("at-work/schedule-remove", layer="all", schedule_id="seed-work")
        assert (
            "This window is open now: removing it ends At work for everyone at once." in r.text
        ), r.text[:900]
        assert "Notifying the owner: urgent only" in r.text and "<h4>Stops</h4>" in r.text
        assert await rules.activations(hub.app.state.db) == on
    # a schedule that is not this preset's is refused, not removed
    r = await post(
        "overnight-build/schedule-remove", layer="all", schedule_id="seed-work", confirm="yes"
    )
    assert r.status_code == 400
    assert await hub.app.state.db.fetchone("SELECT 1 FROM rule_schedules WHERE id='seed-work'")
    gone = await post("remove-exception", rule_id="nothere")
    assert "Nothing changed. That rule is no longer there." in gone.text


async def test_a_team_leads_rule_saves_through_the_screens_and_reaches_only_that_teams_lead(hub):
    for agent in ("w1", "w2", "w3"):
        await worker(hub, agent)
    async with hub.app.state.db.write() as w:
        for team, name in (("agent-hub", "agent-hub"), ("other", "Other crew")):
            await w.execute(
                "INSERT INTO teams(id,name,host,created_at,updated_at) VALUES (?,?,'mini','t','t')",
                (team, name),
            )
        for team, agent, role in (
            ("agent-hub", "w1", "lead"),
            ("agent-hub", "w2", "engineer"),
            ("other", "w3", "lead"),
        ):
            await w.execute(
                "INSERT INTO team_members(team_id,agent_id,role_title,role_key,model,added_at) VALUES (?,?,?,?,'m','t')",
                (team, agent, role, role),
            )
    c = await login(hub)
    form = {"layer": "team_role:agent-hub:lead", "show": "team_role:agent-hub:lead", "rule_key": "report_max_lines", "value": "3"}  # fmt: skip
    r = await c.post("/dashboard/rules-do/default/rule", data=form, headers=HX)
    assert "Affects 1 agent</strong>: w1" in r.text, r.text[:900]
    r = await c.post(
        "/dashboard/rules-do/default/rule", data={**form, "confirm": "yes"}, headers=HX
    )
    assert "Saved." in r.text and 'data-rule="report_max_lines"' in r.text, r.text[:900]
    assert "agent-hub · Leads" in r.text and "Role: agent-hub" not in r.text
    assert "Applies to the leads of agent-hub only (1).</span>" in r.text
    for agent, has in (("w1", True), ("w2", False), ("w3", False)):
        got = (await c.get(f"/dashboard/rules-do/effective?agent={agent}", headers=HX)).text
        assert ("from agent-hub · Leads" in got) is has, agent
