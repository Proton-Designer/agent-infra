"""WIDGET-ACCESS: the reads of what is Ayman's, for a connector he grants `hub:owner_view`. Without it nothing shows the tools
exist; with it they only read. Every text here is made up: the repo is public."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import owner_view_lost, personas
from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.console import answerable, needs_card, owner_view
from hub.db.util import new_id, now
from hub.delivery import plan
from hub.mcp import tool_lists
from hub.oauth.service import OAuthError, checked_grant
from hub_teams import signins
from tests.mcp.conftest import Env, open_env, parse

DOOR, OTHER, LOCAL = "oauth-claude-ai-aaaa", "oauth-claude-ai-bbbb", "worker"
NEW = {
    "owner_needs",
    "plan_usage",
    "scratchpad_list",
    "scratchpad_add",
    "project_progress",
    "start_next",
    "now_done",
}


async def set_up(env: Env) -> None:
    await agents.create_permanent(
        env.app.state.db, None, id="ayman", kind="human", tier="owner",
        scopes=sorted(sc.TIER_MAX_SCOPES["owner"]), allow_owner=True,
    )  # fmt: skip
    await env.agent(LOCAL)
    for who in (DOOR, OTHER):  # a public connector as it is made: never with the scope
        await env.agent(who, kind="claude_app", tier="public")
    await agents.change_scopes(env.app.state.db, "ayman", DOOR, [sc.OWNER_VIEW], grant=True)


async def listed(s) -> dict:
    return {t.name: t for t in (await s.list_tools()).tools}


async def call(s, tool: str, **args):
    r = await s.call_tool(tool, args)
    return r.is_error, parse(r)


def test_the_scope_is_in_no_default_and_is_never_handed_down():
    for tier in ("local", "external"):
        assert sc.OWNER_VIEW not in sc.TIER_MAX_SCOPES[tier]
    assert sc.OWNER_VIEW in sc.TIER_MAX_SCOPES["public"]  # he can grant it there
    assert sc.OWNER_VIEW in sc.NEVER_DELEGATED
    with pytest.raises(OAuthError):  # no approval page can hand it out
        checked_grant(["hub:read", sc.OWNER_VIEW])


async def test_without_the_scope_the_tools_are_not_there_and_a_call_is_refused(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(OTHER) as s:
            assert not NEW & set(await listed(s))
            for tool in NEW - {"scratchpad_add"}:  # it needs an argument; asked below
                bad, said = await call(s, tool)
                assert bad and "403: missing scope hub:owner_view" in str(said), tool
            bad, me = await call(s, "whoami")
            assert not bad and "owner_needs" not in str(me)
        given = await env.app.state.mcp.offer("claude_app", "public")
        assert not NEW & set(given.names)  # so no "new tools" note ever names them
        had = await tool_lists.noted(env.app.state.db, OTHER)
        assert had is not None and not NEW & had.names


async def test_the_holder_sees_them_as_reads_and_so_are_the_two_old_ones_it_polls(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(DOOR) as s:
            tools = await listed(s)
            assert NEW <= set(tools)
            assert tools["scratchpad_add"].annotations.read_only_hint is False  # the one that adds
            for name in (*(NEW - {"scratchpad_add"}), "list_agents", "get_history"):
                assert tools[name].annotations.read_only_hint is True, name
            assert "account" not in tools["plan_usage"].input_schema["properties"]


async def test_a_persona_of_the_holder_does_not_get_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_CHAT_KEYS", "1")
    try:
        async with open_env(tmp_path) as env:
            await set_up(env)
            await personas.create(env.app.state.db, "ayman", "chat-one", DOOR, "one chat")
            async with env.session(DOOR) as s:
                bad, said = await call(s, "owner_needs", persona="chat-one")
                assert bad and "hub:owner_view" in str(said)
    finally:
        personas.configure(False)


async def test_a_local_agent_has_its_plan_usage_as_before_and_no_owner_needs(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(LOCAL) as s:
            tools = await listed(s)
            assert "plan_usage" in tools and "owner_needs" not in tools
            bad, out = await call(s, "plan_usage")
            assert not bad and out == {
                "enabled": False
            }  # as before: the hub of a test does not measure
            bad, said = await call(s, "owner_needs")
            assert bad and "403" in str(said)


async def test_owner_needs_ranks_what_stops_work_first_and_counts_as_home_does(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        old = (datetime.now(UTC) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        async with env.session(LOCAL) as s:
            for title in ("Pick the shelf colour", "Send the signed form"):
                bad, out = await call(s, "send", to_agent="ayman", text=f"{title}?")
                assert not bad, out
        async with db.write() as c:
            await c.execute(
                "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (new_id(), LOCAL, "Which day for the picnic?", '["Friday","Sunday"]', "Friday",
                 "2099-01-01T00:00:00.000Z", old),
            )  # fmt: skip
        async with env.session(DOOR) as s:
            bad, out = await call(s, "owner_needs")
            assert not bad, out
        card = await needs_card.build(db, env.app.state, "ayman", datetime.now(UTC))
        assert out["count"] == len((await answerable.split(db, "ayman", card["rows"])).answer) == 2
        ask = next(i for i in out["items"] if i["suggested_answer"])
        assert (
            ask["question"] == "Which day for the picnic?" and ask["suggested_answer"] == "Friday"
        )
        assert ask["urgency"] == "today" and ask["deadline"][:4] in ("2098", "2099")
        for item in out["items"]:
            assert len(item["title"]) <= 31 and item["urgency"] in ("now", "today", "can_wait")
            stamp = datetime.fromisoformat(item["waiting_since"])
            assert stamp.utcoffset() is not None
        assert now() and "instruction" not in str(out).lower()


async def test_the_plans_say_two_and_what_the_second_needs_and_no_account_name(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HUB_QUOTA_AWARE", "1")
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db

        async def reading(agent: str, account: str, five: float, hours_ago: float) -> None:
            at = datetime.now(UTC) - timedelta(hours=hours_ago)
            resets = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            async with db.write() as c:
                await c.execute(
                    "INSERT INTO agent_usage(agent_id, five_hour_pct, five_hour_resets_at, seven_day_pct,"
                    " seven_day_resets_at, captured_at, account) VALUES (?,?,?,?,?,?,?)",
                    (
                        agent,
                        five,
                        resets,
                        12.0,
                        resets,
                        at.isoformat().replace("+00:00", "Z"),
                        account,
                    ),
                )

        await reading(LOCAL, "main", 40.0, 0)
        async with env.session(DOOR) as s:
            bad, out = await call(s, "plan_usage")
            assert not bad, out
            first, second = out["plans"]
            assert (
                first["label"] == "Main plan"
                and first["five_hour_used_pct"] == 40.0
                and first["current"]
            )
            assert second == {"label": "Second plan", "measured": False, "needs": second["needs"]}
            await reading(DOOR, "private-name-b", 7.0, 2)
            second = (await call(s, "plan_usage"))[1]["plans"][1]
            assert (
                second["measured"] and second["five_hour_used_pct"] == 7.0 and not second["current"]
            )
        assert "private-name-b" not in str(second) and LOCAL not in str(out)
        plan.configure_aliases(["folder-of-main=main"])  # another name of the main plan
        try:
            await reading(OTHER, "folder-of-main", 55.0, 0)
            async with env.session(DOOR) as s:
                first, second = (await call(s, "plan_usage"))[1]["plans"]
            assert first["five_hour_used_pct"] == 55.0 and second["five_hour_used_pct"] == 7.0
        finally:
            plan.configure_aliases([])


@pytest.mark.parametrize("account", ["main", "other"])
async def test_a_local_agent_gets_exactly_what_it_got_before(tmp_path, monkeypatch, account):
    monkeypatch.setenv("HUB_QUOTA_AWARE", "1")
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(LOCAL) as s:
            schema = (await listed(s))["plan_usage"].input_schema["properties"]
            assert "account" in schema
            got = (await call(s, "plan_usage", account=account))[1]
        want = {"enabled": True, **await plan.usage(env.app.state.db, account)}
        assert got == want


async def test_a_grant_dropped_by_a_new_approval_is_told_and_the_refusal_says_why(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        async with db.write() as c:
            await owner_view_lost.noted(c, DOOR)
        await agents.change_scopes(db, "ayman", DOOR, [sc.OWNER_VIEW], grant=False)
        async with env.session(DOOR) as s:
            bad, said = await call(s, "owner_needs")
            assert bad and "lost their access after the Claude app was connected again" in str(said)
        told = await db.fetchall(
            "SELECT body FROM messages WHERE json_extract(data,'$.alert')='owner_view_lost'"
        )
        assert len(told) == 1 and f"hub agent grant {DOOR} hub:owner_view" in told[0]["body"]
        await agents.change_scopes(db, "ayman", DOOR, [sc.OWNER_VIEW], grant=True)
        assert await owner_view_lost.refusal(db, DOOR) == owner_view_lost.REFUSED


async def test_the_pad_over_mcp_adds_only_and_is_marked(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        async with env.session(DOOR) as s:
            tools = await listed(s)
            assert tools["scratchpad_add"].annotations.read_only_hint is False
            assert tools["scratchpad_add"].annotations.destructive_hint is False
            assert tools["scratchpad_list"].annotations.read_only_hint is True
            bad, out = await call(s, "scratchpad_add", text="buy a lamp")
            assert not bad and "Send" in out["waits_for"], out
            bad, got = await call(s, "scratchpad_list")
            assert not bad, got
        (n,) = got["notes"]
        assert n["text"] == "buy a lamp" and n["from"] != "Ayman"
        row = await db.fetchone("SELECT state, source FROM scratch_notes")
        assert (row["state"], row["source"]) == ("held", DOOR)
        async with env.session(OTHER) as s:
            assert "scratchpad_add" not in await listed(s)
            bad, said = await call(s, "scratchpad_add", text="x")
            assert bad and "403" in str(said)
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM scratch_notes"))["n"] == 1


async def seed_project(env: Env) -> str:
    db, at = env.app.state.db, now()
    goal = new_id()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('t1','Garden crew','mini','running',?,?)",
            (at, at),
        )
        await c.execute(
            "INSERT INTO goals(id, team_id, title, status, created_by, created_at, updated_at) VALUES (?,'t1','Paint the shed','active','ayman',?,?)",
            (goal, at, at),
        )
    async with env.session(LOCAL) as s:
        for title in ("Buy paint", "Sand the walls", "Dropped idea"):
            bad, out = await call(s, "send", to_agent="ayman", text=title)
            assert not bad, out
    ids = [r["id"] for r in await db.fetchall("SELECT id FROM messages ORDER BY seq DESC LIMIT 3")]
    async with db.write() as c:
        for mid, title, state in zip(reversed(ids), ("Buy paint", "Sand the walls", "Dropped idea"), ("completed", "submitted", "canceled"), strict=True):  # fmt: skip
            await c.execute(
                "INSERT INTO tasks(message_id, title, state, team_id, goal_id, updated_at) VALUES (?,?,?,'t1',?,?)",
                (mid, title, state, goal, at),
            )
        await c.execute("UPDATE members SET last_read_seq=999999 WHERE agent_id='ayman'")
    return goal


async def test_progress_counts_cards_and_start_next_only_reads(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        goal = await seed_project(env)
        async with env.session(DOOR) as s:
            bad, out = await call(s, "project_progress")
            assert not bad, out
            bad, nxt = await call(s, "start_next")
            assert not bad, nxt
        (p,) = out["projects"]
        assert (p["id"], p["tasks_done"], p["tasks_total"], p["tasks_in_progress"]) == (
            goal,
            1,
            2,
            0,
        )
        assert p["waiting_on"] in ("owner", "nothing") and p["last_progress_at"]
        (t,) = nxt["tasks"]
        assert (
            t["title"] == "Sand the walls"
            and t["free_team"] == "Garden crew"
            and t["project"] == "Paint the shed"
        )
        states = [r["state"] for r in await db.fetchall("SELECT state FROM tasks ORDER BY title")]
        assert states == ["completed", "canceled", "submitted"]  # asking started nothing
        async with db.write() as c:
            await c.execute("UPDATE tasks SET state='working' WHERE title='Sand the walls'")
        async with env.session(DOOR) as s:
            assert (await call(s, "start_next"))[1]["tasks"] == []  # the team has work


async def test_no_account_name_or_address_leaves_in_a_text(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_PLAN_ACCOUNTS", "main=Plan 1,labelonly=Shownonly Person")
    secret = "Madeupname labelonly Shownonly Person (made@example.test)"
    async with open_env(tmp_path) as env:
        await set_up(env)
        db, at = env.app.state.db, now()
        goal = await seed_project(env)
        async with db.write() as c:
            await c.execute(
                "INSERT INTO agent_usage(agent_id, captured_at, account) VALUES (?,?,'madeupname')",
                (LOCAL, at),
            )
            await c.execute(
                "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (new_id(), LOCAL, f"Which day for {secret}?", json.dumps([secret, "Sunday"]), secret,
                 "2099-01-01T00:00:00.000Z", at),
            )  # fmt: skip
            await c.execute("UPDATE teams SET name=?", (f"Crew {secret}",))
            await c.execute("UPDATE goals SET title=? WHERE id=?", (f"Shed {secret}", goal))
            await c.execute(
                "UPDATE tasks SET title=? WHERE title='Sand the walls'", (f"Sand {secret}",)
            )
            await c.execute("UPDATE tasks SET title=? WHERE title='Buy paint'", (secret,))
        async with (
            db.write() as c
        ):  # seed_project read everything for him: what follows is unread again
            await c.execute("UPDATE members SET last_read_seq=0 WHERE agent_id='ayman'")
        # the sign-in warning as the supervisor words it, with the shown name and with the label; one sender each, so both show
        for sender, shown in ((LOCAL, "Shownonly Person"), ("worker2", "")):
            if sender not in env.tokens:
                await env.agent(sender)
            warning = signins.text("labelonly", "mini", signins.OUT, None, shown)  # type: ignore[arg-type]
            async with env.session(sender) as s:
                assert not (await call(s, "send", to_agent="ayman", text=warning))[0]
        await env.agent("worker3")  # a name inside the sentence a long message is cut down to
        async with env.session("worker3") as s:
            long = "All is quiet in the shed today. " * 6 + f"Can you ring {secret}?"
            assert not (await call(s, "send", to_agent="ayman", text=long))[0]
        async with env.session(DOOR) as s:
            assert not (await call(s, "scratchpad_add", text=f"call {secret}"))[0]
            for tool in (
                "owner_needs",
                "scratchpad_list",
                "project_progress",
                "start_next",
                "now_done",
            ):
                bad, out = await call(s, tool)
                assert not bad, out
                said = str(out).lower()
                for name in ("madeupname", "labelonly", "shownonly", "example.test"):
                    assert name not in said, (tool, name, out)
                assert "a claude account" in said, (tool, out)
                if tool == "owner_needs":
                    # both sign-in warnings are listed from their start (they hold no question mark)
                    assert said.count("signed out: the claude account") >= 2, out
                    assert "can you ring a claude account" in said, out


async def test_now_and_done_are_plain_words_and_counted_as_the_morning_message_does(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db, at = env.app.state.db, datetime.now(UTC)
        await env.agent("selftest-a")
        goal = await seed_project(env)
        async with db.write() as c:
            await c.execute("DELETE FROM tasks")
            await c.execute(
                "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('t2','Resting crew','mini','paused',?,?)",
                (now(), now()),
            )

        async def card(title, state, hours, team="t1", who=LOCAL, project=None, blocked=False):
            async with env.session(LOCAL) as s:
                bad, out = await call(s, "send", to_agent="ayman", text=f"secret words of {title}")
                assert not bad, out
            when = (at - timedelta(hours=hours)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip
            async with db.write() as c:
                await c.execute(
                    "INSERT INTO tasks(message_id, title, state, team_id, goal_id, assignee_id, claimed_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (out["id"], title, state, team, project, who, when, when),
                )
                if blocked:
                    await c.execute(
                        "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_at) VALUES (?,?,'agent',?,'x',?)",
                        (new_id(), out["id"], LOCAL, when),
                    )

        await card("Paint the north wall", "working", 1)
        await card("B5: Plant the long row of apple trees beside the old wooden fence", "working", 2)  # fmt: skip
        await card("Merge the branch of the API", "working", 3, project=goal)  # says nothing to him
        await card("Merge the other branch", "working", 4)  # ... and no project to name
        await card(None, "working", 4.5)  # no title: what its message says stays there
        await card("Oil the gate", "working", 5)
        await card("Wash the pots", "working", 6)
        await card("A paused thing", "working", 1, team="t2")
        await card("A blocked thing", "working", 1, blocked=True)
        await card("A test thing", "working", 1, who="selftest-a")
        await card("Sweep the path", "completed", 1)
        await card("Sweep the path", "completed", 2)  # the same words once, counted twice
        await card("Rake the leaves", "completed", 23)
        await card("Older than a day", "completed", 25)
        await card("Given up", "canceled", 1)
        async with env.session(DOOR) as s:
            bad, out = await call(s, "now_done")
        assert not bad, out
        assert set(out) == {"generated_at", "working_count", "now", "done_24h", "done"}
        assert (out["working_count"], out["done_24h"]) == (7, 3)
        lines = [x["line"] for x in out["now"]]
        assert lines[0] == "Paint the north wall" and lines[2:] == ["Paint the shed", "Oil the gate"]  # fmt: skip
        assert lines[1].startswith("Plant the long row") and lines[1].endswith("…")
        assert [x["line"] for x in out["done"]] == ["Sweep the path", "Rake the leaves"]
        assert all(len(x["line"]) <= 40 and x["team"] == "Garden crew" for x in out["now"] + out["done"])  # fmt: skip
        assert datetime.fromisoformat(out["now"][0]["since"]).utcoffset() is not None
        assert datetime.fromisoformat(out["done"][0]["at"]) <= at
        assert "secret words" not in str(out)


async def test_no_id_reaches_a_line_of_now_and_done(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        for who in ("garden-orch", "gate_2", "lead"):
            await env.agent(who)
        goal = await seed_project(env)
        titles = [
            "Finish 01MB0000000000000000000000 before dusk",
            "Finish 01mb0000000000000000000001 before dusk",
            "Close TASK-128 for good",
            "Ask Garden-Orch about the seeds",
            "Give gate_2 a new lock",
            "Look at 361fdfeb once more",
        ]
        async with db.write() as c:
            await c.execute("DELETE FROM tasks")
        for project, title in [(None, t) for t in titles] + [(goal, titles[0]), (None, "Order lead paint")]:  # fmt: skip
            async with env.session(LOCAL) as s:
                bad, out = await call(s, "send", to_agent="ayman", text="x")
                assert not bad, out
            async with db.write() as c:
                await c.execute(
                    "INSERT INTO tasks(message_id, title, state, team_id, goal_id, assignee_id, claimed_at, updated_at)"
                    " VALUES (?,?,'working','t1',?,?,?,?)",
                    (out["id"], title, project, LOCAL, now(), now()),
                )
        name = (await db.fetchone("SELECT title FROM goals WHERE id=?", (goal,)))["title"]
        async with env.session(DOOR) as s:
            bad, out = await call(s, "now_done")
        assert not bad and out["working_count"] == 8  # still counted
        assert sorted(x["line"] for x in out["now"]) == sorted(["Order lead paint", name])


async def test_nothing_going_on_is_two_zeros(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(DOOR) as s:
            bad, out = await call(s, "now_done")
        assert not bad and (out["working_count"], out["now"], out["done_24h"], out["done"]) == (0, [], 0, [])  # fmt: skip


async def test_a_long_message_gives_the_sentence_that_asks(tmp_path):
    report = (
        "Tasks can now wait for other tasks: open a task and pick another one. The board shows it. "
        "Nobody was signed out by the update and every check was green on the second run. "
        "Should the old ones be linked too? I left them as they are."
    )
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(LOCAL) as s:
            assert not (await call(s, "send", to_agent="ayman", text=report))[0]
        async with env.session(DOOR) as s:
            (item,) = (await call(s, "owner_needs"))[1]["items"]
        assert item["question"] == "Should the old ones be linked too?", item
        assert item["title"].startswith("Tasks can now wait"), item


def test_a_text_with_no_asking_sentence_stays_whole():
    assert answerable.asking_sentence("The lamp is on. The door is shut.") == (
        "The lamp is on. The door is shut."
    )


@pytest.mark.parametrize(
    "text",
    [
        "Should I restart the hub - or wait until tonight?",
        "Can I buy the longer cable, e.g. the two metre one?",
        "The bill came to approx. 40 pounds, shall I pay it?",
        "Do you want option 1. keep the old page, or 2. the new one?",
        "Is the door at no. 5 the right one?",
    ],
)
def test_a_sentence_is_never_cut_in_the_middle(text):
    assert answerable.asking_sentence(text) == text


def test_a_question_that_points_back_takes_the_sentence_before_it():
    got = answerable.asking_sentence(
        "The shed is painted. I will clear the old copies tonight unless you say no. Is that ok?"
    )
    assert got == "I will clear the old copies tonight unless you say no. Is that ok?"


def test_a_report_with_no_question_mark_stays_whole():
    report = "The shelves are up and the boxes are labelled. Still made-up names only, please."
    assert answerable.asking_sentence(report) == report


async def test_a_widget_link_opens_where_the_console_is_served(tmp_path):
    public = "https://hub.example.net"
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(LOCAL) as s:
            bad, out = await call(s, "send", to_agent="ayman", text="Pick the shelf colour?")
            assert not bad, out
        was = env.app.state.settings
        for changed, base in (
            ({"public_enabled": True, "os_public_enabled": True, "public_base_url": public}, public),
            ({"public_enabled": True, "os_public_enabled": False, "public_base_url": public}, owner_view.BASE),
            ({"public_enabled": False, "public_base_url": public}, owner_view.BASE),
            ({"public_enabled": True, "public_base_url": ""}, owner_view.BASE),
        ):  # fmt: skip
            env.app.state.settings = was.model_copy(update=changed)
            got = await owner_view.needs(env.app.state.db, env.app.state)
            assert got["items"][0]["link"].startswith(f"{base}/dashboard"), changed
        env.app.state.settings = was


def test_a_row_that_is_no_card_leaves_without_an_account_name_too():
    def hide(text: str) -> str:
        return text.replace("labelonly", "a Claude account")

    row = {"key": "signin:mini:labelonly", "kind": "Sign in", "title": "labelonly: not signed in"}
    item = owner_view._other(row, hide, "http://x")[1]
    assert "labelonly" not in str(item).lower() and item["title"].startswith("A Claude account")
