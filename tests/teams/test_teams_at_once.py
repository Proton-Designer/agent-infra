# ruff: noqa: F811
"""Two callers at the same moment (tests/at_once.py) on the cards, directives and members of a team."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import reminders
from hub.teams import (
    blocked_clock,
    coverage,
    delivery,
    derive,
    directive_files,
    forgotten,
    identity,
    pipeline,
    provision,
    reports,
    truth,
)
from hub.teams import service as teams
from tests.at_once import at_once
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import make_team
from tests.teams.test_card_lists import block
from tests.teams.test_truth import E1, card, commit, git, repo, setup, state_of  # noqa: F401

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"
OWNER = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin", "hub:teams", "hub:tasks", "hub:read", "hub:send"}), "t")  # fmt: skip


def member(agent: str) -> AuthContext:
    return AuthContext(
        agent, "claude_code", "local", "permanent", None,
        frozenset({"hub:read", "hub:send", "hub:tasks"}), "t",
    )  # fmt: skip


async def put(hub, sql: str, *args: Any) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def one(hub, sql: str, *args: Any) -> Any:
    row = await hub.db.fetchone(sql, args)
    return None if row is None else row[0]


async def said(hub, kind: str) -> int:
    return await one(hub, "SELECT COUNT(*) FROM messages WHERE json_extract(data,'$.kind')=?", kind)


def codes(got: list[Any]) -> list[int]:
    return sorted(r.status_code for r in got)


@pytest.fixture
def state(hub) -> Any:
    return hub.app.state


# ----- cards
@pytest.mark.parametrize("given", [True, False])
async def test_a_card_claimed_while_it_is_being_added_stays_with_who_claimed_it(hub, monkeypatch, given):  # fmt: skip
    """The card is stored together with its team and its holder. So the earliest claim there can be finds either a card that is
    somebody's already, and is refused, or one that is nobody's, and then nothing that comes after takes it away again."""
    t = await make_team(hub)
    from hub.messages import service as messages

    send = messages.send_message
    claims: list[int] = []

    async def and_claimed(db, ctx, *a, **kw):
        sent = await send(db, ctx, *a, **kw)
        if kw.get("task"):
            claims.append((await t.call("e2", "POST", f"/v1/tasks/{sent['id']}/claim")).status_code)
        return sent

    monkeypatch.setattr(messages, "send_message", and_claimed)
    body = {"title": "Wire it"} | ({"assignee": E1} if given else {})
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json=body)
    assert r.status_code == 201, r.text
    row = await hub.db.fetchone("SELECT state, assignee_id, team_id FROM tasks")
    assert (claims, tuple(row)) == (
        ([409], ("submitted", E1, "kg2")) if given else ([200], ("working", E2, "kg2"))
    )


async def test_a_card_moved_by_two_at_once_moves_once(hub):
    t = await make_team(hub)
    k = (await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Wire it"})).json()["id"]  # fmt: skip
    path = f"/v1/tasks/{k}/stage"
    got = await at_once(
        hub.db, *(t.call(w, "PUT", path, json={"stage": "in_progress"}) for w in ("e1", "e2"))
    )
    assert codes(got) == [200, 409]


async def test_a_card_given_away_beside_its_move_is_not_moved_by_who_had_it(hub, state):
    t = await make_team(hub)
    k = (await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Wire it"})).json()["id"]  # fmt: skip
    r, _team = await pipeline._load(hub.db, member(E1), k)

    async def given():
        await put(hub, "UPDATE tasks SET assignee_id=? WHERE message_id=?", E2, k)

    got = await at_once(
        hub.db,
        given(),
        pipeline._set_state(hub.db, state, member(E1), r, "working", None, assignee=E1, claim=True),
    )
    assert getattr(got[1], "status_code", None) == 409
    assert await one(hub, "SELECT assignee_id FROM tasks WHERE message_id=?", k) == E2


async def test_two_cards_made_each_others_child_at_once_are_not(hub, monkeypatch):
    t = await make_team(hub)
    monkeypatch.setattr(derive, "ON", True)
    a, b, c = [
        (await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": x})).json()["id"]
        for x in "abc"
    ]
    got = await at_once(
        hub.db,
        pipeline.set_parent(hub.db, hub.app.state, OWNER, a, b),
        pipeline.set_parent(hub.db, hub.app.state, OWNER, b, c),
    )
    assert sum(isinstance(r, Exception) for r in got) == 1, got  # one level, whoever comes first


async def test_blocks_on_one_agent_do_not_pass_the_hourly_limit_together(hub):
    t = await make_team(hub)
    cards = [await card(hub, t, f"c{n}", "in_progress") for n in range(pipeline.BLOCK_NOTIFY_LIMIT + 1)]  # fmt: skip
    for k in cards[:-2]:
        await block(t, k, "agent", E2)

    def last(k):
        body = {"on_kind": "agent", "on_id": E2, "reason": "waits"}
        return t.call("e1", "POST", f"/v1/tasks/{k}/block", json=body)

    assert codes(await at_once(hub.db, *(last(k) for k in cards[-2:]))) == [200, 429]


async def test_two_commits_reported_at_once_leave_the_newer_one_as_the_tip(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Build A", "in_progress")
    git(repo, "switch", "-qc", "engineer-1-a")
    shas = [commit(repo, x) for x in ("one", "two", "three")]
    body = {"repo": str(repo), "branch": "engineer-1-a", "cards": [k]}
    await t.call("e1", "POST", "/v1/pipeline/branch", json={**body, "sha": shas[0]})
    got = await at_once(  # the older one is last in line
        hub.db,
        *(t.call("e1", "POST", "/v1/pipeline/branch", json={**body, "sha": s}) for s in (shas[2], shas[1])),
    )  # fmt: skip
    assert codes(got) == [200, 200]
    assert await one(hub, "SELECT tip FROM card_branches") == shas[2]


async def test_a_commit_reported_while_git_is_asked_is_not_put_back(hub, repo):
    t = await setup(hub, repo)
    await card(hub, t, "Build A", "in_progress")
    git(repo, "switch", "-qc", "engineer-1-a")
    old = commit(repo, "one")
    await put(hub, "INSERT INTO card_branches(repo, branch, agent_id, tip, updated_at) VALUES (?,?,?,?,?)", str(repo), "engineer-1-a", E1, "b" * 40, now())  # fmt: skip

    async def reported():
        await put(hub, "UPDATE card_branches SET tip=?", "c" * 40)

    follow = truth._follow_rebases(hub.db, str(repo))
    await at_once(hub.db, reported(), follow, patience_s=20)
    assert await one(hub, "SELECT tip FROM card_branches") == "c" * 40 != old


async def test_one_commit_found_by_two_passes_gets_one_card(hub, repo, state):
    await setup(hub, repo)
    head = commit(repo, "hot", "a hotfix")
    args = (str(repo), head, 'Unlinked: "a hotfix"', "by hand")
    got = await at_once(
        hub.db, coverage._add(hub.db, state, *args), coverage._add(hub.db, state, *args)
    )
    assert sum(isinstance(r, str) for r in got) == 1 and None in got
    assert await one(hub, "SELECT COUNT(*) FROM tasks WHERE title LIKE 'Unlinked%'") == 1


async def test_a_hub_made_card_with_a_verdict_since_is_not_archived(hub, repo, state, monkeypatch):
    await setup(hub, repo)
    head = commit(repo, "hot", "a hotfix")
    k = await coverage._add(hub.db, state, str(repo), head, 'Unlinked: "x"', "by hand")
    assert k is not None
    await put(hub, "UPDATE tasks SET state='review'")

    async def dead(*_a):
        return True

    monkeypatch.setattr(coverage, "_dead_twice", dead)

    async def judged():
        await put(hub, "INSERT INTO card_reviews(task_id, reviewer_id, requested_at, verdict) VALUES (?,?,?,'APPROVE')", k, E2, now())  # fmt: skip

    got = await at_once(hub.db, judged(), coverage.archive_dead(hub.db))
    assert got == [None, []] and await state_of(hub, k) == "review"


async def test_a_repository_used_again_beside_its_expiry_is_kept(hub):
    await put(hub, "INSERT INTO pipeline_repos(repo, machine, agent_id, hooks, at) VALUES ('/x/y','other','bob','ok','2000-01-01T00:00:00Z')")  # fmt: skip

    async def used():
        await put(hub, "UPDATE pipeline_repos SET at=?", now())

    await at_once(hub.db, used(), coverage._expire(hub.db))
    assert await one(hub, "SELECT COUNT(*) FROM pipeline_repos") == 1


# ----- said once
async def test_a_reviewer_is_chased_once_by_the_hub_and_the_deploy(hub, repo, monkeypatch):
    """`hub derive` after a deploy is a program of its own, beside the hub's sweep."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Build A", "review")
    await put(hub, "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)", k, E2, now())  # fmt: skip

    async def judged(_db, c, _w):
        return derive.Move(c, "review", "deployed abcdef12, waiting for its reviewer")

    monkeypatch.setattr(derive, "derive", judged)
    path = (await hub.db.fetchone("PRAGMA database_list"))["file"]
    other = await Database.open(path)
    try:
        got = await at_once(hub.db, *(derive.chase_reviewers(d, None, {}) for d in (hub.db, other)))
    finally:
        await other.close()
    assert sorted(len(r) for r in got) == [0, 1], got
    assert await said(hub, "verdict_chase") == 1


async def test_a_lead_is_told_once_of_a_forgotten_card(hub, monkeypatch):
    await make_team(hub)
    monkeypatch.setattr(reminders, "stands", lambda *_: _true())
    at = datetime.now(UTC)
    args = (hub.db, None, at, "k", LEAD, "text", {"kind": "forgotten_card"})
    got = await at_once(hub.db, forgotten._tell(*args), forgotten._tell(*args))
    assert sorted(got) == [False, True] and await said(hub, "forgotten_card") == 1
    last = await one(hub, "SELECT value FROM hub_state WHERE key='k'")
    args = (hub.db, None, at + timedelta(days=8), *args[3:])
    got = await at_once(hub.db, *(forgotten._tell(*args, since=(last,)) for _ in range(2)))
    assert sorted(got) == [False, True]


async def _true() -> bool:
    return True


async def test_a_blocked_card_is_asked_about_once_by_two_passes(hub, repo, monkeypatch):
    t = await setup(hub, repo)
    await put(hub, "INSERT INTO hub_state(key, value, updated_at) VALUES ('blocked_clock_mode','on','x')")  # fmt: skip
    k = await card(hub, t, "Blocked", "in_progress")
    await block(t, k, "agent", E2)
    later = datetime.now(UTC) + timedelta(hours=25)
    await at_once(hub.db, *(blocked_clock.sweep(hub.db, None, later) for _ in range(2)))
    assert await said(hub, "blocked_cards") == 1


async def test_a_member_restarted_with_its_identity_is_said_once(hub, state):
    await make_team(hub)
    await put(hub, "INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('kg2',?,'idle',?)", E1, now())  # fmt: skip
    team = await hub.db.fetchone("SELECT * FROM teams WHERE id='kg2'")
    got = await at_once(hub.db, *(identity.note_relaunch(hub.db, None, team, E1) for _ in range(2)))
    assert sorted(got) == [False, True]


async def test_an_unanswered_directive_is_put_before_ayman_once(hub, state):
    t = await make_team(hub)
    await put(hub, "UPDATE teams SET status='running'")
    d = {"title": "Ship KG", "definition_of_done": "done", "assign": {"team_id": "kg2"}}
    assert (await t.call("owner", "POST", "/v1/directives", json=d)).status_code == 201
    await put(hub, "UPDATE goal_deliveries SET escalated_at=?", now())
    noon = datetime(2026, 12, 29, 18, 0, tzinfo=UTC)
    await at_once(hub.db, *(delivery._ping(hub.db, state, noon) for _ in range(2)))
    n = "SELECT COUNT(*) FROM messages WHERE body LIKE 'Needs you:%has not acknowledged%'"
    assert await one(hub, n) == 1


async def test_a_directive_acknowledged_beside_the_ping_is_not_put_before_ayman(hub, state):
    t = await make_team(hub)
    await put(hub, "UPDATE teams SET status='running'")
    d = {"title": "Ship KG", "definition_of_done": "done", "assign": {"team_id": "kg2"}}
    assert (await t.call("owner", "POST", "/v1/directives", json=d)).status_code == 201
    await put(hub, "UPDATE goal_deliveries SET escalated_at=?", now())

    async def acked():
        await put(hub, "UPDATE goal_deliveries SET acked_at=?", now())

    noon = datetime(2026, 12, 29, 18, 0, tzinfo=UTC)
    await at_once(hub.db, acked(), delivery._ping(hub.db, state, noon))
    assert await one(hub, "SELECT COUNT(*) FROM messages WHERE body LIKE 'Needs you:%'") == 0


async def test_an_overdue_directive_is_reminded_of_once(hub, state):
    t = await make_team(hub)
    await put(hub, "UPDATE teams SET status='running'")
    d = {"title": "Ship KG", "definition_of_done": "done", "assign": {"team_id": "kg2"}}
    assert (await t.call("owner", "POST", "/v1/directives", json=d)).status_code == 201
    await put(hub, "UPDATE goals SET due_at='2020-01-01T00:00:00Z'")
    at = datetime.now(UTC)
    await at_once(hub.db, *(reports.remind_overdue(hub.db, state, at) for _ in range(2)))
    assert await said(hub, "directive_overdue") == 1


async def test_an_overdue_reminder_cut_short_leaves_nobody_out(hub, state, monkeypatch):
    """The hub stops after the first of two holders was told: the next pass tells the other one, and the first not again."""
    t = await make_team(hub)
    await put(hub, "UPDATE teams SET status='running'")
    d = {"title": "Ship KG", "definition_of_done": "done", "assign": {"team_id": "kg2"}}
    assert (await t.call("owner", "POST", "/v1/directives", json=d)).status_code == 201
    await put(hub, "UPDATE goals SET due_at='2020-01-01T00:00:00Z'")

    async def two(*_a):
        return [E1, E2], None

    monkeypatch.setattr(reports.delivery, "holders", two)
    real = reports._dm

    async def stops(db, state, sender, to, *a, **kw):
        if to == E2:
            raise asyncio.CancelledError
        return await real(db, state, sender, to, *a, **kw)

    monkeypatch.setattr(reports, "_dm", stops)
    with pytest.raises(asyncio.CancelledError):
        await reports.remind_overdue(hub.db, state, datetime.now(UTC))
    assert await said(hub, "directive_overdue") == 1
    monkeypatch.setattr(reports, "_dm", real)
    for _ in range(2):
        await reports.remind_overdue(hub.db, state, datetime.now(UTC))
    assert await said(hub, "directive_overdue") == 2


async def test_a_member_that_blocks_is_announced_once_by_two_reports(hub, state, monkeypatch):
    from hub.teams import blocked

    t = await make_team(hub)
    told: list[str] = []

    async def judge(*_a):
        return (now(), 2)

    async def announce(_db, _state, _team, agent, _n):
        told.append(agent)

    monkeypatch.setattr(blocked, "judge", judge)
    monkeypatch.setattr(blocked, "announce", announce)
    body = {"members": [{"agent_id": E1, "state": "busy", "blocked_s": 900}], "host": "mini"}
    got = await at_once(hub.db, *(t.call("director", "PUT", "/v1/teams/kg2/member-state", json=body) for _ in range(2)))  # fmt: skip
    assert codes(got) == [200, 200], [r.text for r in got]
    assert told == [E1]


# ----- limits and members
async def test_two_members_added_at_once_are_two(hub):
    t = await make_team(hub)

    def new(title):
        body = {"role_title": title, "role_key": "reviewer", "model": "opus", "parent_agent_id": LEAD}  # fmt: skip
        return t.call("owner", "POST", "/v1/teams/kg2/members", json=body)

    got = await at_once(hub.db, new("First"), new("Second"))
    assert codes(got) == [201, 201], [r.text for r in got]
    rows = await hub.db.fetchall("SELECT agent_id, role_title FROM team_members WHERE role_key='reviewer'")  # fmt: skip
    assert sorted(r["role_title"] for r in rows) == ["First", "Second"]


async def test_two_members_put_under_each_other_at_once_make_no_circle(hub):
    t = await make_team(hub)
    got = await at_once(
        hub.db,
        *(
            t.call("owner", "PATCH", f"/v1/teams/kg2/members/{a}", json={"parent_agent_id": b})
            for a, b in ((E1, E2), (E2, E1))
        ),
    )
    assert codes(got) == [200, 409], [r.text for r in got]


async def test_links_and_files_added_at_once_stay_within_the_limit_and_one_file_is_one(hub, state):
    await make_team(hub)
    async with hub.db.write() as c:
        for n in range(teams.MAX_LINKS - 1):
            await c.execute("INSERT INTO team_links(id, team_id, url, label, added_by, created_at) VALUES (?,'kg2','http://x.yz','l','ayman',?)", (f"l{n}", now()))  # fmt: skip
    got = await at_once(hub.db, *(teams.add_link(hub.db, state, OWNER, "kg2", "https://a.bc", "x") for _ in range(2)))  # fmt: skip
    assert sum(isinstance(r, dict) for r in got) == 1
    from hub.teams import files

    got = await at_once(hub.db, *(files.save_file(hub.db, state, OWNER, "kg2", "a.txt", b"same") for _ in range(2)))  # fmt: skip
    assert sorted(r[1] for r in got) == [False, True] and got[0][0]["id"] == got[1][0]["id"]
    kept = [p for p in files.files_root(state.settings).rglob("*") if p.is_file()]
    assert len(kept) == 1


async def test_directive_uploads_at_once_stay_within_the_limit(hub, state):
    await hub.make("bob")
    ctx = AuthContext("bob", "claude_code", "local", "permanent", None, frozenset({"hub:directives"}), "t")  # fmt: skip
    n = directive_files.MAX_UNCLAIMED
    got = await at_once(hub.db, *(directive_files.upload(hub.db, state, ctx, f"{i}.txt", b"x") for i in range(n + 2)))  # fmt: skip
    assert sum(isinstance(r, dict) for r in got) == n
    assert await one(hub, "SELECT COUNT(*) FROM goal_files") == n


async def test_a_directives_file_taken_beside_the_cleaning_keeps_its_content(hub, state):
    ctx = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"hub:directives"}), "t")  # fmt: skip
    f = await directive_files.upload(hub.db, state, ctx, "a.txt", b"the only copy")
    await put(hub, "INSERT INTO goals(id, title, owner_id, status, brain_refs, created_at, updated_at) VALUES ('g1','x','ayman','active','[]',?,?)", now(), now())  # fmt: skip
    await put(hub, "UPDATE goal_files SET created_at='2020-01-01T00:00:00Z'")

    async def taken():
        await put(hub, "UPDATE goal_files SET goal_id='g1'")

    got = await at_once(hub.db, taken(), directive_files.purge(hub.db, state))
    assert got == [None, None]
    assert (directive_files.root(state.settings) / f["id"]).read_bytes() == b"the only copy"


async def test_a_run_that_reports_beside_the_silence_check_is_not_failed(hub, state):
    await make_team(hub)
    run = await one(hub, "SELECT run_id FROM provision_runs")
    await put(hub, "UPDATE provision_runs SET at='2020-01-01T00:00:00Z'")
    await put(hub, "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, at) VALUES ('r2','kg2',?,'create','_run','running','2020-01-01T00:00:01Z')", run)  # fmt: skip

    async def reports_a_step():
        await put(hub, "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, at) VALUES ('r3','kg2',?,'create','tmux','succeeded',?)", run, now())  # fmt: skip

    got = await at_once(hub.db, reports_a_step(), provision.sweep_silent(hub.db, state))
    assert got == [None, []]
