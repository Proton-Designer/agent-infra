"""COMMS-NOTICES: a task_update is pushed to its assignee and poster only, never for a routine system move, and does not say the
same thing twice."""

from __future__ import annotations

import hub.mcp.compact as hub_compact
from hub.delivery import admission, notices
from hub.delivery import tasks as dtasks
from hub.delivery.inbox import fetch_inbox, peek_counts, record_displayed
from hub_channel.push import compact_text
from tests.delivery.conftest import add_message
from tests.delivery.test_wake import NTFY, rig  # noqa: F401  (the dispatcher fixture)

ROOM = "room-general"
PEOPLE = ("lead", "eng", "bystander")


async def team(rig):  # noqa: F811
    """A task the lead posted and `eng` took, in a room where all three hear everything."""
    for who in PEOPLE:
        await rig.agent(who, wake={**NTFY, "min_interval_s": 10})
        await rig.set_notify(ROOM, who, "all")
    tid, _ = await add_message(rig.hub, "lead", kind="task", task=True)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET assignee_id='eng', state='working' WHERE message_id=?", (tid,)
        )
        for who in PEOPLE:
            await c.execute(
                "UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages) WHERE agent_id=?",
                (who,),
            )
    return tid


async def update(rig, tid, actor, state, note=None, result_ref=None):  # noqa: F811
    """The real posting path; returns (seq, who got a live event)."""
    notifier = rig.hub.app.state.notifier
    subs = {who: notifier.subscribe(who) for who in PEOPLE}
    try:
        async with rig.hub.db.write() as c:
            posted = await dtasks._record_update(c, tid, actor, state, note, result_ref)
        await dtasks._announce(rig.hub.db, notifier, actor, posted)
        live = {who for who, s in subs.items() if not s.queue.empty()}
    finally:
        for s in subs.values():
            notifier.unsubscribe(s)
    await rig.d.on_message(posted["seq"])  # nobody is listening now: whoever it is for gets rung
    return posted["seq"], live


async def seen_by(rig, who, **how):  # noqa: F811
    how = {"since": None, "room": None, "mentions_only": False, "limit": 50, **how}
    return [
        m["kind"] for m in await fetch_inbox(rig.hub.db, who, **how) if m["kind"] == "task_update"
    ]


async def test_a_routine_system_move_reaches_nobody_but_stays_readable(rig):  # noqa: F811
    tid = await team(rig)
    for state, note in (("review", "merged d0e62cb2c265"), ("completed", "deployed d0e62cb2c265")):
        seq, live = await update(rig, tid, "system", state, note)
        assert live == set() and await notices.audience(rig.hub.db, seq) == set()
    assert rig.posts == []  # no wake
    for who in PEOPLE:
        assert await seen_by(rig, who, mentions_only=True) == []  # channel push, doorbells
        assert await seen_by(rig, who, addressed=True) == []  # scoped wait
        assert len(await seen_by(rig, who)) == 2  # read_inbox
        counts = await peek_counts(rig.hub.db, who)
        assert (counts["for_me"], counts["unread"] >= 2) == (0, True)
    assert not await rig.d.wake_unread("bystander") or rig.posts == []


async def test_a_blocked_update_reaches_the_poster_only(rig):  # noqa: F811
    tid = await team(rig)
    seq, live = await update(rig, tid, "eng", "input_required", "blocked on lead: which port?")
    assert live == {"lead"} == await notices.audience(rig.hub.db, seq)
    assert len(rig.posts) == 1 and (await rig.log("lead")) and not await rig.log("bystander")
    assert await seen_by(rig, "lead", mentions_only=True) == ["task_update"]
    assert (await peek_counts(rig.hub.db, "lead"))["for_me"] == 1
    for who in ("eng", "bystander"):  # the actor never gets its own; a room member only reads it
        assert await seen_by(rig, who, mentions_only=True) == []
    assert await seen_by(rig, "bystander") == ["task_update"]


async def test_the_other_states_reach_assignee_and_poster_but_never_the_actor(rig):  # noqa: F811
    tid = await team(rig)
    for state in ("review", "failed", "canceled", "completed", "input_required"):
        assert (await update(rig, tid, "eng", state))[1] == {"lead"}, state
        assert (await update(rig, tid, "lead", state))[1] == {"eng"}, state
        assert (await update(rig, tid, "bystander", state))[1] == {"lead", "eng"}, state
    # the hub's own move that is not routine (a card sent back) still reaches them
    assert (await update(rig, tid, "system", "review", "no commit named"))[1] == {"lead", "eng"}
    assert (
        await notices.rings(rig.hub.db, (await update(rig, tid, "lead", "review"))[0], "bystander")
        is False
    )


async def test_a_plain_update_is_not_said_twice_and_a_result_ref_stays(rig):  # noqa: F811
    tid = await team(rig)
    await update(rig, tid, "eng", "review", "eng1-x @abc1234")
    await update(rig, tid, "eng", "completed", "done", "note:x")
    plain, with_ref = [
        m
        for m in await fetch_inbox(
            rig.hub.db, "lead", since=None, room=None, mentions_only=True, limit=9
        )
        if m["kind"] == "task_update"
    ]
    assert plain["data"] is None and plain["thread_root"] == tid
    for shown in (compact_text(plain), hub_compact.render(plain, "lead")):
        assert (
            "data" not in shown and "\n= " not in shown and "task review: eng1-x @abc1234" in shown
        )
    assert with_ref["data"] == {"result_ref": "note:x"}
    assert 'data: {"result_ref":"note:x"}' in compact_text(with_ref)
    assert '= {"result_ref":"note:x"}' in hub_compact.render(with_ref, "lead")


def test_data_that_says_more_than_the_body_is_left_alone():
    full = {"task": "T", "state": "review", "note": "n", "result_ref": None}
    assert notices.slim_data("task_update", "task review: n", "T", full) is None
    assert notices.slim_data("task_update", "task review: n", "PARENT", full) == {"task": "T"}
    for kind, body, data in (
        ("text", "task review: n", full),
        ("task_update", "something else", full),
        ("task_update", "task review: n", {**full, "extra": 1}),
    ):
        assert notices.slim_data(kind, body, "T", data) is data


async def test_the_team_lead_hears_what_needs_a_lead_even_on_a_self_posted_card(rig):  # noqa: F811
    for who in PEOPLE:
        await rig.agent(who, wake={**NTFY, "min_interval_s": 10})
        await rig.set_notify(ROOM, who, "all")
    tid, _ = await add_message(rig.hub, "eng", kind="task", task=True)  # eng posted it and holds it
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, lead_agent_id, created_at, updated_at)"
            " VALUES ('tt','TT','mini','running','lead','x','x')"
        )
        await c.execute(
            "UPDATE tasks SET assignee_id='eng', state='working', team_id='tt' WHERE message_id=?",
            (tid,),
        )
        await c.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)")
    for state in ("review", "input_required", "failed"):
        assert (await update(rig, tid, "eng", state))[1] == {"lead"}, state
        assert (await update(rig, tid, "lead", state))[1] == {"eng"}, state  # never the actor
    assert rig.posts and await rig.log("lead") and not await rig.log("bystander")
    assert len(await seen_by(rig, "lead", mentions_only=True)) == 3  # the channel push
    for state in ("completed", "canceled"):  # nothing for a lead to do
        assert (await update(rig, tid, "eng", state))[1] == set(), state
    for state, note in (("review", "merged abc1234"), ("completed", "deployed abc1234")):
        assert (await update(rig, tid, "system", state, note))[1] == set(), note
    assert (await update(rig, tid, "system", "review", "sent back"))[1] == {"eng", "lead"}


async def test_a_working_or_submitted_update_reaches_nobody_unless_the_assignee_changed(rig):  # noqa: F811
    tid = await team(rig)
    for state, note, actors in (
        ("working", None, ("eng", "lead", "bystander", "system")),
        ("submitted", None, ("eng", "lead", "bystander", "system")),
        ("working", "halfway", ("eng", "system")),  # the assignee's own progress, and the hub's
    ):
        for actor in actors:
            seq, live = await update(rig, tid, actor, state, note)
            assert live == set() == await notices.audience(rig.hub.db, seq), (state, actor)
    assert rig.posts == []  # no wake
    for who in PEOPLE:
        assert await seen_by(rig, who, mentions_only=True) == []  # channel push, doorbells
        assert (await peek_counts(rig.hub.db, who))["for_me"] == 0
    assert len(await seen_by(rig, "bystander")) == 8  # the room copy stays readable (own excluded)
    # words someone else puts on the card reach its assignee, not the poster
    for actor in ("lead", "bystander"):
        assert (await update(rig, tid, actor, "working", "rename it"))[1] == ({"eng"} - {actor})
    seq, live = await update(rig, tid, "bystander", "working", "reassigned from eng to eng")
    assert live == {"lead", "eng"}
    async with rig.hub.db.write() as c:
        posted = await dtasks._record_update(c, tid, "eng", "working", None, None, assigned=True)
    assert await notices.audience(rig.hub.db, posted["seq"]) == {"lead"}


async def test_a_team_card_posted_by_its_own_assignee_rings_nobody_until_it_needs_the_lead(rig):  # noqa: F811
    await team(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, lead_agent_id, created_at, updated_at)"
            " VALUES ('tt','TT','mini','running','lead','x','x')"
        )

    async def card(poster, assignee):
        tid, seq = await add_message(rig.hub, poster, kind="task", task=True)
        async with rig.hub.db.write() as c:
            await c.execute(
                "UPDATE tasks SET team_id='tt', assignee_id=? WHERE message_id=?", (assignee, tid)
            )
        await rig.d.on_message(seq)
        return tid, seq

    async def cards_for(who):
        got = await fetch_inbox(
            rig.hub.db, who, since=None, room=None, mentions_only=True, limit=50
        )
        return [m["id"] for m in got if m["kind"] == "task"]

    mine, seq = await card("eng", "eng")
    assert rig.posts == [] and await notices.audience(rig.hub.db, seq) == set()
    for who in ("lead", "bystander"):
        assert mine not in await cards_for(who)  # no channel push, no doorbell
    # it needs the lead: the lead hears that, the bystander still does not
    assert (await update(rig, mine, "eng", "input_required", "which port?"))[1] == {"lead"}
    # the control: a card handed to someone else rings as before
    theirs, seq = await card("lead", "eng")
    assert "eng" in await notices.audience(rig.hub.db, seq) and theirs in await cards_for("eng")


async def test_a_new_tasks_lineage_is_not_a_reply_but_a_real_reply_still_is(rig):  # noqa: F811
    """NOTICE-NOISE-2: a new card's caused_by (loop-breaker lineage) pointed at the lead's card, so it reached the lead whole."""
    await team(rig)
    parent, _ = await add_message(rig.hub, "lead", kind="task", task=True)
    long = "spec line\n" * 60

    async def child(kind):
        mid, seq = await add_message(
            rig.hub, "bystander", body=long, kind=kind, task=kind == "task"
        )
        async with rig.hub.db.write() as c:
            await c.execute("UPDATE messages SET caused_by=? WHERE id=?", (parent, mid))
        [env] = [
            m
            for m in await fetch_inbox(
                rig.hub.db, "lead", since=seq - 1, room=None, mentions_only=False, limit=5
            )
        ]
        return (await admission.project(rig.hub.db, "lead", [env], force=True))[0]

    assert (await child("task")).get("lite") is True
    assert (await child("text")).get("lite") is None  # control: an answer to my message is whole


async def test_what_the_session_displayed_comes_back_as_a_stub(rig):  # noqa: F811
    await team(rig)

    async def bodies(who="lead", **how):
        how = {"since": None, "room": None, "mentions_only": False, "limit": 50, **how}
        return {m["id"]: m["content"] for m in await fetch_inbox(rig.hub.db, who, **how)}

    long = "a long pushed note " * 10
    shown, seq = await add_message(rig.hub, "eng", body=long)
    other, _ = await add_message(rig.hub, "eng", body=long)
    owner, _ = await add_message(rig.hub, "ayman", body=long)
    await record_displayed(rig.hub.db, "lead", [shown, owner, "not an id"])
    got = await bodies()
    assert got[shown] == f'[already pushed into your session: get_message("{shown}")]'
    assert got[other] == long and got[owner] == long  # his own is always whole
    assert (await bodies(show_all=True))[shown] == long
    assert (await bodies(since=seq - 1))[shown] == long  # a push client reads by cursor
    assert (await bodies("bystander"))[shown] == long  # another reader is not affected
