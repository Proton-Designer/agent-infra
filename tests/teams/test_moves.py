# ruff: noqa: F811
"""Who may move a card where: every (from, to, role), by both doors an agent has (REST and the tools). One table; the hub must match it."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import HTTPException

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.gates import admissions
from hub.limits.manager import Limits
from hub.mcp import teams_tools
from hub.rooms.errors import HubError
from hub.rules import hygiene
from hub.teams import derive, pipeline, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import LEAD_SCOPES, WORK
from tests.teams.test_card_lists import move
from tests.teams.test_card_truth_c import put
from tests.teams.test_truth import E1, repo, setup, state_of  # noqa: F401

E2 = "kg2-engineer-2"
# role -> (how the tests call it, its id, what its token may do)
ROLES = {
    "holder": ("e1", E1, WORK),
    "lead": ("lead", "kg2-lead-1", LEAD_SCOPES),
    "reviewer": ("e2", E2, WORK),
    "poster": ("e2", E2, WORK),
    "member": ("e2", E2, WORK),
    "director": ("director", "director", [*WORK, "hub:directives", "hub:teams"]),
    "outsider": ("outsider", "outsider", WORK),
    "ayman": ("owner", "ayman", sorted(sc.ALL_SCOPES)),
}
FROM = ("backlog", "parked", "in_progress", "asked", "blocked", "review", "blocked in review", "complete")  # fmt: skip
TO = ("backlog", "in_progress", "blocked", "review", "complete", "canceled")


async def made(hub, t, frm: str, role: str) -> str:
    """A card of e1 at `frm`; `poster`: e2 posted it; `reviewer`: e2 was asked to review it."""
    who = "e2" if role == "poster" else "lead"
    r = await t.call(who, "POST", "/v1/teams/kg2/tasks", json={"title": "A card", "assignee": E1})
    assert r.status_code == 201, r.text
    k = r.json()["id"]

    async def go(to: str, **kw: Any) -> None:
        got = await move(t, "e1", k, to, **kw)
        assert got.status_code == 200, got.text

    if frm != "backlog":
        await go("in_progress")
    if frm == "parked":
        await go("backlog", note="later")
    if frm == "asked":
        r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "input_required"})
        assert r.status_code == 200
    if "review" in frm or role == "reviewer" and frm == "complete":
        await go("review", **({"reviewer": E2} if role == "reviewer" else {}))
    if "blocked" in frm:
        r = await t.call("lead", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "x"})  # fmt: skip
        assert r.status_code == 200, r.text
    if frm == "complete":
        await go("complete")
    return k


async def by_rest(t, role: str, k: str, to: str) -> tuple[int, str]:
    who = ROLES[role][0]
    if to == "blocked":
        r = await t.call(who, "POST", f"/v1/tasks/{k}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "x"})  # fmt: skip
    else:
        r = await move(t, who, k, to, note="why")
    return r.status_code, r.text


async def by_tool(k: str, to: str) -> tuple[int, str]:
    try:
        if to == "blocked":
            await teams_tools.block_task.__wrapped__(None, task_id=k, on="ayman", reason="x")
        else:
            await teams_tools.move_task.__wrapped__(None, task_id=k, stage=to, note="why")
    except HTTPException as e:  # what the tool layer turns into the agent's error
        return e.status_code, str(e.detail)
    return 200, ""


# frm -> what a hand that may move the card can do with it; `mine` = only its holder
CAN: dict[str, set[str]] = {
    "backlog": {"in_progress", "canceled"},
    "parked": {"backlog", "in_progress", "canceled"},
    "in_progress": {"backlog", "blocked", "review", "complete", "canceled"},
    "asked": {"backlog", "in_progress", "blocked", "review", "complete", "canceled"},
    "blocked": {"backlog", "in_progress", "canceled"},
    "review": {"backlog", "in_progress", "blocked", "complete", "canceled"},
    "blocked in review": {"backlog", "in_progress", "review", "canceled"},
    "complete": set(),
}
MINE = {"backlog": {"blocked", "review"}, "parked": {"blocked", "review"}}


def expected(role: str, frm: str, to: str) -> int:
    if role == "outsider":
        return 404  # as if there were no such card
    if role in ("reviewer", "poster", "member"):
        if role == "reviewer" and to == "blocked":
            return 200 if frm == "review" else 409  # it is the one that is stuck
        if role == "poster" and to == "canceled":
            return 409 if frm == "complete" else 200
        return 403
    allowed = CAN[frm] | (MINE.get(frm, set()) if role == "holder" else set())
    return 200 if to in allowed else 409


@pytest.fixture
def roomy(hub):
    """These tests make more cards in a minute than an agent may."""
    hub.app.state.limits = Limits(agent_per_min=10**6, room_per_min=10**6)


@pytest.mark.parametrize("role", ROLES)
async def test_every_move_by_every_role_and_by_both_doors(hub, repo, roomy, role, monkeypatch):
    t = await setup(hub, repo)
    _, me, scopes = ROLES[role]
    tier = "owner" if role == "ayman" else "local"
    ctx = AuthContext(me, "claude_code", tier, "permanent", None, frozenset(scopes), "t")
    monkeypatch.setattr(teams_tools, "hub_ctx", lambda _: (ctx, hub.app.state))
    wrong = []
    for frm in FROM:
        if role == "reviewer" and "review" not in frm:
            continue  # nobody has been asked yet
        for to in TO:
            if frm == to:
                continue
            for door in ("REST", "tool"):
                k = await made(hub, t, frm, role)
                before = await state_of(hub, k)
                code, text = await (by_rest(t, role, k, to) if door == "REST" else by_tool(k, to))
                if code != expected(role, frm, to):
                    wrong.append((door, frm, to, code, text[:120]))
                if code != 200 and await state_of(hub, k) != before:
                    wrong.append((door, frm, to, "refused, and yet it moved"))
    assert wrong == []


# ------------------------------------------------------------------------------------------------ handed in straight from the backlog
async def updates(hub, k: str) -> list[dict[str, Any]]:
    rows = await hub.db.fetchall("SELECT sender_id, data FROM messages WHERE kind='task_update' AND json_extract(data,'$.task')=? ORDER BY seq", (k,))  # fmt: skip
    return [{"by": r["sender_id"], **json.loads(r["data"])} for r in rows]


@pytest.mark.parametrize("door", ["move_task", "update_task"])  # a cloud agent has only the second
@pytest.mark.parametrize("frm", ["backlog", "parked"])
async def test_a_holder_hands_in_from_the_backlog_in_one_step(hub, repo, frm, door):
    t = await setup(hub, repo)
    k = await made(hub, t, frm, "holder")
    n = len(await updates(hub, k))
    if door == "move_task":
        r = await move(t, "e1", k, "review", note="done @abc1234", reviewer=E2)
    else:
        r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "review", "note": "done @abc1234"})  # fmt: skip
    assert r.status_code == 200, r.text
    row = await hub.db.fetchone("SELECT state, assignee_id, claimed_at, updated_at FROM tasks WHERE message_id=?", (k,))  # fmt: skip
    assert (row["state"], row["assignee_id"]) == ("review", E1)
    assert (
        row["claimed_at"] == row["updated_at"]
    )  # claimed with it: evidence counts from here, as after any claim
    new = (await updates(hub, k))[n:]
    assert [(u["by"], u["state"], u["note"]) for u in new] == [(E1, "review", "done @abc1234")]
    assert await hub.db.fetchone("SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,)) is None  # fmt: skip
    if door == "move_task":
        asked = await hub.db.fetchone("SELECT reviewer_id FROM card_reviews WHERE task_id=?", (k,))
        assert asked["reviewer_id"] == E2
    # git reads the hand-in like any other
    cards = await hub.db.fetchall("SELECT message_id AS id, assignee_id FROM tasks")
    assert (await hygiene._handed_in(hub.db, cards))[k] == ["abc1234"]


@pytest.mark.parametrize("door", ["move_task", "update_task"])
async def test_the_gates_and_limits_of_a_hand_in_hold_from_the_backlog_too(hub, repo, door, monkeypatch):  # fmt: skip
    t = await setup(hub, repo)
    k = await made(hub, t, "backlog", "holder")

    async def hand_in(**kw: Any):
        if door == "move_task":
            return await move(t, "e1", k, "review", note="done", **kw)
        return await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "review", "note": "done"})

    if door == "move_task":
        assert (await hand_in(reviewer=E1)).status_code == 422  # nobody reviews their own card
        assert (await hand_in(reviewer="outsider")).status_code == 422
    seen = []

    async def admitted(_db, _n, who, card, note):
        seen.append((who, card, note))
        raise HubError(422, "the note admits something")

    with monkeypatch.context() as m:
        m.setattr(admissions, "on_note", admitted)
        assert (await hand_in()).status_code == 422 and seen == [(E1, k, "done")]
    await Limits.set_paused(hub.db, "ayman", True)
    assert (await hand_in()).status_code == 503
    await Limits.set_paused(hub.db, "ayman", False)
    assert await state_of(hub, k) == "submitted"
    # a card that follows its children is moved by nobody's hand
    child = await made(hub, t, "backlog", "holder")
    monkeypatch.setattr(derive, "ON", True)
    assert (await t.call("lead", "PUT", f"/v1/tasks/{child}/parent", json={"parent_id": k})).status_code == 200  # fmt: skip
    assert (await hand_in()).status_code == 409


async def test_a_done_when_run_before_the_hand_in_proves_nothing_as_after_any_claim(hub, repo, monkeypatch):  # fmt: skip
    from hub.db.util import now
    from hub.gates import evidence

    t = await setup(hub, repo)
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "x", "details": "done_when: make check", "assignee": E1})  # fmt: skip
    k = r.json()["id"]

    async def ran(i: str) -> None:
        await put(hub, "INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at) VALUES (?,?,'s','cmd','make check',0,'r','h',0,?)", i, E1, now())  # fmt: skip
        await asyncio.sleep(0.005)

    await ran("a")
    assert (await move(t, "e1", k, "review")).status_code == 200
    assert "has not been run" in await evidence.proof(hub.db, k, E1)
    await ran("b")
    assert await evidence.proof(hub.db, k, E1) == ""


async def test_a_card_that_is_nobodys_is_not_handed_in_but_taken_first(hub, repo):
    t = await setup(hub, repo)
    k = (await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "free"})).json()["id"]
    r = await move(t, "e1", k, "review")
    assert r.status_code == 409 and "take it up first" in r.text


# ------------------------------------------------------------------------------------------------ a refusal says what to do instead
@pytest.mark.parametrize("door", ["move_task", "update_task"])
@pytest.mark.parametrize(
    "frm,to,says",
    [
        ("complete", "in_progress", "new card"),
        ("complete", "review", "new card"),
        ("backlog", "complete", "take it up first"),
        ("blocked", "complete", "unblock it first"),
        ("blocked", "review", "unblock it first"),
    ],
)
async def test_a_refused_move_says_what_to_do_instead(hub, repo, frm, to, says, door, monkeypatch):
    t = await setup(hub, repo)
    k = await made(hub, t, frm, "holder")

    async def refused() -> str:
        if door == "move_task":
            r = await move(t, "e1", k, to, note="x")
        else:
            word = {"in_progress": "working", "complete": "completed"}.get(to, to)
            r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": word})
        assert r.status_code == 409, r.text
        return r.text

    said = await refused()
    assert says in said and "new commit" not in said
    if frm == "complete":  # and who can: nobody by hand, git where it moves the cards
        monkeypatch.setattr(derive, "ON", True)
        assert "a new commit on its own branch reopens it by itself" in await refused()


# ------------------------------------------------------------------------------------------------ canceling
async def test_canceling_needs_the_scope_that_every_other_move_needs(hub, repo):
    t = await setup(hub, repo)
    k = await made(hub, t, "in_progress", "holder")
    reads = AuthContext(E1, "claude_code", "local", "permanent", None, frozenset({"hub:read"}), "t")
    with pytest.raises(HubError) as e:
        await pipeline.move_task(hub.db, hub.app.state, reads, k, "canceled", "x")
    assert e.value.status_code == 403 and await state_of(hub, k) == "working"


# ------------------------------------------------------------------------------------------------ two at once
async def test_a_card_blocked_on_him_meanwhile_is_not_completed(hub, repo, monkeypatch):
    """In review a block changes no state, so the state alone does not show that somebody was quicker."""
    from hub.gates import evidence

    t = await setup(hub, repo)
    k = await made(hub, t, "review", "holder")

    async def quicker(*_a: Any) -> None:
        assert (await by_rest(t, "lead", k, "blocked"))[0] == 200

    monkeypatch.setattr(evidence, "on_complete", quicker)
    assert (await move(t, "e1", k, "complete")).status_code == 409
    assert await state_of(hub, k) == "review"
    b = await hub.db.fetchone("SELECT on_id FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,))  # fmt: skip
    assert b["on_id"] == "ayman"


async def test_git_does_not_complete_a_card_that_is_blocked_meanwhile(hub, repo, monkeypatch):
    t = await setup(hub, repo)
    k = await made(hub, t, "in_progress", "holder")
    assert (await move(t, "e1", k, "review", note="done @abc1234")).status_code == 200

    async def quicker(*_a: Any) -> bool:
        assert (await by_rest(t, "lead", k, "blocked"))[0] == 200
        return True

    monkeypatch.setattr(hygiene, "_follows_rule", quicker)
    sha = "abc1234" + "0" * 33
    out = await hygiene.apply_refs(hub.db, None, "deployed", sha, [], str(repo), fresh={sha})
    assert out.moved == [] and await state_of(hub, k) == "review"
    monkeypatch.undo()
    truth.ON = True
    await t.call("owner", "POST", f"/v1/tasks/{k}/unblock", json={})
    out = await hygiene.apply_refs(hub.db, None, "deployed", sha, [], str(repo), fresh={sha})
    assert out.moved == [k]  # it was only the block that held it


async def test_of_two_that_block_at_once_one_is_told_it_is_blocked_already(hub, repo):
    t = await setup(hub, repo)
    k = await made(hub, t, "in_progress", "holder")
    got = await asyncio.gather(by_rest(t, "holder", k, "blocked"), by_rest(t, "lead", k, "blocked"))
    assert sorted(code for code, _ in got) == [200, 409]


async def test_a_card_given_away_meanwhile_is_not_parked_by_its_old_holder(hub, repo, monkeypatch):
    t = await setup(hub, repo)
    k = await made(hub, t, "in_progress", "holder")
    real = Limits.guard_paused

    async def quicker(self: Any, db: Any, ctx: Any) -> None:
        await real(self, db, ctx)
        if ctx.agent_id == E1:
            await put(hub, "UPDATE tasks SET assignee_id=? WHERE message_id=?", E2, k)

    monkeypatch.setattr(Limits, "guard_paused", quicker)
    assert (await move(t, "e1", k, "backlog", note="later")).status_code == 409
    assert await state_of(hub, k) == "working"


@pytest.mark.parametrize("by", ["its holder", "its children"])
async def test_a_card_blocked_on_him_meanwhile_is_not_parked(hub, repo, monkeypatch, by):
    t = await setup(hub, repo)
    k = await made(hub, t, "review", "holder")
    if by == "its holder":
        real = Limits.guard_paused

        async def quicker(self: Any, db: Any, ctx: Any) -> None:
            await real(self, db, ctx)
            if ctx.agent_id == E1:
                assert (await by_rest(t, "lead", k, "blocked"))[0] == 200

        monkeypatch.setattr(Limits, "guard_paused", quicker)
        assert (await move(t, "e1", k, "backlog", note="later")).status_code == 409
    else:
        seen = (await derive._cards(hub.db, ("review",), k))[0]
        assert (await by_rest(t, "lead", k, "blocked"))[0] == 200
        assert not await derive._park(hub.db, None, seen, "x", "2027-06-01T00:00:00.000Z")
    b = await hub.db.fetchone("SELECT on_id FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,))  # fmt: skip
    assert b["on_id"] == "ayman" and await state_of(hub, k) == "review"


async def test_a_ring_is_refused_before_the_card_is_started(hub, repo):
    t = await setup(hub, repo)
    a, b = await made(hub, t, "in_progress", "holder"), await made(hub, t, "backlog", "holder")
    ring = lambda k, on: t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "card", "on_id": on, "reason": "x"})  # noqa: E731  # fmt: skip
    assert (await ring(a, b)).status_code == 200
    assert (await ring(b, a)).status_code == 409
    assert await state_of(hub, b) == "submitted"


@pytest.mark.parametrize("door", ["move_task", "update_task"])
async def test_what_a_reviewer_ran_before_the_hand_in_does_not_count_by_either_door(hub, repo, door):  # fmt: skip
    from hub.db.util import now
    from hub.gates import evidence

    t = await setup(hub, repo)
    k = await made(hub, t, "backlog", "holder")
    await put(hub, "INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at) VALUES ('a',?,'s','cmd','make check',0,'r','h',0,?)", E2, now())  # fmt: skip
    await asyncio.sleep(0.005)
    if door == "move_task":
        r = await move(t, "e1", k, "review")
    else:
        r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "review"})
    assert r.status_code == 200
    assert "not in the reviewer's ledger" in await evidence.rerun(
        hub.db, E2, k, "ran: make check => 0"
    )
