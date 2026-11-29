"""R3: the Rules screens against a fake owner API. Owner only, CSRF on every change, untrusted text escaped, adding or
removing a rule says how many agents it reaches before anything is written."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import httpx
import pytest

from hub.agents import service
from hub.agents.label import short_labels
from hub.console import rules as view
from tests.console.rules_fake import HOSTILE, Fake, rule
from tests.console.test_console import HX, client, login


@pytest.fixture
def fake(hub):
    hub.app.state.rules_api = Fake()
    return hub.app.state.rules_api


async def team(hub) -> None:
    for agent in ("w1", "w2"):
        await service.create_permanent(
            hub.app.state.db, None, id=agent, kind="claude_code", tier="local", scopes=[]
        )
    async with hub.app.state.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id,name,host,created_at,updated_at) VALUES ('alpha','Alpha team','mini','t','t')"
        )
        await c.execute(
            "INSERT INTO team_members(team_id,agent_id,role_title,role_key,model,added_at) "
            "VALUES ('alpha','w1','Engineer','engineer','m','2026-11-27T00:00:00Z')"
        )


def raw_markup_absent(html: str) -> None:
    assert "<img src=x" not in html and "onerror=alert(1)>" not in html


async def test_landing_shows_presets_floors_exceptions_and_violations(hub, fake):
    await team(hub)
    c = await login(hub)
    r = await c.get("/dashboard/rules")
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    html = r.text
    for part in (
        "Only Default is in force",
        "Overnight build",
        "Every night 11:00 PM – 8:00 AM · Alpha team · off",
        "Compact at: 55% (Claude Code)",
        "locked floors",
        "No subagents",
        "Notifying the owner: urgent only",
        "house style",
        'data-preset="base"',
        'href="/dashboard/rules"',
        "/dashboard/fragments/rules-pill",
    ):
        assert part in html, part
    assert html.index('data-preset="base"') < html.index('data-preset="night"')
    assert "&lt;img src=x" in html
    raw_markup_absent(html)
    assert "style=" not in html and "<script>" not in html  # CSP: neither would run


async def test_pill_is_empty_until_a_mode_is_on_and_switching_goes_through_the_api(hub, fake):
    await team(hub)
    c = await login(hub)
    assert (await c.get("/dashboard/fragments/rules-pill")).text.strip() == ""
    r = await c.post(
        "/dashboard/rules-do/activate",
        data={
            "ruleset": "night",
            "target": "team:alpha",
            "until": "2027-01-02T08:00",
            "confirm": "yes",
        },
        headers=HX,
    )
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "rules-changed"
    assert "Overnight build on Alpha team" in r.text and "switched by hand" in r.text
    assert fake.writes() == [
        ("POST", "/activate", {"ruleset": "night", "target": "team:alpha", "until": "2027-01-02T14:00:00Z"})
    ]  # fmt: skip
    pill = (await c.get("/dashboard/fragments/rules-pill")).text
    assert "mode-pill" in pill and "Overnight build · Alpha team · until" in pill
    r = await c.post(
        "/dashboard/rules-do/deactivate",
        data={"target": "team:alpha", "confirm": "yes"},
        headers=HX,
    )
    assert "Back to default." in r.text and fake.writes()[-1] == (
        "POST",
        "/deactivate",
        {"target": "team:alpha"},
    )
    assert (await c.get("/dashboard/fragments/rules-pill")).text.strip() == ""


async def test_a_switch_and_back_to_default_say_whom_they_reach_and_what_changes_first(hub, fake):
    await team(hub)
    c = await login(hub)
    form = {"ruleset": "night", "target": "all", "until": "2027-01-02T08:00"}
    r = await c.post("/dashboard/rules-do/activate", data=form, headers=HX)
    for part in ("Switch everyone to Overnight build?", "Affects 2 agents", "<h4>Starts</h4>",
                 "Notifying the owner: urgent only (2 agents)", "Until 2027-01-02 08:00 Central time.",
                 'name="until" value="2027-01-02T08:00"', 'name="confirm" value="yes"'):  # fmt: skip
        assert part in r.text, part
    assert fake.writes() == [] and "HX-Trigger" not in r.headers
    # a team target narrows who is reached to that team
    r = await c.post(
        "/dashboard/rules-do/activate", data={**form, "target": "team:alpha"}, headers=HX
    )
    assert "Affects 1 agent</strong>: w1" in r.text and fake.writes() == []
    await c.post("/dashboard/rules-do/activate", data={**form, "confirm": "yes"}, headers=HX)
    before = len(fake.writes())
    r = await c.post("/dashboard/rules-do/deactivate", data={"target": "all"}, headers=HX)
    assert (
        "Switch everyone to Default?" in r.text
        and "<h4>Stops</h4>" in r.text
        and "<h4>Starts</h4>" not in r.text
    )
    assert len(fake.writes()) == before
    r = await c.post("/dashboard/rules-do/activate", data={**form, "ruleset": "ghost"}, headers=HX)
    assert "Nothing changed. No such preset." in r.text and len(fake.writes()) == before


async def test_a_bad_or_past_end_time_changes_nothing(hub, fake):
    c = await login(hub)
    for until in ("2020-01-01T08:00", "tomorrow"):
        r = await c.post(
            "/dashboard/rules-do/activate",
            data={"ruleset": "night", "target": "all", "until": until},
            headers=HX,
        )
        assert r.status_code == 200 and "Nothing changed." in r.text
    assert fake.writes() == []
    assert view.until_of("") is None
    # the box is Central time, across the change to summer time
    now = datetime(2027, 1, 1, tzinfo=UTC)
    assert view.until_of("2027-03-13T08:00", now) == "2027-03-13T14:00:00Z"
    assert view.until_of("2027-03-14T08:00", now) == "2027-03-14T13:00:00Z"


async def test_adding_a_rule_says_how_many_agents_first_and_writes_only_after_confirm(hub, fake):
    await team(hub)
    c = await login(hub)
    form = {
        "layer": "team:alpha",
        "rule_key": "compact_at_pct",
        "value": "50",
        "locked": "1",
        "repo": "x",
    }
    r = await c.post("/dashboard/rules-do/base/rule", data=form, headers=HX)
    assert (
        "Affects 1 agent</strong>: w1" in r.text
        and "as a locked floor" in r.text
        and 'name="confirm" value="yes"' in r.text
    )
    assert fake.writes() == []
    assert (
        "POST",
        "/affects",
        {"scope_kind": "team", "scope_id": "alpha", "conditions": {"repo": "x"}, "locked": True},
    ) in fake.calls
    r = await c.post("/dashboard/rules-do/base/rule", data={**form, "confirm": "yes"}, headers=HX)
    assert "Saved." in r.text
    assert fake.writes() == [
        ("POST", "/rulesets/base/rules", {"value": 50, "locked": True, "conditions": {"repo": "x"}, "note": "",
                                          "scope_kind": "team", "rule_key": "compact_at_pct", "scope_id": "alpha"})
    ]  # fmt: skip


async def test_edit_remove_custom_and_bad_values(hub, fake):
    await team(hub)
    c = await login(hub)
    post = "/dashboard/rules-do/base/rule"
    r = await c.post(post, data={"layer": "platform:claude_code", "rule_id": "r1", "rule_key": "no_subagents", "value": "off",
                                 "confirm": "yes"}, headers=HX)  # fmt: skip
    assert "Saved." in r.text
    assert fake.writes()[-1] == (
        "PATCH",
        "/rules/r1",
        {"value": False, "locked": False, "conditions": {}, "note": ""},
    )
    r = await c.post(post, data={"layer": "all", "custom_name": "Whole Tree Lint!", "value": "Lint the whole tree.",
                                 "confirm": "yes"}, headers=HX)  # fmt: skip
    assert fake.writes()[-1][2]["rule_key"] == "custom:whole-tree-lint"
    before = len(fake.writes())
    for bad in (
        {"rule_key": "compact_at_pct", "value": "lots"},
        {"rule_key": "no_subagents", "value": "yes"},
        {"rule_key": "owner_notify", "value": "loud"},
        {"rule_key": "nonsense", "value": "on"},
        {"custom_name": "!!!", "value": "x"},
    ):
        r = await c.post(post, data={"layer": "all", "confirm": "yes", **bad}, headers=HX)
        assert "Nothing changed." in r.text, bad
    assert len(fake.writes()) == before
    r = await c.post(post + "-remove", data={"layer": "team:alpha", "rule_id": "r2"}, headers=HX)
    assert "Affects 1 agent</strong>: w1" in r.text and len(fake.writes()) == before
    await c.post(
        post + "-remove",
        data={"layer": "team:alpha", "rule_id": "r2", "confirm": "yes"},
        headers=HX,
    )
    assert fake.writes()[-1] == ("DELETE", "/rules/r2", None)
    # an id that is not an id never reaches a path
    r = await c.post(
        post + "-remove",
        data={"layer": "all", "rule_id": "../rulesets/night", "confirm": "yes"},
        headers=HX,
    )
    assert "No such item." in r.text and len(fake.writes()) == before + 1


async def test_editor_layers_value_fields_schedules_and_preview(hub, fake):
    await team(hub)
    c = await login(hub)
    page = (await c.get("/dashboard/rules/base?layer=agent:w1")).text
    for part in (
        "Everyone",
        "Claude Code",
        "Alpha team",
        "engineer",
        "w1",
        "Agent · Always on",
        "house style",
    ):
        assert part in page, part
    assert "Default is always in force, so it has no schedule." in page
    raw_markup_absent(page)
    assert 'data-rule="custom:house-style"' in page and 'data-rule="no_subagents"' not in page
    night = (await c.get("/dashboard/rules/night")).text
    assert "Every night 11:00 PM – 8:00 AM" in night and 'name="days" value="sun" checked' in night
    got = (await c.get("/dashboard/rules-do/value-field?rule_key=compact_at_pct", headers=HX)).text
    assert 'type="number"' in got and 'min="20"' in got and 'value="55"' in got
    got = (await c.get("/dashboard/rules-do/value-field?rule_key=owner_notify", headers=HX)).text
    assert 'value="urgent_only"' in got
    got = (await c.get("/dashboard/rules-do/effective?agent=w1", headers=HX)).text
    assert (
        "from Alpha team" in got
        and "Overnight build" in got
        and "Locked" in got
        and "overrides 1 other" in got
    )
    raw_markup_absent(got)
    assert "no such ruleset" in (await c.get("/dashboard/rules/ghost")).text


async def test_schedules_are_saved_and_an_overlap_is_shown_where_it_was_made(hub, fake):
    c = await login(hub)
    post = "/dashboard/rules-do/night/schedule"
    window = {
        "layer": "all",
        "days": ["fri", "mon"],
        "start": "09:00",
        "end": "17:00",
        "target": "all",
        "enabled": "1",
    }
    r = await c.post(post, data=window, headers=HX)
    for part in ("Save the window “Mon, Fri 9:00 AM – 5:00 PM · everyone” for Overnight build?", "Affects 2 agents",
                 "While the window is open", "urgent only (2 agents)", 'name="days" value="mon"', 'name="days" value="fri"'):  # fmt: skip
        assert part in r.text, part
    off = await c.post(post, data={**window, "enabled": ""}, headers=HX)
    assert "saved switched off" in off.text and fake.writes() == []
    r = await c.post(post, data={**window, "confirm": "yes"}, headers=HX)
    assert "Schedule saved." in r.text
    assert fake.writes()[-1] == ("POST", "/schedules", {"target": "all", "days": ["mon", "fri"], "start": "09:00",
                                                         "end": "17:00", "enabled": True, "ruleset": "night"})  # fmt: skip
    r = await c.post(
        post,
        data={
            "layer": "all",
            "schedule_id": "s1",
            "days": ["mon"],
            "start": "09:00",
            "end": "17:00",
            "confirm": "yes",
            "target": "all",
        },
        headers=HX,
    )
    assert (
        fake.writes()[-1][:2] == ("PATCH", "/schedules/s1")
        and fake.writes()[-1][2]["enabled"] is False
    )
    before = len(fake.writes())
    r = await c.post(
        post, data={"layer": "all", "target": "all", "start": "09:00", "end": "17:00"}, headers=HX
    )
    assert "Pick at least one day." in r.text and len(fake.writes()) == before
    fake.fail[("POST", "/schedules")] = view.ApiError(409, "overlaps another window for everyone")
    r = await c.post(
        post,
        data={
            "layer": "all",
            "target": "all",
            "days": ["mon"],
            "start": "09:00",
            "end": "17:00",
            "confirm": "yes",
        },
        headers=HX,
    )
    assert r.status_code == 200 and "Not saved. overlaps another window" in r.text


async def test_agent_drawer_has_a_rules_tab_with_drift_and_override(hub, fake):
    await team(hub)
    c = await login(hub)
    drawer = (await c.get("/dashboard/agents/w1/drawer")).text
    assert 'hx-get="/dashboard/agents/w1/rules"' in drawer
    tab = (await c.get("/dashboard/agents/w1/rules", headers=HX)).text
    for part in ("Out of date", "bbbbbbbb", "aaaaaaaa", "No subagents", "Enforced by hub", "Override for", "Open in Rules",
                 "/dashboard/rules/base?layer=agent%3Aw1"):  # fmt: skip
        assert part in tab, part
    fake.preview["loaded_hash"] = fake.preview["hash"]
    assert "Up to date" in (await c.get("/dashboard/agents/w1/rules", headers=HX)).text
    assert (await c.get("/dashboard/agents/nobody/rules", headers=HX)).status_code == 404


async def test_a_bad_or_stale_layer_or_target_is_refused_never_widened(hub, fake):
    await team(hub)
    c = await login(hub)
    rule_form = {"rule_key": "no_subagents", "value": "on", "confirm": "yes"}
    window = {"days": ["mon"], "start": "09:00", "end": "17:00", "target": "all", "confirm": "yes"}
    writes = [
        ("base/rule", rule_form),
        ("base/rule-remove", {"rule_id": "r2", "confirm": "yes"}),
        ("night/schedule", window),
        ("night/schedule-remove", {"schedule_id": "s1"}),
        ("night/preset", {"name": "Renamed"}),
    ]
    bad = (
        None,
        "",
        "agent",
        "agent:",
        "nonsense:x",
        "all:x",
        "agent:gone",
        "team:gone",
        "platform:vax",
        "role:none",
        "team_role:alpha",
        "team_role:gone:lead",
        "team_role:alpha:none",
        "team_role:alpha:lead:x",
        "team_role:alpha:pilot",  # a role no member can carry
        "team_role::lead",
    )
    for path, data in writes:
        for layer in bad:
            form = data if layer is None else {**data, "layer": layer}
            r = await c.post(f"/dashboard/rules-do/{path}", data=form, headers=HX)
            assert r.status_code == 400 and r.headers["HX-Refresh"] == "true", (
                path,
                layer,
                r.status_code,
            )
    # a rule that is not in the layer the page says (it moved, or the page is old)
    for extra in ({"layer": "all", "rule_id": "r2"}, {"layer": "team:alpha", "rule_id": "nothere"}):
        r = await c.post("/dashboard/rules-do/base/rule", data={**rule_form, **extra}, headers=HX)
        assert r.status_code == 400, extra
        r = await c.post(
            "/dashboard/rules-do/base/rule-remove", data={"confirm": "yes", **extra}, headers=HX
        )
        assert r.status_code == 400, extra
    # a missing or malformed target is not "everyone" either
    for target in (None, "", "alpha", "team:"):
        extra = {} if target is None else {"target": target}
        for path, data in (
            ("activate", {"ruleset": "night", "confirm": "yes"}),
            ("deactivate", {"confirm": "yes"}),
            (
                "night/schedule",
                {k: v for k, v in window.items() if k != "target"} | {"layer": "all"},
            ),
        ):
            r = await c.post(f"/dashboard/rules-do/{path}", data={**data, **extra}, headers=HX)
            assert r.status_code == 400, (path, target)
    assert fake.writes() == []
    page = (await c.get("/dashboard/rules/base?layer=agent:gone")).text
    assert "That layer does not exist any more" in page
    assert (
        "That layer does not exist"
        not in (await c.get("/dashboard/rules/base?layer=agent:w1")).text
    )


def part_of(page: str, start: str, end: str) -> str:
    cut = page[page.index(start) :]
    return cut[: cut.index(end)]


def menu(page: str, key: str) -> str:
    """One chip's menu: from its opening tag to the next chip (or the "Editing:" line)."""
    cut = page[page.index(f'data-qa="rules-menu" data-qa-id="{key}"') :]
    ends = [cut.find(m) for m in ('<div class="r-pick">', 'data-qa="rules-trail"')]
    return cut[: min(e for e in ends if e >= 0)]


def chip_of(page: str, key: str) -> str:
    start = page.rindex("<", 0, page.index(f'data-qa="rules-chip" data-qa-id="{key}"'))
    end = page.find('<div class="r-menu', start) if key != "all" else page.index("</a>", start)
    return page[start:end]


def test_the_teams_chip_counts_a_members_rule_only_when_a_column_shows_it():
    who = {
        "teams": {}, "archived": {"old": "Old (archived)"}, "members": {"old": [("w1", "engineer")]}, "roles": [],
        "agents": {"w1": {"name": "W one", "short": "w1", "teams": []}},
    }  # fmt: skip
    own = {"scope_kind": "agent", "scope_id": "w1"}

    def chip(rules):
        bar = view.scope_bar(rules, who, "all")
        return next(c["count"] for c in bar["chips"] if c["key"] == "teams")

    assert chip([own]) == 0  # no column for the archived team
    assert (
        chip([own, {"scope_kind": "team", "scope_id": "old"}]) == 2
    )  # its column is there, with the member


async def test_the_scope_bar_offers_every_layer_in_its_menu_with_rule_counts(hub, fake):
    await team(hub)
    fake.rulesets[0]["rules"] += [
        rule("r8", "base", "compact_at_pct", 30, "team_role", "alpha:lead"),
        rule("r9", "base", "compact_at_pct", 35, "agent", "gone-1"),  # a rule whose agent is gone
        rule(
            "r10", "base", "compact_at_pct", 40, "agent", "w1"
        ),  # a member's own: under Teams and under Agents
    ]
    c = await login(hub)
    page = (await c.get("/dashboard/rules/base")).text
    bar = part_of(page, 'data-qa="rules-bar"', "</nav>")
    assert 'data-qa="rules-tree"' not in page
    held = fake.rulesets[0]["rules"]
    for key, kinds in (
        ("all", {"all"}),
        ("platforms", {"platform"}),
        ("teams", {"team", "team_role"}),
        ("roles", {"role"}),
        ("agents", {"agent"}),
    ):
        n = sum(
            r["scope_kind"] in kinds or (key == "teams" and r.get("scope_id") == "w1") for r in held
        )
        badge = re.search(r'class="badge">(\d+)<', chip_of(bar, key))
        assert (int(badge[1]) if badge else 0) == n, key
    assert "also counted under Agents" in chip_of(bar, "teams").split(">")[0]
    assert "also counted under Teams" in chip_of(bar, "agents").split(">")[0]
    teams = menu(bar, "teams")
    own = sum(r["scope_kind"] in ("team", "team_role") or r.get("scope_id") == "w1" for r in held)
    assert f'<span class="badge">{own}</span>' in part_of(
        teams, 'data-qa="rules-team-pick" data-qa-id="alpha"', "</button>"
    )
    for layer in ("team:alpha", "team_role:alpha:lead", "team_role:alpha:engineer", "agent:w1"):
        assert f'data-layer="{layer}"' in teams, layer
    assert 'data-layer="agent:w2"' not in teams  # not a member
    leads = part_of(teams, 'data-layer="team_role:alpha:lead"', "</a>")
    assert "<span>Leads</span>" in leads and '<span class="badge">1</span>' in leads
    assert "Roles (all teams)" in menu(bar, "roles")
    assert 'data-layer="role:engineer"' in menu(bar, "roles")
    agents = menu(bar, "agents")
    assert 'data-qa="rules-agents-filter"' in agents
    # agents in no team first, then the gone one that still has a rule, then members with their team beside them
    order = [agents.index(f'data-layer="agent:{a}"') for a in ("w2", "gone-1", "w1")]
    assert order == sorted(order)
    assert 'w1 <small class="muted">Alpha team</small>' in agents
    assert bar.count('aria-expanded="false" aria-controls=') == 4  # chips are buttons, menus closed
    assert " hidden>" in teams[: teams.index("<h5>")]
    assert (await c.get("/dashboard/static/rules.js")).status_code == 200


async def test_the_selected_layer_comes_from_the_url_and_marks_its_chip_and_trail(hub, fake):
    await team(hub)
    c = await login(hub)
    for layer, chip, trail in (
        ("all", "all", ["Everyone"]),
        ("platform:claude_code", "platforms", ["Platforms", "Claude Code"]),
        ("team:alpha", "teams", ["Teams", "Alpha team", "Whole team"]),
        ("team_role:alpha:lead", "teams", ["Teams", "Alpha team", "Leads"]),
        ("role:engineer", "roles", ["Roles (all teams)", "engineer"]),
        ("agent:w1", "teams", ["Teams", "Alpha team", "w1"]),
        ("agent:w2", "agents", ["Agents", "w2"]),
    ):
        page = (await c.get("/dashboard/rules/base", params={"layer": layer})).text
        bar = part_of(page, 'data-qa="rules-bar"', "</nav>")
        marked = re.findall(r'class="r-chip on"[^>]*data-qa-id="(\w+)"', bar)
        assert marked == [chip], layer
        said = re.sub(
            r"<[^>]+>", "", part_of(bar, 'data-qa="rules-trail">', "</p>").split(">", 1)[1]
        )
        assert [x.strip() for x in said.removeprefix("Editing:").split("›")] == trail, layer
        current = re.findall(r'aria-current="true"[^>]*data-layer="([^"]+)"', bar)
        assert current and set(current) == {layer}, layer
        assert f'name="layer" value="{layer}"' in page  # every form writes the same layer back


async def test_names_stand_alone_and_the_id_is_in_the_hover_title(hub, fake):
    await team(hub)
    async with hub.app.state.db.write() as w:
        await w.execute("UPDATE agents SET display_name='Engineer 1 (Alpha team)' WHERE id='w1'")
        await w.execute("UPDATE agents SET display_name='w1' WHERE id='w2'")  # poses as w1
    c = await login(hub)
    page = (await c.get("/dashboard/rules/base?layer=agent:w1")).text
    bar = part_of(page, 'data-qa="rules-bar"', "</nav>")
    mine = part_of(menu(bar, "teams"), 'data-layer="agent:w1"', "</a>")
    assert "<span>Engineer 1</span>" in mine and "(w1)" not in mine
    assert 'title="w1" data-layer="agent:w1"' in bar
    assert 'data-qa="rules-layer-title" title="w1">Engineer 1<' in page
    assert ">Applies to Engineer 1 only.</p>" in page
    assert "<span>w1 (w2)</span>" in menu(bar, "agents")  # never a bare name that is another's id


def test_short_labels_drop_the_team_suffix_but_never_mislead():
    got = short_labels(
        {
            "t-eng1": ("Engineer 1 (Agent Hub)", ["Agent Hub"]),
            "o-eng1": ("Engineer 1 (Other)", ["Other"]),
            "lead": ("Lead (Claude Code, Mini)", []),
            "x-jar": ("Jarvis", []),
            "jarvis": ("Jarvis", []),
            "x-lead": ("Lead", []),
            "twin-a": ("Reviewer (Agent Hub)", ["Agent Hub"]),
            "twin-b": ("Reviewer (Agent Hub)", ["Agent Hub"]),
            "bare": (None, []),
        }
    )
    assert got["t-eng1"] == got["o-eng1"] == "Engineer 1"  # their teams tell them apart
    assert got["lead"] == "Lead Claude Code, Mini" and got["bare"] == "bare"
    assert got["x-jar"] == "Jarvis (x-jar)" and got["jarvis"] == "Jarvis"
    assert got["x-lead"] == "Lead (x-lead)"
    assert got["twin-a"].endswith("(twin-a)") and got["twin-b"].endswith("(twin-b)")
    # in no team but reading like a member: it must not pass for one; the member keeps the bare name
    got = short_labels(
        {"m": ("Engineer 1 (Alpha)", ["Alpha"]), "cc-x": ("Engineer 1", []), "solo": ("Helper", [])}
    )
    assert got == {"m": "Engineer 1", "cc-x": "Engineer 1 (cc-x)", "solo": "Helper"}


async def test_each_layer_is_named_exactly_where_a_rule_is_added(hub, fake):
    await team(hub)
    c = await login(hub)
    for layer, said in (
        ("team:alpha", "to Alpha team<"),
        ("team_role:alpha:lead", "to Alpha team · Leads<"),
        ("role:engineer", "to role engineer in all teams<"),
        ("agent:w1", "to w1<"),
        ("all", "to Everyone<"),
    ):
        page = (await c.get(f"/dashboard/rules/base?layer={layer}")).text
        assert said in part_of(page, 'data-qa="rules-add-title"', "</span>") + "<", layer


async def test_every_layer_says_in_one_line_which_agents_it_is_about(hub, fake):
    await team(hub)
    c = await login(hub)
    for layer, said in (
        ("all", "Applies to every agent (2)."),
        ("platform:claude_code", "Applies to every agent on Claude Code (2)."),
        ("platform:gemini", "Applies to every agent on Gemini (none today)."),
        ("team:alpha", "Applies to every member of Alpha team (1)."),
        ("team_role:alpha:engineer", "Applies to the engineers of Alpha team only (1)."),
        ("team_role:alpha:lead", "Applies to the leads of Alpha team only (none today)."),
        ("role:engineer", "Applies to every agent with the role engineer, in any team (1)."),
        ("agent:w2", "Applies to w2 only."),
    ):
        page = (await c.get(f"/dashboard/rules/base?layer={layer}")).text
        assert f">{said}</p>" in page, layer
    # an expired agent is named as such and counted nowhere
    async with hub.app.state.db.write() as w:
        await w.execute("UPDATE agents SET expires_at='2000-01-01T00:00:00Z' WHERE id='w1'")
    for layer, said in (
        ("all", "Applies to every agent (1)."),
        ("team:alpha", "Applies to every member of Alpha team (none today)."),
        ("team_role:alpha:engineer", "Applies to the engineers of Alpha team only (none today)."),
        (
            "role:engineer",
            "Applies to every agent with the role engineer, in any team (none today).",
        ),
        ("agent:w1", "Applies to w1 only (expired, so none today)."),
    ):
        page = (await c.get(f"/dashboard/rules/base?layer={layer}")).text
        assert f">{said}</p>" in page, layer


def test_a_team_goes_by_its_name_alone():
    who = {
        "teams": {"a": "Agent Hub", "q": "QA team", "x": "Team Rocket"},
        "archived": {"o": "Old team (archived)"},
    }
    assert view.scope_label("team_role", "a:lead", who) == "Agent Hub · Leads"
    assert view.scope_label("team_role", "q:engineer", who) == "QA team · Engineers"
    assert view.add_to("team", "a", who) == "Agent Hub"
    assert view.add_to("team", "x", who) == "Team Rocket"  # R8: never "team Team Rocket"
    assert view.add_to("team", "o", who) == "Old team (archived)"


async def test_a_rule_for_one_teams_leads_says_whom_it_reaches_then_writes_that_scope(hub, fake):
    await team(hub)
    c = await login(hub)
    form = {"layer": "team_role:alpha:lead", "rule_key": "compact_at_pct", "value": "40"}
    r = await c.post("/dashboard/rules-do/base/rule", data=form, headers=HX)
    assert "Affects 1 agent</strong>: w1" in r.text and fake.writes() == []
    assert ("POST", "/affects", {"scope_kind": "team_role", "scope_id": "alpha:lead"}) in fake.calls
    r = await c.post("/dashboard/rules-do/base/rule", data={**form, "confirm": "yes"}, headers=HX)
    assert "Saved." in r.text
    assert fake.writes()[-1][2] == {"value": 40, "locked": False, "conditions": {}, "note": "", "scope_kind": "team_role",
                                    "rule_key": "compact_at_pct", "scope_id": "alpha:lead"}  # fmt: skip
    fake.rulesets[0]["rules"].append(
        rule("r9", "base", "compact_at_pct", 30, "team_role", "alpha:lead")
    )
    landing = (await c.get("/dashboard/rules")).text
    exceptions = part_of(landing, 'aria-label="Exceptions"', "</section>")
    assert "Alpha team · Leads" in exceptions
    r = await c.post(
        "/dashboard/rules-do/base/rule-remove",
        data={"layer": "team_role:alpha:lead", "rule_id": "r9"},
        headers=HX,
    )
    assert "Alpha team · Leads" in r.text and "Affects 1 agent" in r.text


async def test_floors_lock_reach_and_an_archived_target(hub, fake):
    await team(hub)
    fake.rulesets[1]["rules"][0]["locked"] = True  # a lock that exists only inside a mode
    fake.rulesets[1]["schedules"][0]["target"] = "team:old"
    async with hub.app.state.db.write() as w:
        await w.execute(
            "INSERT INTO teams(id,name,host,status,created_at,updated_at) VALUES ('old','Old team','mini','archived','t','t')"
        )
    c = await login(hub)
    page = (await c.get("/dashboard/rules")).text
    floors = page[page.index('aria-label="Locked floors"') : page.index('aria-label="Exceptions"')]
    always, only = floors.split("Only while a mode is active")
    assert "No subagents" in always and "Notifying the owner" not in always
    assert "Notifying the owner" in only and "only while Overnight build is active" in only
    night = (await c.get("/dashboard/rules/night")).text
    assert '<option value="team:old" selected>Old team (archived)</option>' in night
    await c.post(
        "/dashboard/rules-do/base/rule-remove",
        data={"layer": "team:alpha", "rule_id": "r2"},
        headers=HX,
    )
    assert (
        "POST",
        "/affects",
        {"scope_kind": "team", "scope_id": "alpha", "locked": True},
    ) in fake.calls


async def test_owner_only_and_csrf_on_every_change(hub, fake):
    anon = client(hub.app)
    for path in (
        "/dashboard/fragments/rules-pill",
        "/dashboard/rules-do/effective",
        "/dashboard/agents/w1/rules",
    ):
        assert (await anon.get(path)).status_code == 401, path
    assert (await anon.get("/dashboard/rules")).status_code in (303, 401)
    posts = [
        "/dashboard/rules-do/activate", "/dashboard/rules-do/deactivate", "/dashboard/rules-do/rulesets",
        "/dashboard/rules-do/remove-exception", "/dashboard/rules-do/base/rule", "/dashboard/rules-do/base/rule-remove",
        "/dashboard/rules-do/night/schedule", "/dashboard/rules-do/night/schedule-remove",
        "/dashboard/rules-do/night/preset", "/dashboard/rules-do/night/preset-delete",
    ]  # fmt: skip
    data = {"rule_id": "r1", "schedule_id": "s1", "confirm": "yes"}
    c = await login(hub)
    for path in posts:
        assert (await anon.post(path, data=data, headers=HX)).status_code == 401, path
        assert (await c.post(path, data=data)).status_code == 403, path
        cross = {**HX, "Origin": "http://evil.example"}
        assert (await c.post(path, data=data, headers=cross)).status_code == 403, path
    assert fake.writes() == []
    public = getattr(hub.app.state, "public_app", None)
    if public is not None:
        assert not [r for r in public.routes if "/rules" in getattr(r, "path", "")]


class Missing:
    """What HubApi gets from a hub that has no /v1/rules."""

    async def call(self, request, method, path, **kw):  # noqa: ANN001
        return view.read(404, httpx.Response(404, json={"detail": "Not Found"}))


async def test_a_hub_without_the_rules_service_says_so(hub):
    hub.app.state.rules_api = Missing()
    c = await login(hub)
    page = await c.get("/dashboard/rules")
    assert page.status_code == 200 and "not available on this hub" in page.text
    assert (await c.get("/dashboard/fragments/rules-pill")).status_code == 200


def test_text_helpers():
    assert view.days_text(["mon", "tue", "wed", "thu", "fri"]) == "Mon–Fri"
    assert view.slug("  Ünïcode  & Co. ") == "unicode-co"
    assert view.exact_layer("agent:w1") == ("agent", "w1") and view.exact_layer("all") == (
        "all",
        None,
    )
    for bad in ("", "agent", "agent:", "nonsense:x", "all:x", "agent:a b", "team:../x"):
        assert view.exact_layer(bad) is None, bad
    assert view.exact_target("all") and view.exact_target("team:alpha")
    assert not any(view.exact_target(t) for t in ("", "team:", "alpha", "agent:w1"))


# ---------------------------------------------------------------- the quiet list (RULES-UI-A)
def composer(page: str) -> str:
    return part_of(page, 'data-qa="rules-add">', "</form></details>")


async def test_the_composer_is_closed_by_default_and_there_is_one_add_form(hub, fake):
    await team(hub)
    c = await login(hub)
    page = (await c.get("/dashboard/rules/base")).text
    assert '<details class="r-add" data-qa="rules-add">' in page  # no `open`
    assert page.count('data-qa="rule-add"') == 1 and "Custom rule (free text" not in page
    assert (
        '<label class="r-searchbox" hidden>' in page
    )  # rules.js shows it; the datalist works without
    assert 'list="r-catalog"' in composer(page) and "Effective for" not in page
    assert (
        '<details class="r-add" data-qa="rules-add-window">'
        in (await c.get("/dashboard/rules/night")).text
    )
    assert "style=" not in page and "<script>" not in page  # CSP: neither would run


async def test_the_add_search_leaves_out_what_this_layer_already_sets(hub, fake):
    await team(hub)
    c = await login(hub)
    everyone = composer((await c.get("/dashboard/rules/base?layer=all")).text)
    here = composer((await c.get("/dashboard/rules/base?layer=platform:claude_code")).text)
    assert 'data-key="compact_at_pct"' in everyone and 'data-key="compact_at_pct"' not in here
    assert (
        'data-key="no_subagents"' in here
        and 'data-find="No subagents No Agent or Task tools."' in here
    )
    # set only for one repo: still offered, so the unconditioned rule can be added
    fake.rulesets[0]["rules"][0]["conditions"] = {"repo": "x"}
    again = (await c.get("/dashboard/rules/base?layer=platform:claude_code")).text
    assert 'data-key="compact_at_pct"' in composer(again) and ">repo x</span>" in again
    assert 'class="r-val">55%</span>' in again


async def test_a_custom_reminder_is_added_through_the_same_form(hub, fake):
    await team(hub)
    c = await login(hub)
    form = composer((await c.get("/dashboard/rules/base?layer=all")).text)
    assert 'name="custom_name"' in form and 'data-qa="rule-custom"' in form
    sent = {
        "layer": "all",
        "rule_key": "",
        "custom_name": "Lint first",
        "value": "Lint first, then test.",
    }
    ask = await c.post("/dashboard/rules-do/base/rule", data=sent, headers=HX)
    assert 'data-qa="rules-confirm"' in ask.text and fake.writes() == []
    await c.post("/dashboard/rules-do/base/rule", data={**sent, "confirm": "yes"}, headers=HX)
    assert fake.writes()[-1][2]["rule_key"] == "custom:lint-first"
    assert fake.writes()[-1][2]["value"] == "Lint first, then test."


async def test_a_reminder_in_another_script_gets_a_generated_name(hub, fake):
    await team(hub)
    c = await login(hub)
    words = "पहले जाँच करो"
    sent = {"layer": "all", "custom_name": words, "value": words, "confirm": "yes"}
    await c.post("/dashboard/rules-do/base/rule", data=sent, headers=HX)
    assert re.fullmatch(r"custom:reminder-[0-9a-f]{8}", fake.writes()[-1][2]["rule_key"])
    assert fake.writes()[-1][2]["value"] == words


async def test_a_reminder_is_edited_in_a_multi_line_box_and_keeps_its_lines(hub, fake):
    await team(hub)
    c = await login(hub)
    page = (await c.get("/dashboard/rules/base?layer=agent:w1")).text
    row = part_of(page, 'data-rule="custom:house-style"', 'data-qa="rule-remove"')
    assert "<textarea" in row and 'type="text" data-qa="rule-value"' not in row
    words = "\r\n".join(["a" * 249, "b" * 250])  # 500 characters as the box counts them
    sent = {"layer": "all", "custom_name": "Two lines", "value": words, "confirm": "yes"}
    await c.post("/dashboard/rules-do/base/rule", data=sent, headers=HX)
    assert fake.writes()[-1][2]["value"] == "a" * 249 + "\n" + "b" * 250
    before = len(fake.writes())
    r = await c.post("/dashboard/rules-do/base/rule", data={**sent, "value": "x" * 501}, headers=HX)
    assert "Nothing changed." in r.text and len(fake.writes()) == before


async def test_removing_a_rule_is_confirmed_in_its_own_row(hub, fake):
    await team(hub)
    c = await login(hub)
    post = "/dashboard/rules-do/base/rule-remove"
    form = {"layer": "team:alpha", "rule_id": "r2", "inline": "1"}
    got = (await c.post(post, data=form, headers=HX)).text
    row = part_of(got, 'data-qa="rule-remove-confirm">', ">Keep</a>")
    assert "Remove No subagents?" in row and "Affects 1 agent</strong>: w1" in row
    assert (
        'name="confirm" value="yes"' in row
        and 'href="/dashboard/rules/base?layer=team%3Aalpha"' in row
    )
    assert (
        'data-qa="rules-confirm"' not in got and fake.writes() == []
    )  # no panel, nothing removed yet
    done = await c.post(post, data={**form, "confirm": "yes"}, headers=HX)
    assert "Rule removed." in done.text and fake.writes() == [("DELETE", "/rules/r2", None)]


async def test_an_agent_layer_lists_what_it_inherits_and_from_where(hub, fake):
    await team(hub)
    c = await login(hub)
    fake.preview["rules"] += [
        {"key": "compact_at_pct", "title": "Compact at", "value": 55, "locked": False, "enforcement": "reminder",
         "source": {"ruleset": "base", "scope_kind": "platform", "scope_id": "claude_code"}, "overridden": []},
        {"key": "custom:house-style", "title": "house-style", "value": HOSTILE, "locked": False, "enforcement": "reminder",
         "source": {"ruleset": "base", "scope_kind": "agent", "scope_id": "w1"}, "overridden": []},
    ]  # fmt: skip
    page = (await c.get("/dashboard/rules/base?layer=agent:w1")).text
    group = part_of(page, 'data-qa="rules-inherited">', "</section>")
    assert (
        "from preset Overnight build (Alpha team)" in group
        and "from Platform: Claude Code" in group
    )
    assert 'data-inherited="compact_at_pct"' in group and ">55%</span>" in group
    assert (
        'data-inherited="custom:house-style"' not in group
    )  # this layer's own: listed above, not twice
    assert 'data-rule="custom:house-style"' in page
    raw_markup_absent(page)
    # only an agent has the group, and nothing else asks the resolver
    for layer in ("all", "team:alpha", "platform:claude_code", "agent:gone"):
        fake.calls.clear()
        other = (await c.get(f"/dashboard/rules/base?layer={layer}")).text
        assert 'data-qa="rules-inherited"' not in other, layer
        assert not [x for x in fake.calls if x[1] == "/preview"], layer
    fake.fail[("GET", "/preview")] = view.ApiError(502, "the resolver is away")
    broken = (await c.get("/dashboard/rules/base?layer=agent:w1")).text
    assert "the resolver is away" in broken and "Nothing else applies" not in broken
