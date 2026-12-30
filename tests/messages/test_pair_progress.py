"""PAIR-LIMIT-PROGRESS: two agents are paused for messages that go back and forth quickly with nothing to show for it, not for
working. The progress here is made with the real tools, so what counts is what the hub itself records."""

from __future__ import annotations

import asyncio
import itertools
import re
from datetime import datetime, timedelta

import pytest

from hub.db.conn import Database
from hub.limits import Limits, manager
from hub.messages import breaks
from hub.messages import service as messages
from hub.teams import binding, coverage, pipeline, truth
from tests.mcp.conftest import Env, with_env
from tests.teams.test_teams_mcp import OWNER, call, setup

LEAD, ENG, OTHER = "kg2-lead-1", "kg2-engineer-1", "kg2-engineer-2"
_n = itertools.count()


_patch: list[pytest.MonkeyPatch] = []


@pytest.fixture(autouse=True)
def small_limits(monkeypatch):
    _patch[:] = [monkeypatch]
    for name in (
        "AGENT_SENDS_PER_MIN",
        "ROOM_MSGS_PER_MIN",
        "TOOL_CALLS_PER_MIN",
    ):  # many sends in a few seconds here
        monkeypatch.setattr(manager, name, 10_000)
    for name, value in (("PAIR_LIMIT", 4), ("PAIR_CEILING", 12)):
        monkeypatch.setattr(manager, name, value)
    monkeypatch.setattr(
        messages, "HOP_LIMIT", 1000
    )  # out of the way: these chains are about the pair limit


async def ready(env: Env) -> None:
    await setup(env)
    env.app.state.limits = Limits(
        agent_per_min=10_000, room_per_min=10_000, tool_calls_per_min=10_000
    )
    _patch[0].setattr(
        truth, "ON", True
    )  # reviews on the card (the app sets it from its settings when it starts)


async def say(env: Env, who: str, to: str, text: str = "and you?") -> str:
    """ "" when sent, else the refusal."""
    out, err = await call(env, who, "send", to_agent=to, text=f"{text} {next(_n)}")
    return str(out) if err else ""


async def talk(env: Env, n: int, text: str = "and you?") -> tuple[int, str]:
    """Up to `n` messages of LEAD and ENG, in turn: how many went through, and the refusal that stopped them."""
    for i in range(n):
        a, b = (LEAD, ENG) if i % 2 == 0 else (ENG, LEAD)
        if refused := await say(env, a, b, text):
            return i, refused
    return n, ""


async def sql(env: Env, text: str, *args) -> None:
    async with env.app.state.db.write() as c:
        await c.execute(text, args)


async def age(env: Env, minutes: int) -> None:
    """Every message of the two is `minutes` older."""
    await sql(
        env,
        "UPDATE messages SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ', created_at, ?) WHERE room_id LIKE 'dm:%'",
        f"-{minutes} minutes",
    )
    for column in ("base", "until", "stopped_at"):  # ...and so is their break
        await sql(
            env,
            f"UPDATE loop_breaks SET {column}=strftime('%Y-%m-%dT%H:%M:%fZ', {column}, ?) WHERE {column} != ''",
            f"-{minutes} minutes",
        )


async def card(env: Env, assignee: str = ENG) -> str:
    out, err = await call(
        env, LEAD, "add_pipeline_task", team="kg2", title=f"card {next(_n)}", assignee=assignee
    )
    assert not err, out
    return out["id"]


async def move(env: Env, who: str, task: str, stage: str, **kw) -> None:
    out, err = await call(env, who, "move_task", task_id=task, stage=stage, **kw)
    assert not err, out


async def stopped_then(env: Env, record) -> int:
    """Talk to the limit, let `record` happen, and say how many more messages go through."""
    sent, refused = await talk(env, 10)
    assert sent == 4 and "nothing finished" in refused, (sent, refused)
    await record()
    return (await talk(env, 10))[0]


@with_env
async def test_a_fast_loop_stops_and_says_why_and_a_person_reopens_it(env: Env):
    await ready(env)
    sent, refused = await talk(
        env, 10, "done, committed, reviewed and deployed"
    )  # words are nothing
    assert sent == 4, refused
    assert "NOT SENT" in refused and "nothing finished" in refused and "write again at" in refused
    assert "you will be rung" in refused and "It ends at once when you finish" in refused
    assert not await env.app.state.db.fetchall(
        "SELECT 1 FROM messages WHERE room_id='dm:ayman:system'"
    )
    room = await env.app.state.db.fetchone("SELECT room_id FROM messages WHERE body LIKE 'done, %'")
    db = env.app.state.db
    await sql(
        env,
        "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at) VALUES (?,'ayman','member','2026-01-01T00:00:00.000Z')",
        room["room_id"],
    )
    await messages.send_message(db, OWNER, room["room_id"], "go on", limits=Limits())
    assert (await talk(env, 10))[0] == 4  # a count of its own again


@with_env
async def test_a_card_that_arrives_counts_once_however_it_is_moved(env: Env):
    await ready(env)
    task = await card(env)

    async def to_review():
        await move(env, ENG, task, "in_progress")
        await move(env, ENG, task, "review", reviewer=LEAD)

    assert await stopped_then(env, to_review) == 4  # the review request's own DM is not counted

    async def to_and_fro():
        await move(env, ENG, task, "in_progress")
        await move(env, ENG, task, "review", reviewer=LEAD)

    await to_and_fro()
    assert await say(env, LEAD, ENG)  # the same card at the same stage: nothing new


@with_env
async def test_a_verdict_counts_once(env: Env):
    await ready(env)
    task = await card(env)
    await move(env, ENG, task, "in_progress")
    await move(env, ENG, task, "review", reviewer=LEAD)

    async def verdict():
        out, err = await call(
            env, LEAD, "update_task", message_id=task, verdict="CHANGES", note="once more"
        )
        assert not err, out

    await talk(env, 10)  # the card's arrival at review is used up by these
    await verdict()
    assert (await talk(env, 10))[0] == 4
    await move(env, ENG, task, "review", reviewer=LEAD)
    await verdict()
    assert await say(env, LEAD, ENG)


@with_env
async def test_a_commit_counts_once_on_a_card_and_on_main(env: Env):
    await ready(env)
    db = env.app.state.db
    task = await card(env)

    def on_the_card(sha: str, patch: str):
        return lambda: binding._keep(db, ENG, "/r", "b", sha, task, patch, worked=True)  # noqa: SLF001

    assert await stopped_then(env, on_the_card("a" * 40, "f" * 40)) == 4
    await on_the_card("a" * 40, "f" * 40)()  # the same sha again
    await on_the_card("b" * 40, "f" * 40)()  # amended: the same change under another sha
    assert await say(env, LEAD, ENG)
    await coverage.committed_by(db, ENG, "c" * 40)  # a commit on main
    assert (await talk(env, 10))[0] == 4
    await coverage.committed_by(db, ENG, "c" * 40)
    assert await say(env, LEAD, ENG)


@with_env
async def test_what_others_do_is_not_the_twos_progress(env: Env):
    await ready(env)
    theirs = await card(env, assignee=OTHER)
    await talk(env, 10)
    await move(env, OTHER, theirs, "in_progress")
    await move(env, OTHER, theirs, "review", reviewer=LEAD)
    await coverage.committed_by(env.app.state.db, OTHER, "d" * 40)
    assert await say(env, LEAD, ENG)


@with_env
async def test_a_deploy_of_their_card_is_progress(env: Env):
    await ready(env)
    task = await card(env)

    async def deployed():
        await sql(
            env,
            "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES"
            " ('z-deploy', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 'system', 'task.stage', ?,"
            ' \'{"from":"review","to":"completed","by":"git","live":"abc"}\')',
            task,
        )
        await asyncio.sleep(0.01)

    assert await stopped_then(env, deployed) == 4


@with_env
async def test_slow_work_goes_on_until_the_ceiling(env: Env):
    await ready(env)
    for _ in range(4):
        assert (await talk(env, 3)) == (3, "")
        await age(env, 61)
    sent, refused = await talk(env, 3)
    assert sent == 0 and "reached 12 messages in 24 h" in refused and "Only a person" in refused, (
        sent,
        refused,
    )
    task = await card(env)
    await move(env, ENG, task, "in_progress")
    await move(env, ENG, task, "review", reviewer=LEAD)
    assert "24 h" in await say(env, LEAD, ENG)  # progress does not end the break over the ceiling
    await age(env, 16)
    assert (await talk(env, 20))[0] == 10  # it ends by itself
    assert (await env.app.state.db.fetchone("SELECT step FROM loop_breaks"))["step"] == 2


@with_env
async def test_a_break_ends_by_itself_and_the_steps_grow(env: Env):
    await ready(env)
    assert (await talk(env, 10))[0] == 4
    for step, minutes, next_minutes in ((1, 15, 30), (2, 30, 60), (3, 60, 240), (4, 240, 240)):
        assert await say(env, LEAD, ENG)  # still on the break
        await age(env, minutes + 1)
        sent, refused = await talk(env, 20)
        assert sent == 10 and "NOT SENT" in refused, (step, sent, refused)
        row = await env.app.state.db.fetchone("SELECT step, until, stopped_at FROM loop_breaks")
        took = datetime.fromisoformat(row["until"]) - datetime.fromisoformat(row["stopped_at"])
        assert (row["step"], took) == (step + 1, timedelta(minutes=next_minutes))


@with_env
async def test_a_new_chain_does_not_get_round_a_break(env: Env):
    await ready(env)
    _patch[0].setattr(manager, "CHAINS", True)  # a silence starts a new chain
    _patch[0].setattr(manager, "CHAIN_IDLE_RESET_S", 60)
    assert (await talk(env, 10))[0] == 4
    await sql(
        env,
        "UPDATE messages SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ', created_at, '-5 minutes') WHERE room_id LIKE 'dm:%'",
    )
    assert "NOT SENT" in await say(env, LEAD, ENG)


@with_env
async def test_the_refused_agent_is_rung_once_when_the_break_is_over(env: Env):
    await ready(env)
    db, state = env.app.state.db, env.app.state
    assert (await talk(env, 10))[0] == 4  # LEAD's fifth was refused
    assert await breaks.ring_due(db, state) == []  # still running
    await age(env, 16)
    await Limits.set_paused(db, "ayman", True)
    assert await breaks.ring_due(db, state) == []  # his pause: nobody is rung, and the ring waits
    await Limits.set_paused(db, "ayman", False)
    assert await breaks.ring_due(db, state) == [LEAD]
    assert await breaks.ring_due(db, state) == []
    got = await db.fetchall("SELECT room_id, body FROM messages WHERE body LIKE 'Your break%'")
    assert len(got) == 1 and LEAD in got[0]["room_id"] and "was not sent" in got[0]["body"]
    # Ayman reads this DM in the console: his zone and a whole date, never the stored UTC text
    assert re.search(
        r"send at [A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d\d [AP]M CT was not sent", got[0]["body"]
    ), got[0]["body"]
    assert await talk(env, 3) == (3, "")  # the ring fed nothing


@with_env
async def test_progress_ends_a_running_break_and_rings(env: Env):
    await ready(env)
    db = env.app.state.db
    assert (await talk(env, 10))[0] == 4
    await asyncio.sleep(0.01)
    await coverage.committed_by(db, ENG, "e" * 40)
    assert await breaks.ring_due(db, env.app.state) == [LEAD]
    assert await talk(env, 3) == (3, "")


@with_env
async def test_the_hop_limit_is_a_break_too(env: Env):
    await ready(env)
    _patch[0].setattr(manager, "PAIR_LIMIT", 0)
    _patch[0].setattr(messages, "HOP_LIMIT", 4)
    sent, refused = await talk(env, 10)
    assert sent == 4 and "hop limit" in refused and "write again at" in refused, (sent, refused)
    await age(env, 16)
    assert (await talk(env, 20))[0] == 10
    await asyncio.sleep(0.01)
    await coverage.committed_by(env.app.state.db, ENG, "9" * 40)
    sent, refused = await talk(env, 20)
    assert sent == 4, (sent, refused)  # progress: the hop limit's own allowance again


def test_the_most_two_agents_can_say_in_a_day_with_nothing_done():
    """The worst case, run on the rule itself (20 per hour, 100 per day): the sender tries every `every` seconds."""
    most = {}
    for every in (1, 60, 181, 200, 600, 900):
        start = datetime.fromisoformat("2026-01-01T00:00:00+00:00")
        times: list[str] = []
        rec = None
        for second in range(0, 3 * 86400, every):
            at = breaks._iso(start + timedelta(seconds=second))  # noqa: SLF001
            day = breaks._iso(start + timedelta(seconds=second - 86400))  # noqa: SLF001
            hour = breaks._iso(start + timedelta(seconds=second - 3600))  # noqa: SLF001
            ceiling = sum(t > day for t in times[-200:]) >= 100
            trigger = "pair" if ceiling or sum(t > hour for t in times[-200:]) >= 20 else None
            ok, rec, _ = breaks.decide(
                at, rec, times[-200:], trigger=trigger, fresh=20, progress_at=None, person_at=None, ceiling=ceiling,
                window_s=3600,
            )  # fmt: skip
            if ok:
                times.append(at)
        sent = [datetime.fromisoformat(t) for t in times]
        most[every] = max(sum(a <= t < a + timedelta(days=1) for t in sent) for a in sent)
    print("most in any 24 h, by seconds between tries:", most)
    assert max(most.values()) <= WORST, most


WORST = 170  # measured: 165 for a sender that paces itself under the hourly limit, 108 flat out


@with_env
async def test_a_card_event_gets_through_a_running_break_and_the_verdict_ends_it(env: Env):
    await ready(env)
    db = env.app.state.db
    task = await card(env)
    await move(env, ENG, task, "in_progress")
    await move(env, ENG, task, "review", reviewer=LEAD)
    await talk(env, 10)  # the card's arrival is used up
    out, err = await call(
        env, LEAD, "update_task", message_id=task, verdict="CHANGES", note="again"
    )
    assert not err, out
    assert (await talk(env, 10))[0] == 4  # the first verdict was progress; now a break is running
    assert await say(env, LEAD, ENG)

    async def got(kind: str) -> int:
        return len(
            await db.fetchall(
                "SELECT 1 FROM messages WHERE card_event=1 AND json_extract(data,'$.kind')=?",
                (kind,),
            )
        )

    asked, judged = await got("task_review"), await got("task_verdict")
    await move(
        env, ENG, task, "review", reviewer=LEAD
    )  # asked again: no new progress, the break goes on
    assert await got("task_review") == asked + 1
    assert await say(env, LEAD, ENG)
    await coverage.committed_by(db, ENG, "7" * 40)
    out, err = await call(
        env, LEAD, "update_task", message_id=task, verdict="CHANGES", note="once more"
    )
    assert not err, out
    assert await got("task_verdict") == judged + 1
    assert await say(env, LEAD, ENG) == ""


@with_env
async def test_a_verdict_alone_ends_a_running_break(env: Env):
    await ready(env)
    task = await card(env)
    await move(env, ENG, task, "in_progress")
    await move(env, ENG, task, "review", reviewer=LEAD)
    assert (await talk(env, 10))[0] == 4
    await asyncio.sleep(0.01)
    out, err = await call(env, LEAD, "update_task", message_id=task, verdict="APPROVE", note="good")
    assert not err, out
    assert await env.app.state.db.fetchone(
        "SELECT 1 FROM messages WHERE card_event=1 AND json_extract(data,'$.kind')='task_verdict'"
    )
    assert await talk(env, 3) == (3, "")


@with_env
async def test_an_agent_cannot_mark_its_own_message_as_a_card_event(env: Env):
    await ready(env)
    assert (await talk(env, 10))[0] == 4
    out, err = await call(
        env, LEAD, "send", to_agent=ENG, text="x", data={"card_event": True, "kind": "task_review"}
    )
    assert err and "NOT SENT" in str(out), out


@with_env
async def test_a_card_cycled_to_and_fro_does_not_talk_without_end(env: Env):
    await ready(env)
    db = env.app.state.db
    task = await card(env)
    await move(env, ENG, task, "in_progress")
    assert (await talk(env, 10))[0] == 4  # a break is running
    for _ in range(30):
        await move(env, ENG, task, "review", reviewer=LEAD)
        out, err = await call(
            env, LEAD, "update_task", message_id=task, verdict="CHANGES", note="again"
        )
        assert not err, out  # the card still moves
    sent = await db.fetchall(
        "SELECT sender_id, card_event FROM messages WHERE json_extract(data,'$.task_id')=? AND json_extract(data,'$.kind')"
        " IN ('task_review','task_verdict')",
        (task,),
    )
    free = [r["sender_id"] for r in sent if r["card_event"]]
    assert sorted(free) == [ENG] * 6 + [LEAD] * 6, free
    assert len(sent) < 30, len(sent)  # past the free ones they count, and the loop is held
    # the count is of stored messages: another hub process on the same file sees it
    file = (await db.fetchone("SELECT file FROM pragma_database_list WHERE name='main'"))["file"]
    again = await Database.open(file)
    try:
        data = {"task_id": task}
        assert await pipeline._card_dms_lately(again, ENG, LEAD, data) >= pipeline.CARD_DMS_PER_HOUR  # noqa: SLF001
    finally:
        await again.close()


@with_env
async def test_rework_with_new_commits_is_never_held(env: Env):
    await ready(env)
    db = env.app.state.db
    task = await card(env)
    await move(env, ENG, task, "in_progress")
    for i in range(12):  # twice the free card DMs each way
        await asyncio.sleep(0.01)
        await coverage.committed_by(db, ENG, f"{i:040x}")
        await move(env, ENG, task, "review", reviewer=LEAD)
        out, err = await call(
            env, LEAD, "update_task", message_id=task, verdict="CHANGES", note="again"
        )
        assert not err, out
    sent = await db.fetchall(
        "SELECT 1 FROM messages WHERE json_extract(data,'$.task_id')=? AND json_extract(data,'$.kind') IN ('task_review','task_verdict')",
        (task,),
    )
    assert len(sent) == 24, len(sent)


@with_env
async def test_two_sends_at_once_cannot_both_pass(env: Env):
    await ready(env)
    assert await talk(env, 3) == (3, "")
    both = await asyncio.gather(say(env, ENG, LEAD), say(env, LEAD, ENG))
    assert sorted(bool(r) for r in both) == [False, True], both
