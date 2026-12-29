"""TASK-211: who the New Directive picker lists (from the agents table), how it is grouped, and the picker in a headless browser."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.console import picker
from hub.dashboard.router import templates
from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser

NOW = datetime(2026, 11, 26, 6, 0, tzinfo=UTC)
STATIC = Path(__file__).parents[2] / "hub" / "dashboard" / "static"


def iso(minutes: float) -> str:
    return (
        (NOW + timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def agent(aid: str, **kw) -> dict:
    return {"id": aid, "display_name": None, "kind": "claude_code", "lifecycle": "permanent", "scopes": '["hub:read","hub:tasks"]',
            "expires_at": None, "revoked_at": None, "status": None, "connected": 0, "heartbeat_at": None, "queue": 0, **kw}  # fmt: skip


def member(team: str, aid: str, role: str, parent: str | None, pos: int) -> dict:
    return {
        "team_id": team,
        "agent_id": aid,
        "role_title": role,
        "parent_agent_id": parent,
        "position": pos,
    }


AGENTS = [
    agent("lead-a", display_name="Zed", status="idle", connected=1, queue=2),
    agent("eng-a1"),
    agent("eng-a2", status="busy", heartbeat_at=iso(-1)),
    agent("sub-a", lifecycle="session"),  # a team member: listed although session
    agent("lead-b", status="idle", heartbeat_at=iso(-30)),
    agent(
        "cc-mini-x-1a2b", lifecycle="session", expires_at=iso(600)
    ),  # anonymous terminal session, not expired yet
    agent("worker-7", lifecycle="ephemeral"),
    agent("cc-named-by-hand"),  # the name looks like a session, the record does not: listed
    agent("gone", revoked_at=iso(-5)),
    agent("old", expires_at=iso(-5)),
    agent("brain-indexer", kind="sdk_worker"),
    agent("node-mini", kind="sdk_worker"),
    agent("prov", scopes='["hub:read","hub:provision"]'),
    agent("ayman", kind="human"),
    agent("system", kind="system"),
    agent("chat-app", kind="claude_app", display_name="claude.ai"),
    agent("solo", display_name="Alpha solo"),
]
TEAMS = [
    {"id": "zeta", "name": "zeta team", "lead_agent_id": "lead-b"},
    {"id": "alpha", "name": "Alpha team", "lead_agent_id": "lead-a"},
]
MEMBERS = [
    member("alpha", "lead-a", "Lead", None, 0),
    member("alpha", "eng-a1", "Engineer", "lead-a", 1),
    member("alpha", "eng-a2", "Engineer", "lead-a", 2),
    member("alpha", "sub-a", "Tester", "eng-a1", 3),
    member("zeta", "lead-b", "Lead", None, 0),
]


def ids(nodes: list[dict]) -> list:
    return [(n["id"], ids(n["children"])) if n["children"] else n["id"] for n in nodes]


def test_only_assignable_agents_are_listed_and_grouped_by_team() -> None:
    p = picker.build(AGENTS, TEAMS, MEMBERS, now=NOW)
    assert [g["name"] for g in p["groups"]] == [
        "Alpha team",
        "zeta team",
    ]  # alphabetical, whatever the case
    assert ids(p["groups"][0]["members"]) == [("lead-a", [("eng-a1", ["sub-a"]), "eng-a2"])]
    lead = p["groups"][0]["members"][0]
    assert lead["under"] == 3 and lead["online"] and lead["queue"] == 2
    assert [c["role"] for c in lead["children"]] == ["Engineer 1", "Engineer 2"]
    assert (
        lead["children"][1]["online"] and not p["groups"][1]["members"][0]["online"]
    )  # a stale heartbeat is offline
    assert [n["id"] for n in p["loose"]] == [
        "solo",
        "cc-named-by-hand",
        "chat-app",
    ]  # by shown name
    assert {n["id"]: n["pull_only"] for n in p["loose"]} == {
        "solo": False,
        "cc-named-by-hand": False,
        "chat-app": True,
    }
    assert p["team_rows"][0] == {
        "id": "alpha",
        "name": "Alpha team",
        "lead": "Zed (lead-a)",
        "queue": 2,
        "online": True,
        "size": 4,
    }


def test_a_broken_hierarchy_still_lists_everyone_once() -> None:
    loop = [member("alpha", "lead-a", "Lead", None, 0), member("alpha", "eng-a1", "E", "eng-a2", 1), member("alpha", "eng-a2", "E", "eng-a1", 2),
            member("alpha", "sub-a", "T", "not-listed", 3)]  # fmt: skip
    g = picker.build(AGENTS, TEAMS[1:], loop, now=NOW)["groups"][0]
    flat = json.dumps(ids(g["members"]))
    assert all(flat.count(f'"{a}"') == 1 for a in ("lead-a", "eng-a1", "eng-a2", "sub-a"))
    no_lead = picker.build(
        AGENTS, [{"id": "alpha", "name": "A", "lead_agent_id": "gone"}], MEMBERS[1:3], now=NOW
    )
    assert ids(no_lead["groups"][0]["members"]) == ["eng-a1", "eng-a2"]


def page(assignable: dict, preset: str = "") -> str:
    return templates.env.get_template("console/teams/_new_directive.html").render(
        assignable=assignable, preset=preset
    )


def test_names_are_escaped_and_the_wording() -> None:
    p = picker.build([agent("x1", display_name='<img src=x onerror="boom()">')], [], [], now=NOW)
    html = page(p)
    # the label loses the brackets (TASK-241b), the template escapes what is left, and the verified id is beside it
    assert "<img" not in html and 'onerror="boom' not in html
    assert "img src=x onerror=&#34;boom&#34; (x1)" in html
    assert (
        ">Agents</span>" in html
        and ">Agent teams</span>" in html
        and "People" not in html
        and "Not in a team" in html
    )
    assert "No agent can take a directive" in page(picker.build([], [], [], now=NOW))


SCRIPT = """
(function () {
  var fails = [], n = 0;
  function ok(c, m) { n += 1; if (!c) fails.push(m); }
  function until(cond) { return new Promise(function (r) { var end = Date.now() + 10000; (function look() { if (cond() || Date.now() > end) r(); else setTimeout(look, 10); })(); }); }
  var $ = function (s) { return document.querySelector(s); };
  var shown = function () { return Array.prototype.filter.call(document.querySelectorAll("[data-assign=people] .pk-node input"), function (i) { return i.offsetParent !== null; }).map(function (i) { return i.value; }); };
  var key = function (el, k) { el.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true })); };
  $("#open").click();
  until(function () { return !!$("#dform[data-init]"); }).then(function () {
    var q = $("[data-assign=people] [data-pk-search]"), more = $("[data-assign=people] .pk-more");
    ok(JSON.stringify(shown()) === JSON.stringify(["lead-a", "lead-b", "solo", "cc-named-by-hand", "chat-app"]), "collapsed: leads and agents in no team: " + shown());
    ok(more.textContent === "+3 agents" && more.getAttribute("aria-expanded") === "false", "the disclosure says how many are under the lead");
    q.focus(); key(q, "ArrowDown"); ok(document.activeElement.value === "lead-a", "arrow down from the search goes to the first row");
    key(document.activeElement, "ArrowRight"); ok(more.getAttribute("aria-expanded") === "true" && shown().indexOf("eng-a1") > 0, "arrow right opens");
    key(document.activeElement, "ArrowDown"); ok(document.activeElement.value === "eng-a1", "arrows walk the visible rows");
    key(document.activeElement, "ArrowRight"); key(document.activeElement, "ArrowDown"); ok(document.activeElement.value === "sub-a", "a sub-lead opens further");
    key(document.activeElement, "ArrowLeft"); ok(document.activeElement.value === "eng-a1", "arrow left goes up to the parent");
    key(document.activeElement, "ArrowLeft"); ok(shown().indexOf("sub-a") < 0, "arrow left closes an open one");
    document.activeElement.click(); $("[name=title]").value = "T"; $("[name=done]").value = "D"; $("[name=title]").dispatchEvent(new Event("input", { bubbles: true }));
    ok(!$("[data-create]").disabled, "a checked member is an assignee");
    q.value = "tester"; q.dispatchEvent(new Event("input", { bubbles: true }));
    ok(JSON.stringify(shown()) === JSON.stringify(["lead-a", "eng-a1", "sub-a"]), "search shows the match with the people above it: " + shown());
    q.value = "claude.ai"; q.dispatchEvent(new Event("input", { bubbles: true })); ok(JSON.stringify(shown()) === JSON.stringify(["chat-app"]), "search by name: " + shown());
    key(q, "Enter"); ok($("input[value=chat-app]").checked, "enter picks the only match and does not submit");
    q.value = "zeta"; q.dispatchEvent(new Event("input", { bubbles: true })); ok(JSON.stringify(shown()) === JSON.stringify(["lead-b"]), "search by team name: " + shown());
    q.value = "nobody"; q.dispatchEvent(new Event("input", { bubbles: true })); ok(shown().length === 0 && $("[data-assign=people] .pk-none").offsetParent !== null, "no match says so");
    q.value = ""; q.dispatchEvent(new Event("input", { bubbles: true })); ok(shown().indexOf("eng-a1") > 0, "a branch with a checked member stays open");
    ok($("input[value=eng-a1]").checked && $("input[value=chat-app]").checked, "searching never loses what was checked");
    // TASK-211b: what is selected stays visible, whatever search or a closed branch hides
    var chips = function () { return Array.prototype.map.call(document.querySelectorAll("[data-assign=people] .pk-chip"), function (c) { return c.getAttribute("data-value"); }); };
    var sel = function () { var c = $("[data-assign=people] .pk-count"); return c ? c.textContent : null; };
    ok(JSON.stringify(chips()) === JSON.stringify(["eng-a1", "chat-app"]) && sel() === "2 selected", "chips and count: " + chips() + " / " + sel());
    ok($("#need").textContent.indexOf("2 selected") >= 0, "the footer says how many: " + $("#need").textContent);
    q.value = "nobody"; q.dispatchEvent(new Event("input", { bubbles: true }));
    ok(chips().length === 2 && $("[data-assign=people] .pk-chip").offsetParent !== null, "chips stay when the search hides the rows");
    q.value = ""; q.dispatchEvent(new Event("input", { bubbles: true }));
    document.querySelector("[data-assign=people] .pk-more").click();   // close the branch holding eng-a1
    ok(shown().indexOf("eng-a1") < 0 && chips().indexOf("eng-a1") >= 0, "a chip stays when its branch is closed");
    var chip = $("[data-assign=people] .pk-chip[data-value=eng-a1]");
    ok(chip.getAttribute("type") === "button" && /Remove/.test(chip.getAttribute("aria-label")), "a chip is a labelled button");
    chip.click();
    ok(!$("input[value=eng-a1]").checked && JSON.stringify(chips()) === JSON.stringify(["chat-app"]) && sel() === "1 selected", "taking a chip off unchecks it");
    $("[data-assign=people] .pk-chip").click();
    ok(chips().length === 0 && sel() === "" && $("[data-create]").disabled && document.activeElement === q, "taking the last one off disables Create and returns to the search");
    var team = $("input[name=scope][value=team]"); team.click();
    ok($("[data-assign=people]").hidden && !$("[data-assign=team]").hidden && $("[data-create]").disabled, "agent teams view: nothing chosen yet");
    $("input[name=assignees][value=alpha]").click(); ok(!$("[data-create]").disabled, "one team is an assignee");
    var tc = $("[data-assign=team] .pk-chip"); ok(tc && tc.textContent.indexOf("Alpha team") === 0 && $("#need").textContent.indexOf("1 selected") >= 0, "the chosen team is shown too");
    var data = new FormData($("#dform")); ok(JSON.stringify(data.getAll("assignees")) === JSON.stringify(["alpha"]), "only the team is sent: " + data.getAll("assignees"));
    ok(document.documentElement.scrollWidth <= window.innerWidth, "no sideways scroll");
    document.getElementById("out").textContent = JSON.stringify({ n: n, fails: fails });
  }).catch(function (e) { document.getElementById("out").textContent = JSON.stringify({ n: n, fails: fails.concat("exception: " + e) }); });
})();
"""


@pytest.mark.parametrize("window", ["1280,900", "390,844"])
def test_the_picker_in_a_browser(tmp_path: Path, window: str) -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    form = page(picker.build(AGENTS, TEAMS, MEMBERS, now=NOW))
    css = "".join(
        f'<link rel="stylesheet" href="{(STATIC / c).as_uri()}">'
        for c in ("os.css", "teams.css")
        if (STATIC / c).exists()
    )
    html = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{css}<pre id="out" hidden>PENDING</pre>'
            f'<button id="open" data-drawer="/form">new</button><aside id="t-drawer" class="t-drawer" hidden></aside><template id="tpl">{form}</template>'
            "<script>window.htmx = { ajax: function (m, u, o) { document.querySelector(o.target).replaceChildren(document.getElementById('tpl').content.cloneNode(true)); return Promise.resolve(); }, trigger: function () {} };</script>"
            f'<script src="{(STATIC / "teams.js").as_uri()}"></script><script>{SCRIPT}</script>')  # fmt: skip
    f = tmp_path / "picker.html"
    f.write_text(html)
    res = run_page(b, f, f"--window-size={window}", "--allow-file-access-from-files")
    assert res["n"] >= 27 and res["fails"] == [], res
