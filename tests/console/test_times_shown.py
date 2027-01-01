"""Every time Ayman reads is in his zone (hub/console/timefmt.py; in the browser static/fmt.js). The class that this file keeps out: the
first ten letters of a stored UTC time (an evening then shows the next day), a clock formatted in UTC, and the host's own zone, which
in a container is UTC. The hub stores UTC, so each place that cuts or formats a time by itself is listed here with why it may."""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hub.console import brain_health, dod, timefmt
from hub.delivery import digest, hook_presence, librarian_gate, quota
from hub.oauth import families
from hub.teams import ask_owner, blockers, common
from tests.console.test_console import HX, fake_probe, login
from tests.console.test_teams_db import make_team

HUB = Path(__file__).resolve().parents[2] / "hub"
WEB = HUB / "dashboard"

KEY = "a key, a day's counter or a comparison: stored, never shown"
UTC_DAY = "a count per day of UTC: what was counted that way cannot be put into his days afterwards"
ZONED = "already in his zone: the caller gives it, or the setting of the feature does"
AGENTS = (
    "only agents read it, and it says UTC (or gives the whole time as it is stored, with its Z)"
)
CLOCK = "a time of day from the settings, by the clock of the host that runs the hub: when to run, not what is shown"
TOOL = "a report on the command line, or an error for whoever writes the code"

MAY = {
    "ISO 8601 with the offset for an app to read, as its spec asks: never shown by the hub": "console/owner_view.py:_stamp",
    KEY: """
        bridges/slack_ring.py:status,_ring cost/__init__.py:repeats delivery/wake.py:_reserve gates/admissions.py:_first_today
        gates/service.py:check items/store.py:purge collectors/calendar.py:pointer_of sources/queue.py:purge oauth/families.py:_ran_out_long_ago mcp/board_tools.py:with_card""",
    UTC_DAY: "console/brain_health.py:shape_health teams/waitmetrics.py:team_day",
    ZONED: """
        console/dod.py:_day console/home.py:build console/plan_meter.py:_when,projection delivery/deadman.py:_clock
        delivery/digest.py:post_daily facts/card.py:day,_build,note_text items/plan.py:_at messages/attention.py:quiet_until,collect
         console/home_next_view.py:body,day_word,when teams/pipeline.py:_in_quiet_hours sources/hand.py:day_of""",
    AGENTS: """
        bridges/slack_ring.py:ring_text delivery/email_ring.py:subject delivery/wake.py:_retry
        gates/recorder.py:silence,sweep mcp/teams_tools.py:<module> messages/breaks.py:_said owners/service.py:_give,_not_claimed teams/waits.py:jobs""",
    CLOCK: "delivery/digest.py:daily_loop delivery/unread.py:reach",
    TOOL: "cli.py:persona_list items/store.py:iso teams/derive.py:_in_time",
}

TIMES = re.compile(
    r"\w_at\b|\b(?:at|ts|since|until|due|stamp|when|day|iso|now|last|first_seen|last_seen)\b"
)
CLOCKS = re.compile(r"%-?[HIMbBaAdYmyjp]")
CUTTERS = (
    "clean",
    "trunc",
)  # these shorten a text: a stored time cut by one is a UTC day or minute all the same
STORED = re.compile(r"(?:_at|^until|^since|^deadline|^due|^expires|^last_seen)$")
SQL = re.compile(r"\b(?:SELECT|WHERE|UPDATE|AND|FROM|julianday)\b")


def listed() -> dict[str, str]:
    out: dict[str, str] = {}
    for why, places in MAY.items():
        for place in places.split():
            path, names = place.split(":")
            for name in names.split(","):
                assert f"{path}:{name}" not in out, f"{path}:{name} is listed twice"
                out[f"{path}:{name}"] = why
    return out


def raw(value: ast.AST) -> bool:
    """A time as it is stored, straight from its row: r["at_what"], x.until, r["seen_at"] or "never"."""
    if isinstance(value, ast.BoolOp):
        return any(raw(v) for v in value.values)
    if isinstance(value, ast.Attribute):
        return bool(STORED.search(value.attr))
    return (
        isinstance(value, ast.Subscript)
        and isinstance(value.slice, ast.Constant)
        and bool(STORED.search(str(value.slice.value)))
    )


def own(node: ast.AST) -> list[ast.AST]:
    """What belongs to this function, or to the module itself: not what stands in a function inside it."""
    out, todo = [], [node]
    while todo:
        n = todo.pop()
        out.append(n)
        todo += [
            x
            for x in ast.iter_child_nodes(n)
            if not isinstance(x, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
    return out


def cuts(scope: ast.AST) -> list[str]:
    """What this function makes of a time by itself."""
    nodes = own(scope)
    docs = {
        id(n.value) for n in nodes if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
    }
    out = []
    for n in nodes:
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
            upper, source = n.slice.upper, ast.unparse(n.value)
            if isinstance(upper, ast.Constant) and upper.value in (10, 13, 16, 19):
                if TIMES.search(source) and not isinstance(n.value, ast.ListComp):
                    out.append(ast.unparse(n))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            form, of = n.args[-1] if n.args else None, ast.unparse(n.func.value)
            if n.func.attr == "astimezone" and form is None:
                out.append(ast.unparse(n))
            elif n.func.attr == "strftime" and isinstance(form, ast.Constant):
                if "T%H" not in str(form.value):  # that is how a time is stored
                    out.append(ast.unparse(n))
            elif n.func.attr in ("split", "partition") and isinstance(form, ast.Constant):
                if form.value == "T" and TIMES.search(of):
                    out.append(ast.unparse(n))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in CUTTERS:
            if len(n.args) == 2 and isinstance(n.args[1], ast.Constant):
                if n.args[1].value in (10, 13, 16, 19) and TIMES.search(ast.unparse(n.args[0])):
                    out.append(ast.unparse(n))
        elif isinstance(n, ast.JoinedStr):
            words = "".join(str(v.value) for v in n.values if isinstance(v, ast.Constant))
            if " " in words.strip() and not SQL.search(words):  # a sentence, not a key
                out += [
                    ast.unparse(v.value)
                    for v in n.values
                    if isinstance(v, ast.FormattedValue) and not v.format_spec and raw(v.value)
                ]
        elif isinstance(n, ast.FormattedValue) and n.format_spec:
            if CLOCKS.search(ast.unparse(n.format_spec)):
                out.append(ast.unparse(n))
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
            if n.value != "UTC" and re.search(r"\bUTC\b", n.value) and r"\d" not in n.value:
                out.append(repr(n.value))
    return out


def in_python() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in sorted(HUB.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module):
                name = "<module>" if isinstance(node, ast.Module) else node.name
                if got := cuts(node):
                    key = f"{path.relative_to(HUB).as_posix()}:{name}"
                    out[key] = out.get(key, []) + got
    return out


@pytest.mark.guard
def test_no_time_is_cut_or_formatted_outside_the_one_helper():
    found, may = in_python(), listed()
    new = {k: v for k, v in found.items() if k not in may}
    assert not new, f"use hub/console/timefmt.py, or list it above with why it is right: {new}"
    assert not (gone := set(may) - set(found)), f"no longer there, take it off the list: {gone}"


@pytest.mark.guard
@pytest.mark.parametrize(
    "bad",
    [
        'str(h.get("at", ""))[:10]',
        'row["updated_at"][:16].replace("T", " ") + "Z"',
        'datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M UTC")',
        'datetime.fromisoformat(ts).astimezone().strftime("%H:%M")',
        'f"{when:%d %b}"',
        'f"{x} UTC"',
        'clean(f.get("first_seen"), 10)',
        'row["created_at"].split("T")[0]',
        'f"parked until {row["until"]} by {who}"',
        'f"signed in {t.last_used_at or "never"}, "',
    ],
)
def test_the_scan_sees_each_form_of_it(bad):
    assert cuts(ast.parse(f"def f():\n    return {bad}").body[0]) and cuts(ast.parse(f"x = {bad}"))


# a template prints a time only through a filter. What an attribute holds is read by fmt.js (datetime, title) or by a script
FILTERED = re.compile(r"\|\s*(?:t12|d12|w12|ctime|selectattr|length)\b")
HOLDS = re.compile(
    r"(?:\w_at|(?<=\.)(?:at|ts|since|until|deadline|expires)|^\s*(?:since|until|deadline|expires))\b"
    r"""|\[["'](?:at|ts|since|until|\w+_at)["']\]"""
)
CUT = re.compile(r"(?:_at|\bat|\bts|since|until|due)\b[^|\s]*\[(?:0?:1[0369]|11:16|5:10)\]")
PRINTS = re.compile(r"\{\{(.*?)\}\}|\{%-?\s*set\b(.*?)%\}", re.S)
ATTRIBUTE = re.compile(r"""(?:datetime|title|value|data-[\w-]+)=["'][^"'<>]*$""")
TEXT_ALREADY = {  # these are words made with timefmt, not times
    "_agent_drawer.html": ("{{ c.probe.at }}", "{{ c.token.expires }}"),
    "security.html": ("{{ r.expires }}",),
    "_needs_card.html": ("{{ r.ask.deadline }}",),
    "_brain_health.html": ("{{ h.eval.at }}",),
    "_rules_ask.html": ("{{ ask.until }}",),
    "_discussion.html": ("{{ m.at }}",),
    "_online.html": ("{{ a.since }}",),
    "_plan_meter.html": ("{{ m.seen_at }}",),
    "_brain_proposals.html": ("{{ r.since }}",),
    "_brain_findings.html": ("{{ r.since }}",),
    "_ask.html": ("{{ x.at }}",),
    "_project.html": ("{{ x.deadline }}",),
}


def raw_times(name: str, text: str) -> list[str]:
    out = []
    for m in PRINTS.finditer(text):
        printed = m[1] is not None
        said = m[1] if printed else m[2]
        # `x if t.at else y` only asks whether there is one
        shown = re.sub(r"\bif\b.*?(?=\belse\b|$)", "", said, flags=re.S)
        before = text[max(0, m.start() - 80) : m.start()]
        if CUT.search(said):
            out.append(m[0])
        elif printed and HOLDS.search(shown) and not FILTERED.search(shown):
            if not ATTRIBUTE.search(before) and m[0] not in TEXT_ALREADY.get(name, ()):
                out.append(m[0])
    return out


@pytest.mark.guard
def test_no_template_prints_a_stored_time():
    found = {
        p.name: got
        for p in (WEB / "templates").rglob("*.html")
        if (got := raw_times(p.name, p.read_text(encoding="utf-8")))
    }
    assert not found, f"use a filter (t12, d12, w12): {found}"
    all_of_them = {p.name: p.read_text(encoding="utf-8") for p in (WEB / "templates").rglob("*.html")}  # fmt: skip
    for name, listed_ in TEXT_ALREADY.items():
        assert all(x in all_of_them[name] for x in listed_), f"no longer there: {name}"
    assert raw_times("x", "<p>parked until {{ t.parked.until[:10] }}</p>")
    for shown in (
        "t.updated_at",
        'expires or "never"',
        't.at or "-"',
        't["at"]',
        '"since " ~ t.since',
        "t.at if t.at else 0",
    ):
        assert raw_times("x", "<p>{{ " + shown + " }}</p>"), shown
    assert not raw_times("x", '<time datetime="{{ m.sent_at }}">{{ m.sent_at|t12 }}</time>')


SHOWN = re.compile(
    r"\.(?:title|textContent|innerText)\s*=\s*(?:[^;?]*\+\s*)?(?:\w+\.)*(?:iso|\w+_at)\b(?!\))"
    r"|\b(?:el|h|createTextNode)\((?:[^();]*[,+]\s*)?(?:\w+\.)+\w+_at\s*[,)+]"
    r'|setAttribute\("title",\s*(?:\w+\.)*(?:iso|\w+_at)\b'
)
# a clock or a day in the zone of the browser, or in UTC
VIEWERS = re.compile(r"\.(?:toLocale\w*String|to(?:Time|Date|UTC)String|get(?:UTC)?(?:Hours|Minutes|Date|Day|Month|FullYear))\(")  # fmt: skip


def shown_raw(text: str) -> list[str]:
    return [m[0] for scan in (SHOWN, VIEWERS) for m in scan.finditer(text)]


@pytest.mark.guard
def test_no_script_shows_a_stored_time():
    found = {
        p.name: shown_raw(p.read_text(encoding="utf-8"))
        for p in (WEB / "static").glob("*.js")
        if not p.name.endswith(".min.js") and p.name != "fmt.js"
    }
    assert not {k: v for k, v in found.items() if v}, found
    for bad in (
        'meta.textContent = "#" + m.seq + " " + m.sent_at + " x";',
        't.title = iso || "";',
        'li.appendChild(el("span", "ts", m.sent_at));',
        'li.appendChild(doc.createTextNode("at " + m.sent_at));',
        't.setAttribute("title", m.sent_at);',
        "t.textContent = new Date(m.sent_at).toLocaleTimeString();",
        'x = d.getHours() + ":" + d.getMinutes();',
    ):
        assert shown_raw(bad), bad
    assert not shown_raw('t.title = window.Fmt ? window.Fmt.full(iso) : "";')
    assert not shown_raw('t.setAttribute("datetime", m.sent_at || "");')


# ------------------------------------------------------------------------------------------------ what he sees
@pytest.fixture
def central(monkeypatch):
    """His zone, a hub whose host is in another, and an evening in Dallas that is already the next day in UTC."""
    monkeypatch.delenv("HUB_WAKE_TIMEZONE", raising=False)
    monkeypatch.setattr(timefmt, "now", lambda: _now(2026, 12, 29, 21, 30))
    assert timefmt.zone_name() == "America/Chicago"


def _now(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=timefmt.ZoneInfo("America/Chicago"))  # type: ignore[misc]


EVENING = "2026-12-30T01:15:00.000Z"  # 29 Dec, 7:15 PM in Dallas


def test_an_evening_keeps_its_day(central):
    assert timefmt.d12(EVENING) == "Today" and timefmt.on12(EVENING) == "Dec 29"
    assert (
        timefmt.at12(EVENING) == "Dec 29, 7:15 PM CT" and timefmt.wd12(EVENING) == "Tue 7:15 PM CT"
    )
    assert timefmt.ymd(EVENING) == "2026-12-29"
    # both sides of his midnight, and of the turn of the year
    assert timefmt.at12("2026-12-29T05:59:59Z") == "Dec 28, 11:59 PM CT"
    assert timefmt.at12("2026-12-29T06:00:00Z") == "Dec 29, 12:00 AM CT"
    assert timefmt.at12("2027-01-01T05:59:59Z") == "Dec 31, 11:59 PM CT"
    assert timefmt.on12("2027-01-01T06:00:00Z") == "Jan 1, 2027"
    assert timefmt.at12(None) == timefmt.on12("") == timefmt.wd12("x") == timefmt.ymd(None) == ""


def test_the_clock_change_moves_midnight(central):
    """Winter ends on 14 March 2027: midnight in Dallas is 06:00 in UTC the day before it and 05:00 the day after."""
    assert timefmt.on12("2027-03-14T05:30:00Z") == "Mar 13, 2027"
    assert timefmt.on12("2027-03-15T05:30:00Z") == "Mar 15, 2027"
    assert timefmt.at12("2027-03-14T07:59:00Z").endswith("1:59 AM CT")
    assert timefmt.at12("2027-03-14T08:00:00Z").endswith("3:00 AM CT")
    # autumn: 1:30 is there twice, and both are 7 November
    twice = {timefmt.at12(f"2027-11-07T0{h}:30:00Z") for h in (6, 7)}
    assert twice == {"Nov 7, 2027, 1:30 AM CT"}


@pytest.mark.parametrize("day", ["2027-01-15", "2027-07-15", "2027-03-14", "2027-11-07"])
def test_a_day_that_was_given_is_the_day_that_is_shown(central, day):
    """Read as midnight UTC, "until 15 January" was shown as the 14th."""
    start, end = timefmt.day_given(day), timefmt.day_given(day, end=True)
    assert start and end and timefmt.ymd(start) == timefmt.ymd(end) == day
    assert timefmt.clock(start.astimezone(timefmt.ZoneInfo(timefmt.zone_name()))) == "12:00 AM CT"
    assert timefmt.ymd(common.due(day)) == day
    assert timefmt.ymd(blockers.date(day, at=datetime(2026, 12, 29, tzinfo=UTC))) == day
    assert blockers.date(f"{day}T09:00Z", at=datetime(2026, 12, 29, tzinfo=UTC)) == f"{day}T09:00:00.000Z"  # fmt: skip
    for form in ("%Y%m%d", "%G-W%V-%u"):  # the same day, written another way
        assert timefmt.day_given(start.strftime(form)) == start
    for other in ("2027-13-01", "2027-01-15T00:00", "next week", ""):
        assert timefmt.day_given(other) is None


async def test_the_activity_and_the_due_date_of_a_directive_show_his_day(hub, central):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    made = await hub.client.post(
        "/v1/directives",
        headers=hub.h(hub.admin),
        json={"title": "Ship it", "definition_of_done": "It is live", "due_at": "2027-01-15", "assign": {"team_id": "real1"}},
    )  # fmt: skip
    assert made.status_code == 201, made.text
    did = made.json()["id"]
    async with hub.db.write() as w:
        await w.execute(
            "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES ('x', ?, 'w1', 'directive.evening', ?, '{}')",
            (EVENING, did),
        )
    page = (await c.get(f"/dashboard/work/directives/{did}")).text
    history = page.split("<h4>Activity</h4>")[1]
    # only the row of that evening: the hub's own rows carry the real clock, which said "Dec 30" on 30 Dec 2026
    rows = [row for row in history.split("</div>") if "directive.evening" in row]
    assert len(rows) == 1 and "Today · directive.evening" in rows[0]
    assert "Dec 30" not in rows[0] and "Tomorrow" not in rows[0]
    assert "<dt>Due</dt><dd>Jan 15, 2027</dd>" in page


async def test_a_new_token_says_in_his_time_when_it_runs_out(hub, central, monkeypatch):
    from hub.agents import service
    from tests.console.test_confirm import ct_of

    async def rotated(_db, _by, agent_id):
        return service.Created(id=agent_id, token="ahk_x", expires_at="2027-03-01T02:00:00.000Z")

    await hub.make("w1")
    c = await login(hub)
    url = "/dashboard/agents/w1/rotate"
    ct = ct_of((await c.post(url, headers=HX)).text)
    monkeypatch.setattr(service, "rotate_token", rotated)
    page = (await c.post(url, headers=HX, data={"confirm": "yes", "ct": ct})).text
    assert "(expires Feb 28, 2027, 8:00 PM CT)" in page


async def test_the_due_date_of_the_form_is_that_day(hub, central):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    form = {"scope": "team", "title": "Ship", "done": "Live", "assignees": "real1"}  # fmt: skip
    for due, code in (("2031-01-31", 200), ("9999-12-31T23:59-06:00", 422), ("2031-02-30", 422)):
        r = await c.post("/dashboard/work/directives", headers=HX, data={**form, "due": due})
        assert (r.status_code < 300) is (code == 200), (due, r.status_code, r.text[:200])
    [row] = await hub.db.fetchall("SELECT due_at, target_date FROM goals")
    assert tuple(row) == ("2031-02-01T05:59:59.000Z", "2031-01-31")


def test_brain_health_shows_his_time(central):
    raw = {
        "eval": {"at": datetime(2026, 12, 29, 1, 15, tzinfo=UTC).timestamp()},
        "usage": {"gate": [{"at": EVENING, "decision": "ran", "reason": "3 notes changed"}, {"at": "?", "decision": "x"}]},
    }  # fmt: skip
    got = brain_health.shape_health(raw)
    assert got["eval"]["at"] == "Yesterday 7:15 PM CT"
    assert got["usage"]["gate"][0] == "7:15 PM CT ran: 3 notes changed"
    assert got["usage"]["gate"][1].startswith("? x")
    rows = brain_health.shape_findings({"findings": [{"kind": "orphan", "first_seen": EVENING}]})
    assert rows["rows"][0]["since"] == "Today"
    said = brain_health.shape_proposals({"proposals": [{"at": "2026-12-24T03:00:00Z"}]}, {})
    assert said["rows"][0]["since"] == "Dec 23"


def test_the_red_team_line_names_the_day_it_ran_there(central):
    head = "# Red-team of w, 2026-12-24 03:00 UTC\n"
    assert dod._day(dod._run_time(head, "2026-12-24"), head) == "Dec 23"
    # an old report names only a day: that day
    assert dod._day(dod._run_time("", "2026-12-24"), "") == "Dec 24"


async def test_the_messages_to_him_say_his_time(hub, central):
    assert quota.hhmm(EVENING) == hook_presence.local_hhmm(EVENING) == "7:15 PM CT"
    assert ask_owner.hhmm(EVENING) == "Tue 7:15 PM CT"
    row = dict.fromkeys(("done", "in_progress", "input_required", "directives_to_ack", "questions_open", "unread_by_ayman", "open_ledger_lines"), 0)  # fmt: skip
    text = digest.render([{**row, "agent": "w1", "team": None, "blocked_on": [], "last_seen": EVENING, "context_pct": None}], "2026-12-29T03:30:00.000Z")  # fmt: skip
    assert "seen Dec 29, 7:15 PM CT" in text and "(since Dec 28, 9:30 PM CT)" in text
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('librarian_changes','0',?)",
            (EVENING,),
        )
    gate = librarian_gate.Gate(Path("/nowhere"), Path("/nowhere"))
    why = await librarian_gate.decide(hub.db, gate, 0, "librarian", "r", datetime.now(UTC))
    assert why and why.endswith("(last report of the indexer: Dec 29, 7:15 PM CT)")
    await hub.make("cloudy")
    async with hub.db.write() as c:
        await families._warn(c, "cloudy", "2027-01-05T02:00:00.000Z")
    said = await hub.db.fetchone("SELECT body FROM messages WHERE body LIKE '%runs out on%'")
    assert "it runs out on Jan 4, 2027." in said["body"]
