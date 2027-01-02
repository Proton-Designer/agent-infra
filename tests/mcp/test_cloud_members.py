"""CLOUD-MEMBERS: a named cloud chat as a member of an agent team, on the real app over MCP, with a stand-in for the chat. No
cloud session is started: the trigger is a fake."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hub.agents.service import AgentError, create_permanent, set_wake_for
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.delivery import handoffs
from hub.delivery.wake import Sent, WakePolicy
from hub.rooms.errors import HubError
from hub.rules import tick as rules_tick
from hub.teams import cloud, cloud_members, ledger, truth
from hub_teams import spec as host_spec
from tests.console.test_console import HX, login
from tests.delivery.test_wake import ROUTINE_URL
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
        m.setenv("HUB_WAKE_HTTP_HOSTS", "api.example.com")
        m.setenv("HUB_WAKE_SECRET_ITEMS", "routine-tok")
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


# ---- ring, restart and pause, with only the vendor's answer made up --------------------------------------------------------
TASK = {"type": "routine", "target": {"url": ROUTINE_URL, "token_item": "routine-tok"}}


def vendor(x: Scene) -> list[str]:
    """Claude's trigger: what the hub posted to it, in the order it came."""
    posted: list[str] = []

    def answers(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == ROUTINE_URL
        posted.append(json.loads(req.content)["text"])
        return httpx.Response(200, json={"claude_code_session_id": f"session_{len(posted)}AAAAAAAAAA"})  # fmt: skip

    async def public(_host: str) -> list[str]:
        return ["8.8.8.8"]

    wake = x.env.app.state.wake
    decided, decide = [0], wake.on_message

    async def on_message(seq: int) -> None:
        await decide(seq)
        decided[0] = seq

    x.env.__dict__["decided"], wake.on_message = decided, on_message

    async def idle() -> bool:
        return True

    # the hub's own loop looks no more: `later` does, alone, as the one loop of a running hub would
    x.env.__dict__["look"], wake.tick = wake.tick, idle
    wake._http = httpx.AsyncClient(transport=httpx.MockTransport(answers))
    wake._secret = lambda _item: "tok"
    wake._resolve = public
    return posted


async def set_wake(x: Scene, agent: str = ME, wake: Any = TASK, token: str = "") -> httpx.Response:
    headers = {"authorization": f"Bearer {token}"} if token else None
    return await x.owner.put(f"/v1/agents/{agent}/wake", json={"wake": wake}, headers=headers)


async def wake_of(x: Scene, agent: str) -> Any:
    return (await x.db.fetchone("SELECT wake FROM agents WHERE id=?", (agent,)))["wake"]


async def says(x: Scene, who: str, text: str = "look") -> None:
    """A direct message to the member, and the dispatcher's next look a while later."""
    headers = None if who == "ayman" else {"authorization": f"Bearer {x.env.tokens[who]}"}
    r = await x.owner.post(f"/v1/dm/{ME}/messages", json={"body": text}, headers=headers)
    assert r.status_code == 201, r.text
    sent = (await x.db.fetchone("SELECT MAX(seq) AS s FROM messages"))["s"]
    # the message is rung, or put by, on the hub's own time: the look comes after that, however busy the machine is
    await until(lambda: x.env.__dict__["decided"][0] >= sent, "the message was never looked at")
    await later(x)


async def until(done: Any, never: str) -> None:
    for _ in range(3000):
        if done():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(never)


async def later(x: Scene) -> None:
    wake = x.env.app.state.wake
    real = type(wake)._now
    ahead = x.env.__dict__.setdefault("ahead", [0.0])
    ahead[0] += 700
    wake._now = lambda: real(wake) + ahead[0]
    await x.env.__dict__["look"]()
    for _ in range(3000):  # a ring rung at once is posted on the side
        if not await x.db.fetchone("SELECT 1 FROM wake_log WHERE error='pending'"):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("a ring was never answered")


async def test_the_owner_sets_its_saved_task_and_then_a_restart_and_a_ring_start_it(tmp_path):
    async with scene(tmp_path) as x:
        posted = vendor(x)
        r = await set_wake(x)
        assert r.status_code == 200 and r.json()["wake"]["type"] == "routine", r.text
        await cloud.set_enabled(x.db, True, "ayman")
        r = await x.owner.post(f"/v1/teams/kg/members/{ME}/restart")
        assert r.status_code == 200 and posted == ["start"], r.text
        await cloud.drop(x.db, ME)  # that session ended
        await says(x, LEAD, "a secret plan")
        assert posted == ["start", "1 new direct message"]  # never what was written


@pytest.mark.parametrize(
    "case", ["no member", "other wake", "other address", "switch off", "not by the owner", "taken out", "not the owner's word"]
)  # fmt: skip
async def test_every_other_public_agent_and_every_other_setter_stays_refused(tmp_path, case):
    async with scene(tmp_path) as x:
        vendor(x)
        agent, wake, token, code = ME, TASK, "", 403
        if case == "no member":
            agent = OTHER
        elif case == "other wake":
            wake = {"type": "ntfy", "target": {"url": "https://api.example.com/x"}}
        elif case == "other address":
            x.env.app.state.wake_policy = WakePolicy.from_lists(["example.com"], ["routine-tok"])
            code = 422
        elif case == "switch off":
            cloud_members.configure(False)
        elif case == "not by the owner":  # an admin of the machine, as the hub's own command is
            with pytest.raises(AgentError, match="cannot have a wake type"):
                await set_wake_for(x.db, "system-cli", ME, TASK, policy=x.env.app.state.wake_policy)
            token = x.env.tokens[LEAD]
        elif case == "taken out":
            assert (await x.owner.delete(f"/v1/teams/kg/members/{ME}")).status_code == 204
        else:
            async with x.db.write() as c:
                await c.execute("UPDATE team_members SET cloud_ok=0 WHERE agent_id=?", (ME,))
        r = await set_wake(x, agent, wake, token)
        assert r.status_code == code, r.text
        assert await wake_of(x, agent) is None


@pytest.mark.parametrize("how", ["taken out", "switch off"])
async def test_one_that_is_no_member_any_more_is_neither_rung_nor_started(tmp_path, how):
    async with scene(tmp_path) as x:
        posted = vendor(x)
        assert (await set_wake(x)).status_code == 200
        await cloud.set_enabled(x.db, True, "ayman")
        if how == "taken out":
            assert (await x.owner.delete(f"/v1/teams/kg/members/{ME}")).status_code == 204
        else:
            cloud_members.configure(False)
        await says(x, LEAD)
        assert (await x.env.app.state.wake.fire_cloud(ME, "start")).error == "not_a_member"
        row = await x.db.fetchone("SELECT ok, error FROM wake_log WHERE agent_id=? ORDER BY rowid DESC LIMIT 1", (ME,))  # fmt: skip
        assert posted == [] and (row["ok"], row["error"]) == (0, "not_a_member")


@pytest.mark.parametrize("status", ["paused", "stopped"])
async def test_while_its_team_is_paused_it_is_not_rung_and_takes_no_card(tmp_path, status):
    async with scene(tmp_path) as x, x.env.session(DOOR) as s:
        posted, state = vendor(x), x.env.app.state
        assert (await set_wake(x)).status_code == 200
        await cloud.set_enabled(x.db, True, "ayman")
        mine, free = await x.card(), await x.card("Oil the gate", None)
        await ok(s, "claim_task", message_id=mine, **AS_ME)
        posted.clear()

        async def team_is(what: str) -> None:
            async with x.db.write() as c:
                await c.execute("UPDATE teams SET status=? WHERE id='kg'", (what,))

        await team_is(status)
        for tool, args in (
            ("claim_task", {"message_id": free}),
            ("move_task", {"task_id": free, "stage": "in_progress"}),
            ("update_task", {"message_id": mine, "task_state": "completed"}),
            ("add_pipeline_task", {"team": "kg", "title": "More"}),
            ("bind_branch", {"task_id": mine, "repo": "shed", "branch": "b", "commit": SHA}),
        ):
            bad, said = await call(s, tool, **args, **AS_ME)
            assert bad and "team is paused" in str(said), (tool, said)
        assert await x.state(free) == ("submitted", None) and await x.state(mine) == ("working", ME)
        await ok(
            s, "write_handoff", task_id=mine, goal="paint it", **AS_ME
        )  # it may leave its state
        await ok(s, "my_role", **AS_ME)
        await says(x, LEAD)
        assert posted == []
        r = await x.owner.post(f"/v1/teams/kg/members/{ME}/restart")
        assert r.status_code == 409 and f"the team is {status}" in r.text
        await says(x, "ayman")  # Ayman's own words reach it, as they reach a local member
        assert len(posted) == 1
        await ok(s, "read_inbox", **AS_ME)
        await cloud.drop(x.db, ME)
        await says(x, LEAD, "when you are back")
        assert len(posted) == 1
        await rules_tick.end_quiet(state)
        await later(x)
        assert len(posted) == 1  # still paused
        await team_is("running")
        await rules_tick.end_quiet(state)
        await later(x)
        assert len(posted) == 2  # what waited rings when the team goes on
        await ok(s, "move_task", task_id=free, stage="in_progress", **AS_ME)


async def test_the_page_offers_only_a_chat_that_is_in_no_team(tmp_path):
    # in two teams it would rest only with both paused: the paused team's cards would still ring it
    async with scene(tmp_path) as x:
        offered = await cloud_members.addable(x.db)
        assert ME not in offered and OTHER in offered


# ---- the right to tasks: only Ayman's press on the page gives it, to that one chat, as far as its connection has it ----------------
async def rights(x: Scene, who: str) -> list[str]:
    return json.loads(
        (await x.db.fetchone("SELECT scopes FROM agents WHERE id=?", (who,)))["scopes"]
    )


async def without_tasks(x: Scene, *who: str) -> None:
    for one in who:
        kept = json.dumps([s for s in await rights(x, one) if s != "hub:tasks"])
        async with x.db.write() as c:
            await c.execute("UPDATE agents SET scopes=? WHERE id=?", (kept, one))


async def press(x: Scene, chat: str) -> httpx.Response:
    """Ayman on the team page: signed in there, not a token on the API."""
    token = x.owner.headers["authorization"].split()[1]
    c = await login(SimpleNamespace(app=x.env.app, admin=token))
    data = {"chat": chat, "name": "Cloud engineer", "model": "opus", "parent": LEAD}
    head = {**HX, "X-CSRF-Token": c.cookies.get("hub_csrf") or ""}
    return await c.post("/dashboard/agents/teams/kg/cloud/add", data=data, headers=head)


async def test_the_press_gives_the_one_chat_the_right_and_no_other_chat_of_the_connection(tmp_path):
    async with scene(tmp_path, join=False) as x, x.env.session(DOOR) as s:
        await without_tasks(x, ME, OTHER)  # both were named while the connection had no right
        r = await press(x, ME)
        assert r.status_code == 200, r.text
        assert "hub:tasks" in await rights(x, ME)
        assert "hub:tasks" not in await rights(x, OTHER)
        mine = await x.card("Paint the fence", ME)
        await ok(s, "claim_task", message_id=mine, **AS_ME)
        bad, said = await call(
            s, "claim_task", message_id=await x.card("Oil it", None), persona=OTHER
        )
        assert bad and "hub:tasks" in str(said), said


async def test_a_right_the_connection_lacks_is_not_passed_on(tmp_path):
    async with scene(tmp_path, join=False) as x:
        await without_tasks(x, DOOR, ME)
        r = await press(x, ME)
        assert r.status_code == 422 and "its connection has no right to tasks" in r.text, r.text
        assert "hub:tasks" not in await rights(x, ME)
        assert not await x.db.fetchone("SELECT 1 FROM team_members WHERE agent_id=?", (ME,))
        await cloud_members.give_tasks(x.db, await owner_ctx(x), ME)
        assert "hub:tasks" not in await rights(x, ME)


async def test_the_api_and_an_agent_give_no_right(tmp_path):
    async with scene(tmp_path, join=False) as x:
        await without_tasks(x, ME)
        assert (await add(x.owner)).status_code == 201
        assert "hub:tasks" not in await rights(x, ME)
        lead = await owner_ctx(x, LEAD)
        with pytest.raises(HubError):
            await cloud_members.give_tasks(x.db, lead, ME)
        assert "hub:tasks" not in await rights(x, ME)


async def test_named_chats_are_offered_first_and_a_whole_connection_says_what_it_is(tmp_path):
    async with scene(tmp_path, join=False) as x:
        got = [(o["id"], o["whole"]) for o in await cloud_members.offered(x.db)]
        assert [w for _, w in got] == sorted(w for _, w in got)
        assert (ME, False) in got and (DOOR, True) in got
        await without_tasks(x, ME)
        assert (
            next(o for o in await cloud_members.offered(x.db) if o["id"] == ME)["tasks"] == "gets"
        )
        token = x.owner.headers["authorization"].split()[1]
        c = await login(SimpleNamespace(app=x.env.app, admin=token))
        page = (await c.get("/dashboard/agents/teams/kg/cloud")).text
        assert '<option value="" selected disabled>' in page
        assert f"{DOOR}: every chat of this connection without a name" in page
        assert page.index(f'value="{ME}"') < page.index(f'value="{DOOR}"')


async def owner_ctx(x: Scene, who: str = "ayman") -> AuthContext:
    row = await x.db.fetchone(
        "SELECT id, kind, trust_tier, lifecycle, parent_id, scopes FROM agents WHERE id=?", (who,)
    )
    return AuthContext(row["id"], row["kind"], row["trust_tier"], row["lifecycle"], row["parent_id"], frozenset(json.loads(row["scopes"])), "t")  # fmt: skip
