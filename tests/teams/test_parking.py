# ruff: noqa: F811
"""Not now: a card put aside in the backlog, by its holder or the lead, with a reason and a date (hub.teams.blockers). It stays there
until somebody takes it up or commits to it, nobody is asked about it before its date, and it counts as nobody's work meanwhile."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.auth.tokens import in_seconds
from hub.console import timefmt
from hub.delivery import digest
from hub.gates import evidence
from hub.teams import derive, discipline, forgotten, truth, waitmetrics
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_binding import patch_id, send
from tests.teams.test_card_lists import at_stage, block, move, stage_of
from tests.teams.test_card_truth_c import dms, put
from tests.teams.test_derive import work
from tests.teams.test_derive_parents import family
from tests.teams.test_truth import E1, card, commit, git, repo, setup, state_of  # noqa: F401

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"


def midnight(d: str) -> str:
    """The start of that day where Ayman is, as it is stored."""
    at = datetime.combine(date.fromisoformat(d), time(), ZoneInfo(timefmt.zone_name()))
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def day(n: float) -> str:
    return (datetime.now(UTC) + timedelta(days=n)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip


async def row(hub, k):
    return await hub.db.fetchone(
        "SELECT * FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,)
    )


@pytest.fixture
def git_moves(monkeypatch):
    monkeypatch.setattr(derive, "ON", True)


@pytest.mark.parametrize("who", ["e1", "lead", "owner"])
@pytest.mark.parametrize("frm", ["in_progress", "blocked", "review"])
async def test_a_started_card_is_parked_and_the_next_holder_can_finish_it(hub, repo, frm, who):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Park me", frm)
    assert (await move(t, who, k, "backlog")).status_code == 422  # without a reason
    assert (await move(t, "e2", k, "backlog", note="mine now")).status_code == 403
    r = await move(t, who, k, "backlog", note="waits for the summer")
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["stage"], got["state"], got["blocker"]) == ("backlog", "submitted", None)
    assert got["parked"]["reason"] == "waits for the summer"
    assert day(13.9) < got["parked"]["until"] < day(14.1)  # two weeks unless a date is given
    b = await row(hub, k)
    assert (b["on_kind"], b["on_id"], b["until_kind"]) == ("agent", LEAD, "date")
    # taking it up is the ordinary move, ends the parking and leaves nothing that stops the hand-in
    assert (await move(t, "e1", k, "in_progress")).status_code == 200
    assert await row(hub, k) is None
    assert (await move(t, "e1", k, "complete")).status_code == 200


@pytest.mark.parametrize(
    "until,ok",
    [("+3", True), ("2020-01-01", False), ("+900", False), ("next week", False), (7, False)],
)
async def test_the_date_is_given_and_must_lie_ahead(hub, repo, until, ok):
    t = await setup(hub, repo)
    k = await card(hub, t, "Park me", "in_progress")
    if isinstance(until, str) and until.startswith("+"):
        until = day(int(until[1:]))[:10]
    r = await move(t, "e1", k, "backlog", note="later", until=until)
    assert r.status_code == (200 if ok else 422), r.text
    if ok:
        assert r.json()["parked"]["until"] == midnight(until)
        # still not now: another date, one open row
        assert (await move(t, "lead", k, "backlog", note="later still", until=day(30))).json()["parked"]["until"] > day(29)  # fmt: skip
        n = await hub.db.fetchone("SELECT COUNT(*) n FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,))  # fmt: skip
        assert n["n"] == 1


@pytest.mark.parametrize("frm", ["complete", "canceled"])
async def test_a_finished_card_is_not_parked(hub, repo, frm):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Done", "complete")
    if frm == "canceled":
        await put(hub, "UPDATE tasks SET state='canceled' WHERE message_id=?", k)
    assert (await move(t, "lead", k, "backlog", note="again")).status_code == 409


async def test_claim_is_another_way_to_take_it_up_and_unblock_is_not(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Park me", "in_progress")
    await move(t, "lead", k, "backlog", note="later")
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={})
    assert r.status_code == 409 and "parked" in r.text
    assert (await t.call("e1", "POST", f"/v1/tasks/{k}/claim")).status_code == 200
    assert await row(hub, k) is None and await stage_of(t, k) == "in_progress"


async def test_his_drag_and_his_button_on_a_stale_card_park_it_too(hub, repo):
    t = await setup(hub, repo)
    a, b = await card(hub, t, "Dragged", "in_progress"), await card(hub, t, "Stale", "in_progress")
    con = await login(hub)
    r = await con.post(
        f"/dashboard/work/teams/kg2/tasks/{a}/move", data={"stage": "backlog"}, headers=HX
    )
    assert r.status_code == 200, r.text
    assert await truth.settle(hub.db, None, "ayman", b, "park")
    page = (await con.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
    assert page.count("data-parked") == 2 and "blocked on" not in page
    assert (await row(hub, a))["on_id"] == LEAD == (await row(hub, b))["on_id"]


# ------------------------------------------------------------------------------------------------ git
async def test_a_parked_card_stays_parked_until_a_new_commit(hub, repo, git_moves):
    t = await setup(hub, repo)
    k = await card(hub, t, "Started, then parked", "backlog")
    sha = await work(t, repo, "engineer-1-p", "p", k)
    assert await state_of(hub, k) == "working"
    await move(t, "lead", k, "backlog", note="not now")
    await derive.run(hub.db)
    assert await state_of(hub, k) == "submitted" and await row(hub, k)
    # the same change under a new id (a rebase), and an older commit heard of only now, are no new work
    pid = patch_id(repo, sha)
    git(repo, "switch", "-q", "engineer-1-p")
    git(repo, "commit", "-q", "--amend", "-m", "same change, other words")
    rebased = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    assert (await send(t, repo, "engineer-1-p", sha=rebased, cards=[k], patch_id=pid)).status_code == 200  # fmt: skip
    await derive.run(hub.db)
    assert await state_of(hub, k) == "submitted"
    await work(t, repo, "engineer-1-p", "p2", k)
    await derive.run(hub.db)
    assert await state_of(hub, k) == "working" and await row(hub, k) is None


async def test_a_commit_made_before_the_parking_but_reported_after_it_changes_nothing(
    hub, repo, git_moves
):
    t = await setup(hub, repo)
    k = await card(hub, t, "Offline when parked", "in_progress")
    git(repo, "switch", "-qc", "engineer-1-off")
    sha = commit(repo, "off")
    git(repo, "switch", "-q", "main")
    await put(hub, "SELECT 1")
    await move(t, "lead", k, "backlog", note="not now")
    await put(hub, "UPDATE task_blockers SET created_at=? WHERE task_id=?", in_seconds(5), k)
    await put(
        hub,
        "INSERT INTO card_commits(sha, patch_id, task_id, at) VALUES (?,?,?,?)",
        sha, "", k, in_seconds(60),
    )  # fmt: skip
    assert not await derive.worked_since(hub.db, k, (await row(hub, k))["created_at"])


@pytest.mark.parametrize("where", ["/Users/x/dev/kg2", "/home/cloud/agent-infra"])
async def test_a_commit_on_another_machine_takes_a_parked_card_up_as_well(hub, repo, where):
    """A repository the hub cannot read (the MacBook, a cloud checkout), and derive off: the commit hook is all there is."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Built elsewhere", "in_progress")
    await move(t, "e1", k, "backlog", note="not now")
    r = await send(t, where, "engineer-1-m", sha="b" * 40, cards=[k])
    assert r.status_code == 200 and r.json()["task_id"] == k, r.text
    assert await state_of(hub, k) == "working" and await row(hub, k) is None


async def test_binding_a_branch_is_no_commit(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Parked", "in_progress")
    await move(t, "e1", k, "backlog", note="not now")
    r = await send(t, repo, "engineer-1-b", sha=git(repo, "rev-parse", "HEAD"), op="bind", task_id=k)  # fmt: skip
    assert r.status_code == 200, r.text
    assert await state_of(hub, k) == "submitted" and await row(hub, k)


# ------------------------------------------------------------------------------------------------ parents
async def test_a_parent_is_parked_with_its_children_and_taken_up_with_them(hub, repo, git_moves):
    t = await setup(hub, repo)
    parent, (one, two, three) = await family(hub, t, 3)
    for k in (one, two, three):
        assert (await move(t, "e1", k, "in_progress")).status_code == 200
    assert (await move(t, "e1", three, "complete")).status_code == 200
    assert (await move(t, "lead", parent, "backlog", note="x")).status_code == 409  # it follows
    assert (await move(t, "lead", one, "backlog", note="later", until=day(20))).status_code == 200
    assert await state_of(hub, parent) == "working"  # one is still being worked on
    assert (await move(t, "lead", two, "backlog", note="later", until=day(9))).status_code == 200
    b = await row(hub, parent)
    assert await state_of(hub, parent) == "submitted" and day(8.9) < b["until_id"] < day(9.1)
    await derive.run(hub.db)  # and it is said once
    assert (await row(hub, parent))["id"] == b["id"]
    assert await forgotten.scan(hub.db, datetime.now(UTC) + timedelta(hours=9)) == []
    note = (await hub.db.fetchone("SELECT json_extract(detail,'$.note') n FROM audit_log WHERE target=? AND agent_id='system' ORDER BY rowid DESC", (parent,)))["n"]  # fmt: skip
    assert note.startswith("parked until ")
    assert (await move(t, "e1", two, "in_progress")).status_code == 200
    assert await state_of(hub, parent) == "working" and await row(hub, parent) is None
    assert (await move(t, "e1", two, "complete")).status_code == 200
    assert await state_of(hub, parent) == "submitted"  # the one left is parked
    await move(t, "e1", one, "in_progress")
    assert (await move(t, "e1", one, "complete")).status_code == 200
    assert await state_of(hub, parent) == "completed"


# ------------------------------------------------------------------------------------------------ nobody is asked before its date
async def test_the_lead_sees_it_again_on_its_date_not_before(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Parked for 3 days", "in_progress")
    await move(t, "e1", k, "backlog", note="later", until=day(3))
    now = datetime.now(UTC)
    for hours in (1, 9, 71):
        await forgotten.sweep(hub.db, None, now + timedelta(hours=hours))
    assert await dms(hub, "backlog_list") == [] == await dms(hub, "forgotten_card")
    await forgotten.sweep(hub.db, None, now + timedelta(hours=73))
    await forgotten.sweep(hub.db, None, now + timedelta(hours=74))
    said = await dms(hub, "backlog_list")
    assert len(said) == 1 and k in said[0]["body"] and "was parked until now" in said[0]["body"]


async def test_a_parked_card_is_nobodys_work_in_the_checks_and_the_numbers(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Parked", "in_progress")
    assert await discipline._has_open_task(hub.db, E1)
    await move(t, "e1", k, "backlog", note="later")
    assert not await discipline._has_open_task(hub.db, E1)
    mine = [r for r in await digest.collect(hub.db, in_seconds(-3600)) if r["agent"] in (E1, LEAD)]
    assert not any(r["blocked_on"] or r["in_progress"] for r in mine)
    later = datetime.now(UTC) + timedelta(days=5)
    got = await waitmetrics.team_day(hub.db, "kg2", later, now=later + timedelta(days=2))
    assert got["agents"][E1]["waiting_h"] == 0
    await move(t, "e1", k, "in_progress")
    got = await waitmetrics.team_day(hub.db, "kg2", later, now=later + timedelta(days=2))
    assert got["agents"][E1]["waiting_h"] == 24


@pytest.mark.parametrize("state", ["completed", "canceled", "failed", "review"])
async def test_a_card_ended_by_update_task_stops_counting_as_waiting(hub, repo, state):
    t = await setup(hub, repo)
    k = await card(hub, t, "Ended by a connector", "in_progress")
    assert (await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": state})).status_code == 200
    later = datetime.now(UTC) + timedelta(days=5)
    got = await waitmetrics.team_day(hub.db, "kg2", later, now=later + timedelta(days=2))
    assert got["agents"][E1]["waiting_h"] == 0


@pytest.mark.parametrize(
    "events,want",
    [
        ([], [(0, 100)]),
        ([(10, "working")], [(0, 100)]),
        ([(10, "working"), (30, "submitted")], [(0, 30)]),
        (
            [(10, "working"), (30, "submitted"), (50, "working"), (70, "review")],
            [(0, 30), (50, 70)],
        ),
        ([(30, "submitted"), (40, "submitted"), (60, "canceled")], [(0, 30)]),
        ([(20, "completed"), (50, "working")], [(0, 20)]),
    ],
)
def test_open_time_leaves_out_what_was_parked(events, want):
    assert waitmetrics.open_time(0, events, 100) == want


async def test_a_reason_that_reads_like_a_proof_is_none(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Not merged", "in_progress")
    for who in ("e1", "lead"):
        await move(t, who, k, "backlog", note="merged abc1234def56")
        await move(t, "e1", k, "in_progress")
    assert (await evidence.proof(hub.db, k, E1)).startswith("no evidence")


async def test_a_team_without_a_lead_parks_on_the_holder(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "No lead", "in_progress")
    await put(hub, "UPDATE teams SET lead_agent_id=NULL WHERE id='kg2'")
    assert (await move(t, "e1", k, "backlog", note="later")).status_code == 200
    assert (await row(hub, k))["on_id"] == E1


async def test_a_blocked_card_that_is_parked_no_longer_waits_on_anybody_else(hub, repo):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Was blocked on Ayman", "blocked")
    await move(t, "lead", k, "backlog", note="we do without")
    assert (await t.call("owner", "GET", "/v1/needs-you")).json()["items"] == []
    await move(t, "e1", k, "in_progress")
    await block(t, k, "agent", E2)  # and can be blocked again
    assert await stage_of(t, k) == "blocked"
