"""TASK-194: an agent reports its own context; cards show the freshest of {self, supervisor}; unknown is never 0; the supervisor prefers a fresh self-report."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.agents import ctx
from tests.teams.conftest import make_team

NOW = datetime(2026, 11, 25, 20, 0, tzinfo=UTC)


def iso(sec_ago: float) -> str:
    return (
        (NOW - timedelta(seconds=sec_ago)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def own(pct, sec_ago, reason=""):
    return {"ctx_pct": pct, "reported_at": iso(sec_ago), "reason": reason}


# ---- the pure merge
def test_a_fresh_self_report_beats_the_supervisor_and_otherwise_the_newer_wins():
    v = ctx.choose(40, iso(20), own(56.4, 10), NOW)
    assert (
        v["pct"] == 56.4
        and v["source"] == "self"
        and v["label"] == "56%"
        and v["level"] == "warn"
        and not v["stale"]
    )
    # the self-report is 5 min old, the supervisor's 20 s: the newer one wins
    v = ctx.choose(40, iso(20), own(56.4, 300), NOW)
    assert v["pct"] == 40 and v["source"] == "supervisor"
    # both old: the newer still wins and the age is shown
    v = ctx.choose(40, iso(400), own(56.4, 300), NOW)
    assert v["source"] == "self" and v["stale"] and "5 min ago" in v["tip"]


def test_thresholds_match_the_compaction_rule_green_below_50_amber_to_70_red_above():
    for pct, lv in (
        (0, "ok"),
        (49.9, "ok"),
        (50, "warn"),
        (70, "warn"),
        (70.1, "bad"),
        (100, "bad"),
    ):
        assert ctx.choose(None, None, own(pct, 5), NOW)["level"] == lv, pct


def test_unknown_is_never_zero_and_says_why_and_a_cloud_app_says_it_is_not_reported():
    v = ctx.choose(None, None, own(None, 5, "window of this model is unknown"), NOW)
    assert (
        v["pct"] is None
        and v["level"] == "unknown"
        and v["label"] == "unknown"
        and "window of this model is unknown" in v["tip"]
    )
    assert "not reported yet" in ctx.choose(None, None, None, NOW)["tip"]
    c = ctx.choose(None, None, None, NOW, reports=False)
    assert c["pct"] is None and "not reported by this app" in c["tip"]
    assert ctx.choose(0, iso(5), None, NOW)["pct"] == 0  # a real 0% is a number, not unknown


# ---- the REST report and the cards
async def put(t, who, **body):
    return await t.call(who, "PUT", "/v1/agents/me/context", json=body)


async def test_an_agent_reports_its_own_context_identity_from_the_token_numbers_only(hub):
    t = await make_team(hub)
    r = await put(
        t, "e1", ctx_pct=41.5, tokens=415_000, window=1_000_000, model="claude-sonnet-5-5"
    )
    assert r.status_code == 200
    row = await hub.db.fetchone("SELECT * FROM agent_context WHERE agent_id='kg2-engineer-1'")
    assert (
        row["ctx_pct"] == 41.5 and row["tokens"] == 415_000 and row["model"] == "claude-sonnet-5-5"
    )
    assert (
        await hub.db.fetchone("SELECT 1 FROM agent_context WHERE agent_id='kg2-engineer-2'") is None
    )  # nobody else's row
    # unknown is storable as null (with a reason); out of range and junk are refused
    assert (await put(t, "e1", ctx_pct=None, reason="no transcript yet")).status_code == 200
    assert (
        await hub.db.fetchone(
            "SELECT ctx_pct, reason FROM agent_context WHERE agent_id='kg2-engineer-1'"
        )
    )["ctx_pct"] is None
    assert (await put(t, "e1", ctx_pct=101)).status_code == 422 and (
        await put(t, "e1", ctx_pct=-1)
    ).status_code == 422
    assert (await hub.client.put("/v1/agents/me/context", json={"ctx_pct": 5})).status_code in (
        401,
        403,
    )  # no token, no report


async def test_team_members_show_the_merged_number_and_unknown_not_zero(hub):
    t = await make_team(hub)
    m = {
        x["agent_id"]: x for x in (await t.call("owner", "GET", "/v1/teams/kg2")).json()["members"]
    }
    assert (
        m["kg2-engineer-1"]["ctx_pct"] is None and m["kg2-engineer-1"]["ctx"]["label"] == "unknown"
    )  # nothing reported yet
    await put(t, "e1", ctx_pct=56.0, tokens=560_000, window=1_000_000, model="claude-sonnet-5-5")
    m = {
        x["agent_id"]: x for x in (await t.call("owner", "GET", "/v1/teams/kg2")).json()["members"]
    }
    assert m["kg2-engineer-1"]["ctx_pct"] == 56.0 and m["kg2-engineer-1"]["ctx"]["source"] == "self"


async def test_the_supervisor_report_defers_to_a_fresh_self_report(hub):
    t = await make_team(hub)
    await put(t, "e1", ctx_pct=56.0, tokens=1, window=1)
    r = await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json={"host": "mini", "members": [
        {"agent_id": "kg2-engineer-1", "state": "busy", "ctx_pct": 40}, {"agent_id": "kg2-engineer-2", "state": "busy", "ctx_pct": 33}]})  # fmt: skip
    assert r.status_code == 200, r.text
    rows = {
        x["agent_id"]: x["ctx_pct"]
        for x in await hub.db.fetchall("SELECT agent_id, ctx_pct FROM team_member_state")
    }
    assert (
        rows["kg2-engineer-1"] == 56 and rows["kg2-engineer-2"] == 33
    )  # e1: its own fresh number; e2 has none: the supervisor's
    # a stale self-report (older than 60 s) does not override
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agent_context SET reported_at=? WHERE agent_id='kg2-engineer-1'",
            (iso(0).replace("2026-11-25T20:00:00.000Z", "2026-11-25T00:00:00.000Z"),),
        )
    await t.call(
        "owner",
        "PUT",
        "/v1/teams/kg2/member-state",
        json={
            "host": "mini",
            "members": [{"agent_id": "kg2-engineer-1", "state": "busy", "ctx_pct": 40}],
        },
    )
    assert (
        await hub.db.fetchone(
            "SELECT ctx_pct FROM team_member_state WHERE agent_id='kg2-engineer-1'"
        )
    )["ctx_pct"] == 40


async def test_agent_cards_show_a_bar_unknown_or_not_reported_by_this_app(hub):
    from hub.console import agents as view

    t = await make_team(hub)
    await put(t, "e1", ctx_pct=82.0, tokens=1, window=1)
    await hub.make("some-chatgpt", scopes=["hub:read"])
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET kind='chatgpt' WHERE id='some-chatgpt'")
        await c.execute(
            "UPDATE agents SET kind='claude_code' WHERE id IN ('kg2-engineer-1','kg2-engineer-2')"
        )
    cards = {
        c["id"]: c
        for d in (await view.agent_cards(hub.db))["devices"]
        for c in d["agents"] + d["sessions"]
    }
    assert (
        cards["kg2-engineer-1"]["ctx"]["level"] == "bad"
        and cards["kg2-engineer-1"]["ctx"]["label"] == "82%"
    )
    assert (
        cards["kg2-engineer-2"]["ctx"]["pct"] is None
        and cards["kg2-engineer-2"]["ctx"]["label"] == "unknown"
    )
    assert "not reported by this app" in cards["some-chatgpt"]["ctx"]["tip"]


# ---- TASK-194b: the clamp
def test_a_fresh_supervisor_number_more_than_15_points_above_a_fresh_self_report_wins():
    v = ctx.choose(
        80, iso(20), own(40.0, 10), NOW
    )  # the agent says 40, the supervisor's transcript says 80
    assert v["pct"] == 80 and v["source"] == "supervisor" and v["level"] == "bad"
    v = ctx.choose(
        55, iso(20), own(40.0, 10), NOW
    )  # exactly 15 above: the agent's own number still wins
    assert v["pct"] == 40.0 and v["source"] == "self"
    v = ctx.choose(
        30, iso(20), own(40.0, 10), NOW
    )  # the supervisor reads LOWER: the self-report wins as before
    assert v["pct"] == 40.0 and v["source"] == "self"
    # a stale supervisor number (older than the card's stale limit) does not clamp
    v = ctx.choose(90, iso(600), own(40.0, 10), NOW)
    assert v["pct"] == 40.0 and v["source"] == "self"
    # no supervisor at all: the self-report
    assert ctx.choose(None, None, own(40.0, 10), NOW)["source"] == "self"


async def test_the_supervisor_upsert_keeps_its_own_number_when_it_reads_much_higher(hub):
    t = await make_team(hub)
    await put(t, "e1", ctx_pct=20.0, tokens=1, window=1)
    await put(t, "e2", ctx_pct=40.0, tokens=1, window=1)
    r = await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json={"host": "mini", "members": [
        {"agent_id": "kg2-engineer-1", "state": "busy", "ctx_pct": 70}, {"agent_id": "kg2-engineer-2", "state": "busy", "ctx_pct": 50}]})  # fmt: skip
    assert r.status_code == 200, r.text
    rows = {
        x["agent_id"]: x["ctx_pct"]
        for x in await hub.db.fetchall("SELECT agent_id, ctx_pct FROM team_member_state")
    }
    assert (
        rows["kg2-engineer-1"] == 70
    )  # self 20 vs supervisor 70: more than 15 apart, the supervisor's number is kept
    assert (
        rows["kg2-engineer-2"] == 40
    )  # self 40 vs supervisor 50: within 15, the agent's own number
