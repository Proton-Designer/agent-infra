# ruff: noqa: F811
"""NIGHT-13: a card sent back for the same defect twice goes to the team's lead, not to a third try by its holder."""

from __future__ import annotations

import pytest

from hub.teams import reviews
from hub_teams.assets import hub_card
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_blockers import E2, told
from tests.teams.test_card_lists import stage_of
from tests.teams.test_reviews import LEAD, say, stage
from tests.teams.test_truth import E1, card, repo, setup  # noqa: F401

SAME = "reran it\nsame: the list is cut at ten"


async def hand_in(t, k: str, who: str = "e1", reviewer: str = LEAD) -> None:
    r = await stage(t, k, "review", who=who, reviewer=reviewer, note="done")
    assert r.status_code == 200, r.text


async def back(t, k: str, note: str, who: str = "lead") -> dict:
    r = await say(t, k, who, "CHANGES", note)
    assert r.status_code == 200, r.text
    return r.json()


async def shown(t, k: str) -> dict:
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline?include_complete=all")).json()
    return next(x for xs in p["stages"].values() for x in xs if x["id"] == k)


async def test_the_same_defect_twice_blocks_on_the_lead_and_the_lead_lets_it_go_on(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Cut lists", "in_progress")
    await hand_in(t, k)
    await back(t, k, "reran it: the list is cut at ten")
    await hand_in(t, k)
    got = await back(t, k, SAME)
    assert got["state"] == "input_required" and await stage_of(t, k) == "blocked"
    c = await shown(t, k)
    assert c["assignee_id"] == E1 and c["blocker"]["on_id"] == LEAD
    assert c["blocker"]["reason"] == "same defect twice: the list is cut at ten"
    to_lead = await told(hub, LEAD, "same_defect")
    assert len(to_lead) == 1 and "the list is cut at ten" in to_lead[0]
    to_holder = [x for x in await told(hub, E1, "task_verdict") if "do not start another try" in x]
    assert len(to_holder) == 1 and to_holder[0].startswith("CHANGES:")
    r = await t.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={"note": "try it this way"})
    assert r.status_code == 200, r.text
    assert await stage_of(t, k) == "in_progress"
    await hand_in(t, k)
    assert (await say(t, k, "lead", "APPROVE")).status_code == 200


async def test_another_defect_the_second_time_changes_nothing(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Two bugs", "in_progress")
    for note in ("first: the list is cut", "second: the title is wrong"):
        await hand_in(t, k)
        got = await back(t, k, note)
    assert got["state"] == "working" and await stage_of(t, k) == "in_progress"
    assert await told(hub, LEAD, "same_defect") == []


async def test_a_same_line_on_the_first_round_changes_nothing(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "First round", "in_progress")
    await hand_in(t, k)
    assert (await back(t, k, SAME))["state"] == "working"
    assert await told(hub, LEAD, "same_defect") == []


async def test_an_approve_between_them_means_they_are_not_in_a_row(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Back and forth", "in_progress")
    for verdict, note in (("CHANGES", "cut"), ("APPROVE", "fine"), ("CHANGES", SAME)):
        await hand_in(t, k)
        r = await say(t, k, "lead", verdict, note)
        assert r.status_code == 200, r.text
        if verdict == "APPROVE":
            await stage(t, k, "in_progress")
    assert await stage_of(t, k) == "in_progress"


async def test_a_leads_own_card_only_says_it_on_its_chip(hub, repo):
    t = await setup(hub, repo)
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Lead's own", "assignee": LEAD})  # fmt: skip
    k = r.json()["id"]
    assert (await stage(t, k, "in_progress", who="lead")).status_code == 200
    for note in ("cut", SAME):
        await hand_in(t, k, who="lead", reviewer=E1)
        got = await back(t, k, note, who="e1")
    assert got["state"] == "working" and await stage_of(t, k) == "in_progress"
    assert (await shown(t, k))["same_twice"]["text"] == "same defect twice: the list is cut at ten"
    assert await told(hub, LEAD, "same_defect") == []


async def stuck(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Stuck", "in_progress")
    await hand_in(t, k)
    await back(t, k, "cut")
    await hand_in(t, k)
    await back(t, k, SAME)
    assert await stage_of(t, k) == "blocked"
    return t, k


async def test_the_holder_cannot_end_it_by_any_way(hub, repo):
    t, k = await stuck(hub, repo)
    ways = [
        await stage(t, k, "in_progress"),
        await stage(t, k, "backlog", note="later"),
        await stage(t, k, "canceled", note="drop it"),
        await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={"note": "me"}),
        await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "working"}),
    ]
    for r in ways:
        assert (
            r.status_code == 409 and f"same defect twice: {LEAD} decides; it is with them" in r.text
        ), r.text
    assert await stage_of(t, k) == "blocked"
    r = await t.call("lead", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200 and await stage_of(t, k) == "in_progress", r.text


async def test_the_lead_giving_it_to_somebody_ends_it(hub, repo):
    t, k = await stuck(hub, repo)
    r = await t.call("lead", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": E2})
    assert r.status_code == 200, r.text
    assert await stage_of(t, k) == "in_progress" and (await shown(t, k))["assignee_id"] == E2


async def test_with_the_lead_gone_it_is_not_stuck(hub, repo):
    t, k = await stuck(hub, repo)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET revoked_at='2026-01-01T00:00:00Z' WHERE id=?", (LEAD,))
    r = await stage(t, k, "in_progress")
    assert r.status_code == 200 and await stage_of(t, k) == "in_progress", r.text


@pytest.mark.parametrize("line", ["same: none", "same: No.", "- same: n/a", "same: -"])
async def test_a_line_that_says_there_is_none_is_no_defect(hub, repo, line):
    t = await setup(hub, repo)
    k = await card(hub, t, "None", "in_progress")
    await hand_in(t, k)
    await back(t, k, "cut")
    await hand_in(t, k)
    assert (await back(t, k, f"a new fault\n{line}"))["state"] == "working"
    assert await told(hub, LEAD, "same_defect") == []


def test_the_lines_are_read_as_written_and_the_quoted_format_is_not_one():
    note = "- same: one\nSame:  two\nsame: one\nsame: <the defect in one line>\nthe same: no"
    assert reviews.defects(note) == "one; two"
    assert [m.group(0).strip() for m in hub_card.SAME.finditer("x\n- same: one\n")] == ["- same: one"]  # fmt: skip
