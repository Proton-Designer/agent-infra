"""R3 against the real owner API (hub.rules): what the screens send is accepted, and what comes back is shown."""

from __future__ import annotations

from hub.agents import service
from tests.console.test_console import HX, login


async def worker(hub, agent: str = "w1") -> None:
    await service.create_permanent(
        hub.app.state.db, None, id=agent, kind="claude_code", tier="local", scopes=[]
    )


async def test_the_seeded_rules_show_and_the_pages_answer(hub):
    await worker(hub)
    c = await login(hub)
    page = (await c.get("/dashboard/rules")).text
    for part in ("Only Default is in force", 'data-preset="default"', 'data-preset="overnight-build"',
                 'data-preset="at-work"', "Every night 11:00 PM – 8:00 AM · everyone · off",
                 "Mon–Fri 9:00 AM – 5:00 PM · everyone · off", "Compact at: 55% (Claude Code)"):  # fmt: skip
        assert part in page, part
    assert "not available" not in page
    editor = (await c.get("/dashboard/rules/overnight-build")).text
    assert "No questions to the owner" in editor and "Add a window" in editor
    got = (await c.get("/dashboard/rules-do/effective?agent=w1", headers=HX)).text
    assert "Compact at" in got and "Claude Code" in got
    tab = (await c.get("/dashboard/agents/w1/rules", headers=HX)).text
    assert "has not loaded them yet" in tab and "/dashboard/rules/default?layer=agent%3Aw1" in tab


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
    assert "Only Default is in force" in r.text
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
    assert "Report length: 3 (w1)" in (await c.get("/dashboard/rules")).text
    r = await c.post(
        "/dashboard/rules-do/remove-exception", data={"rule_id": found["id"]}, headers=HX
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
