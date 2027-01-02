"""CLOUD-MEMBERS: a named cloud chat as a member of an agent team, on the real app over MCP, with a stand-in for the chat. No
cloud session is started: the trigger is a fake."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from hub.agents.service import create_permanent
from hub.auth import scopes as sc
from hub.delivery import handoffs
from hub.delivery.wake import Sent
from hub.teams import cloud, cloud_members, ledger, truth
from hub_teams import spec as host_spec
from tests.mcp.conftest import Env
from tests.mcp.test_personas import DOOR, call, env_with, make, ok

ME, OTHER = (
    "shed-builder",
    "garden-chat",
)  # two chats behind one connector; the first one is in the team
LEAD, REVIEWER = "kg-lead-1", "kg-reviewer-1"
AS_ME = {"persona": ME}
SHA = "a1" * 20
MEMBER_SCOPES = json.dumps(["hub:read", "hub:rooms", "hub:send", "hub:tasks"])


@dataclass
class Scene:
    env: Env
    owner: httpx.AsyncClient

    @property
    def db(self) -> Any:
        return self.env.app.state.db

    async def card(self, title: str = "Paint the shed", assignee: str | None = ME) -> str:
        async with self.env.session(LEAD) as s:
            made = await ok(s, "add_pipeline_task", team="kg", title=title, details="two coats", assignee=assignee)  # fmt: skip
        return made["id"]

    async def state(self, card: str) -> tuple[str, str | None]:
        r = await self.db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (card,))  # fmt: skip
        return r["state"], r["assignee_id"]


@contextlib.asynccontextmanager
async def scene(tmp_path, on: bool = True, join: bool = True) -> AsyncIterator[Scene]:
    with pytest.MonkeyPatch.context() as m:
        m.setenv("HUB_CLOUD_MEMBERS", "1" if on else "0")
        m.setattr(handoffs, "ON", True)
        m.setattr(ledger, "ON", True)
        async with env_with(tmp_path) as env:
            m.setattr(truth, "ON", True)
            made = await create_permanent(
                env.app.state.db, None, id="ayman", kind="human", tier="owner",
                scopes=sorted(sc.TIER_MAX_SCOPES["owner"]), allow_owner=True,
            )  # fmt: skip
            for who in (LEAD, REVIEWER):
                await env.agent(who)
            async with env.app.state.db.write() as c:  # a member's scopes, not a host's
                await c.execute("UPDATE agents SET scopes=? WHERE id LIKE 'kg-%'", (MEMBER_SCOPES,))
            for who in (ME, OTHER):
                await make(env, who)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://t",
                headers={"authorization": f"Bearer {made.token}"},
            ) as owner:  # fmt: skip
                members = [
                    {"key": "l", "role_title": "Lead", "role_key": "lead", "model": "m"},
                    {"key": "r", "role_title": "Reviewer", "role_key": "reviewer", "model": "m", "parent_key": "l"},
                ]  # fmt: skip
                r = await owner.post("/v1/teams", json={"id": "kg", "name": "Kg", "host": "mini", "home_dir": "/Users/x/kg", "members": members})  # fmt: skip
                assert r.status_code == 201, r.text
                assert (await owner.post("/v1/teams/kg/room/sync")).status_code == 200
                async with env.app.state.db.write() as c:
                    await c.execute("UPDATE teams SET status='running'")
                if join:
                    assert (await add(owner)).status_code == 201
                try:
                    yield Scene(env, owner)
                finally:
                    cloud_members.configure(False)


async def add(client: httpx.AsyncClient, agent: str = ME, **headers: str) -> httpx.Response:
    return await client.post(
        "/v1/teams/kg/members", headers=headers or None,
        json={"agent_id": agent, "role_title": "Cloud engineer", "role_key": "engineer", "model": "opus", "parent_agent_id": LEAD},
    )  # fmt: skip


async def tools(s: Any) -> set[str]:
    return {t.name for t in (await s.list_tools()).tools}


async def test_off_nothing_is_different(tmp_path):
    async with scene(tmp_path, on=False, join=False) as x, x.env.session(DOOR) as s:
        assert (
            await add(x.owner)
        ).status_code == 422  # the old rule: an id must start with the team's
        assert not cloud_members.TOOLS & await tools(s)
        assert "team_work" not in await ok(s, "whoami", **AS_ME)


async def test_only_a_member_gets_the_tools_and_the_other_chats_are_refused(tmp_path):
    async with scene(tmp_path, join=False) as x, x.env.session(DOOR) as s:
        assert not cloud_members.TOOLS & await tools(s)
        assert (await add(x.owner)).status_code == 201
        assert await tools(s) >= cloud_members.TOOLS - {
            "ask_owner",
            "get_card",
        }  # those two have switches of their own
        assert (await ok(s, "my_role", **AS_ME))["team_id"] == "kg"
        for as_who in ({}, {"persona": OTHER}):
            for tool, args in (("my_role", {}), ("list_pipeline", {"team": "kg"}), ("move_task", {"task_id": "x", "stage": "review"})):  # fmt: skip
                bad, said = await call(s, tool, **args, **as_who)
                assert bad and "403" in str(said), (tool, as_who, said)
            assert "team_work" not in await ok(s, "whoami", **as_who)
        given = await x.env.app.state.mcp.offer("claude_app", "public")
        assert not cloud_members.TOOLS & set(given.names)  # no news of them to anybody else
        async with x.env.session(LEAD) as lead:
            assert "bind_branch" not in await tools(lead)  # the git hook does it there
        assert (await x.owner.delete(f"/v1/teams/kg/members/{ME}")).status_code == 204
        assert not cloud_members.TOOLS & await tools(s)
        assert (await call(s, "my_role", **AS_ME))[0]


async def test_a_member_has_no_power_of_a_lead_or_over_another_team(tmp_path):
    async with scene(tmp_path) as x, x.env.session(DOOR) as s:
        taken = await x.card("Somebody else's", REVIEWER)
        for tool, args in (
            ("move_task", {"task_id": taken, "stage": "in_progress"}),
            ("claim_task", {"message_id": taken}),
            ("write_handoff", {"task_id": taken, "goal": "g"}),
            (
                "bind_branch",
                {"task_id": taken, "repo": "shed", "branch": "claude/x", "commit": SHA},
            ),
            ("update_task", {"message_id": taken, "priority": "urgent"}),
            ("team_info", {"team": "another"}),
        ):
            bad, said = await call(s, tool, **args, **AS_ME)
            assert bad, (tool, said)
        assert await x.state(taken) == ("submitted", REVIEWER)
        for absent in ("create_directive", "pause_team", "spawn_child", "create_room"):
            assert absent not in await tools(s)


async def test_a_card_from_the_backlog_to_done_and_back_once(tmp_path):
    async with scene(tmp_path) as x:
        k = await x.card()
        async with x.env.session(DOOR) as s, x.env.session(REVIEWER) as r:
            first = await ok(s, "whoami", **AS_ME)
            assert first["team_work"]["you_are"][0]["reports_to"] == LEAD
            assert k in first["team_work"]["open_cards"]  # given to it, not started
            assert any(m["id"] == k for m in (await ok(s, "read_inbox", **AS_ME))["messages"])
            await ok(s, "claim_task", message_id=k, **AS_ME)
            bound = await ok(s, "bind_branch", task_id=k, repo="shed", branch="claude/shed-1", commit=SHA, **AS_ME)  # fmt: skip
            assert bound["task_id"] == k
            await ok(s, "ledger_add", task_id=k, type="DECISION", text="green paint", **AS_ME)
            await ok(s, "write_handoff", task_id=k, goal="paint it", next_steps=["second coat"], **AS_ME)  # fmt: skip
            await ok(s, "move_task", task_id=k, stage="review", reviewer=REVIEWER, **AS_ME)
            assert await x.state(k) == ("review", ME)
            await ok(r, "update_task", message_id=k, verdict="CHANGES", note="the door is missing")
            assert await x.state(k) == ("working", ME)
            news = json.dumps(await ok(s, "read_inbox", **AS_ME))
            assert "the door is missing" in news
            await ok(s, "move_task", task_id=k, stage="review", reviewer=REVIEWER, **AS_ME)
            await ok(r, "update_task", message_id=k, verdict="APPROVE", note="good")
            await ok(s, "move_task", task_id=k, stage="complete", **AS_ME)
        assert (await x.state(k))[0] == "completed"
        row = await x.db.fetchone(
            "SELECT repo, task_id, agent_id, tip, worked_tip FROM card_branches"
        )
        assert tuple(row) == ("/cloud/shed", k, ME, SHA, SHA)


async def test_a_free_card_of_its_team_can_be_claimed_and_one_of_another_team_not(tmp_path):
    async with scene(tmp_path) as x:
        k = await x.card("Free", None)
        async with x.env.session(DOOR) as s:
            for as_who in ({}, {"persona": OTHER}):
                assert (await call(s, "claim_task", message_id=k, **as_who))[0]
            await ok(s, "claim_task", message_id=k, **AS_ME)
        assert await x.state(k) == ("working", ME)


async def test_it_reviews_and_blocks_like_anybody(tmp_path):
    async with scene(tmp_path) as x:
        k = await x.card("Lay the path", REVIEWER)
        async with x.env.session(DOOR) as s, x.env.session(REVIEWER) as r:
            await ok(r, "move_task", task_id=k, stage="in_progress")
            await ok(r, "move_task", task_id=k, stage="review", reviewer=ME)
            await ok(s, "update_task", message_id=k, verdict="APPROVE", note="straight", **AS_ME)
            row = await x.db.fetchone("SELECT verdict, verdict_by FROM card_reviews WHERE sha=''")
            assert tuple(row) == ("APPROVE", ME)
            own = await x.card()
            await ok(s, "move_task", task_id=own, stage="in_progress", **AS_ME)
            out = await ok(s, "block_task", task_id=own, on=LEAD, reason="which green?", **AS_ME)
            assert out["stage"] == "blocked"
            await ok(s, "unblock_task", task_id=own, note="dark green", **AS_ME)


# ------------------------------------------------------------------------------------------------ joining
async def test_only_ayman_adds_one_and_the_host_never_hears_of_it(tmp_path):
    async with scene(tmp_path, join=False) as x:
        lead = {"authorization": f"Bearer {x.env.tokens[LEAD]}"}
        r = await add(x.owner, **lead)
        assert r.status_code == 403 and "only the owner" in r.text
        runs = "SELECT COUNT(*) AS n FROM provision_runs"
        before = (await x.db.fetchone(runs))["n"]
        assert (await add(x.owner)).status_code == 201
        assert (await x.db.fetchone(runs))["n"] == before  # no host starts a window for it
        assert (await x.owner.post("/v1/teams/kg/room/sync")).status_code == 200
        seats = await x.db.fetchall(
            "SELECT m.agent_id, m.notify FROM members m JOIN teams t ON t.room_id=m.room_id WHERE m.agent_id IN (?,?)", (ME, REVIEWER)
        )  # fmt: skip
        assert {s["agent_id"]: s["notify"] for s in seats} == {ME: "mentions", REVIEWER: "all"}
        team = (await x.owner.get("/v1/teams/kg")).json()
        shown = {m["agent_id"]: m for m in team["members"]}
        assert shown[ME]["cloud"] is True and "cloud" not in shown[LEAD]
        plan = host_spec.spec_dict_from_hub({"run": {"id": "r"}, "team": team, "host": "mini"})
        assert [m["agent_id"] for m in plan["members"]] == [LEAD, REVIEWER]
        r = await x.owner.post("/v1/teams/kg/members", json={"role_title": "Under it", "role_key": "engineer", "model": "m", "parent_agent_id": ME})  # fmt: skip
        assert r.status_code == 422 and "no reports" in r.text


def adopted(*members: tuple[str, str | None]) -> dict[str, Any]:
    return {
        "id": "ad", "name": "Ad", "host": "mini", "mode": "adopted", "tmux_session": "ad",
        "members": [
            {"key": a, "agent_id": a, "role_title": a, "role_key": "engineer" if up else "lead", "model": "m", "window": a}
            | ({"parent_key": up} if up else {})
            for a, up in members
        ],
    }  # fmt: skip


async def test_no_team_is_made_around_one_without_ayman(tmp_path):
    async with scene(tmp_path, join=False) as x, x.env.session(DOOR) as s:
        await x.env.agent(
            "builder-host"
        )  # with hub:teams, as a host's supervisor or a director has it
        async with x.db.write() as c:
            await c.execute("UPDATE agents SET machine='mini' WHERE id='builder-host'")
        host = {"authorization": f"Bearer {x.env.tokens['builder-host']}"}
        team = adopted(("ad-lead", None), (ME, "ad-lead"))
        r = await x.owner.post("/v1/teams", json=team, headers=host)
        assert r.status_code == 403 and "only the owner" in r.text, r.text
        assert await x.db.fetchone("SELECT 1 FROM teams WHERE id='ad'") is None
        for wrong in (adopted((ME, None), ("ad-x", ME)), adopted(("ad-lead", None), (ME, "ad-lead"), ("ad-x", ME))):  # fmt: skip
            r = await x.owner.post("/v1/teams", json=wrong)
            assert r.status_code == 422 and "no reports" in r.text, r.text
        assert not cloud_members.TOOLS & await tools(s)
        assert (await x.owner.post("/v1/teams", json=team)).status_code == 201
        assert (await ok(s, "my_role", **AS_ME))["team_id"] == "ad"


async def test_it_cannot_be_made_the_lead(tmp_path):
    async with scene(tmp_path) as x:
        r = await x.owner.patch("/v1/teams/kg", json={"lead_agent_id": ME})
        assert r.status_code == 422 and "no reports" in r.text, r.text


async def test_a_name_kept_for_a_member_gives_a_later_chat_nothing(tmp_path):
    async with scene(tmp_path, join=False) as x, x.env.session(DOOR) as s:
        lead = {"authorization": f"Bearer {x.env.tokens[LEAD]}"}
        late = "kg-late"
        assert (await add(x.owner, late, **lead)).status_code == 201  # nobody has that name yet
        await make(x.env, late)
        as_late = {"persona": late}
        assert not cloud_members.TOOLS & await tools(s)
        assert (await call(s, "my_role", **as_late))[0]
        assert "team_work" not in await ok(s, "whoami", **as_late)
        assert (await x.owner.post("/v1/teams/kg/room/sync")).status_code == 200
        assert await x.db.fetchone("SELECT 1 FROM members m JOIN teams t ON t.room_id=m.room_id WHERE m.agent_id=?", (late,)) is None  # fmt: skip
        assert (await x.owner.delete(f"/v1/teams/kg/members/{late}")).status_code == 204
        assert (await add(x.owner, late)).status_code == 201  # now by Ayman
        assert (await ok(s, "my_role", **as_late))["team_id"] == "kg"


async def test_its_state_is_heard_of_lately_or_nothing(tmp_path):
    async with scene(tmp_path) as x:

        async def status() -> str | None:
            team = (await x.owner.get("/v1/teams/kg")).json()
            return next(m["status"] for m in team["members"] if m["agent_id"] == ME)

        assert await status() is None
        k = await x.card()
        async with x.env.session(DOOR) as s:
            await ok(s, "briefing", **AS_ME)
            assert await status() == "idle"
            await ok(s, "claim_task", message_id=k, **AS_ME)
        assert await status() == "busy"
        later = datetime.now(UTC) + timedelta(seconds=cloud_members.HEARD_S + 60)
        assert await cloud_members.status(x.db, ME, later, True) is None


# ------------------------------------------------------------------------------------------------ started again
async def test_a_restart_is_a_new_session_that_finds_its_card_and_handoff(tmp_path, monkeypatch):
    async with scene(tmp_path) as x:
        k = await x.card()
        async with x.env.session(DOOR) as s:
            await ok(s, "claim_task", message_id=k, **AS_ME)
            await ok(s, "write_handoff", task_id=k, goal="paint it", next_steps=["second coat"], **AS_ME)  # fmt: skip
        fired: list[tuple[str, str]] = []

        async def fire(agent: str, text: str) -> Sent:
            fired.append((agent, text))
            return Sent(True, None, body={"claude_code_session_id": f"session_{len(fired)}AAAAAAAAAA"})  # fmt: skip

        path = f"/v1/teams/kg/members/{ME}/restart"
        r = await x.owner.post(path)
        assert r.status_code == 409 and "switched off" in r.text
        await cloud.set_enabled(x.db, True, "ayman")
        r = await x.owner.post(path)
        assert r.status_code == 409 and "no saved task" in r.text  # and what to do instead
        assert await cloud.sessions(x.db) == []
        monkeypatch.setattr(x.env.app.state.wake, "fire_cloud", fire)
        for _ in range(cloud.LIVE_MAX + 1):  # its own old session never counts against it
            r = await x.owner.post(path, headers={"authorization": f"Bearer {x.env.tokens[LEAD]}"})
            assert r.status_code == 200 and r.json()["card"] == k, r.text
        assert set(fired) == {(ME, f"card {k}, continue from its handoff")}  # ids only, no title
        assert len(await cloud.live(x.db, datetime.now(UTC))) == 1
        async with x.env.session(DOOR) as s:
            told = (await ok(s, "whoami", **AS_ME))["team_work"]["open_cards"]
            assert k in told and "second coat" in told
            assert (await ok(s, "handoff", task_id=k, **AS_ME))["handoff"]["goal"] == "paint it"
            assert (await ok(s, "ledger_read", task_id=k, **AS_ME)) is not None
        r = await x.owner.post(path, headers={"authorization": f"Bearer {x.env.tokens[REVIEWER]}"})
        assert r.status_code == 403


async def test_a_card_whose_session_fell_silent_is_found_again_with_its_handoff(tmp_path):
    async with scene(tmp_path) as x:
        k = await x.card()
        async with x.env.session(DOOR) as s:
            await ok(s, "claim_task", message_id=k, **AS_ME)
            await ok(s, "write_handoff", task_id=k, goal="paint it", next_steps=["second coat"], **AS_ME)  # fmt: skip
            now = datetime.now(UTC)
            await cloud.record_start(x.db, ME, {}, now, k)
            await cloud.sweep(x.db, x.env.app.state.notifier, now + timedelta(seconds=cloud.SILENT_S + 60))  # fmt: skip
            assert await x.state(k) == ("submitted", ME)
            told = (await ok(s, "briefing", **AS_ME))["team_work"]["open_cards"]
            assert k in told and "second coat" in told
            await ok(s, "claim_task", message_id=k, **AS_ME)


async def test_a_branch_of_a_repository_the_hub_watches_is_kept_under_its_checkout(
    tmp_path, monkeypatch
):
    async def repos(_db: Any) -> list[str]:
        return ["/Users/x/shed", "/Users/x/barn", "/Volumes/y/barn"]

    monkeypatch.setattr(truth, "repos", repos)
    async with scene(tmp_path) as x:
        k = await x.card()
        async with x.env.session(DOOR) as s:
            for repo, kept in (("shed", "/Users/x/shed"), ("someone/shed.git", "/Users/x/shed"), ("barn", "/cloud/barn")):  # fmt: skip
                await ok(s, "bind_branch", task_id=k, repo=repo, branch="claude/shed-1", commit=SHA, **AS_ME)  # fmt: skip
                assert await x.db.fetchone("SELECT 1 FROM card_branches WHERE repo=?", (kept,)), (
                    repo
                )
            assert (
                await call(s, "bind_branch", task_id=k, repo="..", branch="b", commit=SHA, **AS_ME)
            )[0]
            assert (
                await call(
                    s, "bind_branch", task_id=k, repo="shed", branch="main", commit=SHA, **AS_ME
                )
            )[0]
