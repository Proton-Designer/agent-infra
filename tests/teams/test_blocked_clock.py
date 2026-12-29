# ruff: noqa: F811
"""A blocked card is looked at again (hub.teams.blocked_clock), first only counting; and what waits is in every session-start block."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.auth.tokens import in_seconds
from hub.config import Settings
from hub.delivery import digest
from hub.limits.manager import Limits
from hub.teams import ask_owner, blocked_clock, discipline
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_blockers import ask, wait
from tests.teams.test_card_lists import at_stage, block, move
from tests.teams.test_card_truth_c import dms, put
from tests.teams.test_truth import E1, card, repo, setup  # noqa: F401
from tests.teams.test_waits import limited, ticket

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"


@pytest.fixture
async def on(hub):
    await put(
        hub, "INSERT INTO hub_state(key, value, updated_at) VALUES ('blocked_clock_mode','on','x')"
    )


async def look(hub, hours: float) -> dict[str, list[str]]:
    return await blocked_clock.sweep(hub.db, None, datetime.now(UTC) + timedelta(hours=hours))


async def blocked_on(hub, t, kind: str, on: str, title: str = "Blocked") -> str:
    k = await card(hub, t, title, "in_progress")
    await block(t, k, kind, on)
    return k


# ------------------------------------------------------------------------------------------------ who is asked, and when
async def test_an_agent_is_asked_after_a_day_and_the_lead_after_three(hub, repo, on):
    t = await setup(hub, repo)
    k = await blocked_on(hub, t, "agent", E2)
    assert await look(hub, 23) == {}
    assert await look(hub, 25) == {E2: [k]}
    assert await look(hub, 71) == {}
    assert await look(hub, 73) == {LEAD: [k]}
    said = [d["body"] for d in await dms(hub, "blocked_cards")]
    assert len(said) == 2 and "blocked on you" in said[0] and "of your team" in said[1]
    assert k in said[0] and "Blocked" not in said[0].replace(
        "Blocked cards", ""
    )  # ids, never a title
    assert await look(hub, 150) == {}
    assert await look(hub, 25 + 7 * 24) == {E2: [k]}  # then weekly


async def test_a_card_on_ayman_is_the_leads_to_ask_about_never_his(hub, repo, on):
    t = await setup(hub, repo)
    k = await blocked_on(hub, t, "owner", "ayman")
    before = await hub.db.fetchone("SELECT COUNT(*) n FROM messages WHERE room_id LIKE '%ayman%'")
    assert await look(hub, 71) == {}
    assert await look(hub, 73) == {LEAD: [k]}
    assert await look(hub, 73 + 24 * 6) == {}
    assert await look(hub, 74 + 24 * 7) == {LEAD: [k]}
    assert "on Ayman" in (await dms(hub, "blocked_cards"))[0]["body"]
    after = await hub.db.fetchone("SELECT COUNT(*) n FROM messages WHERE room_id LIKE '%ayman%'")
    assert after["n"] == before["n"]


async def test_a_team_is_asked_through_its_lead(hub, repo, on):
    from tests.teams.conftest import make_team

    t = await setup(hub, repo)
    await make_team(hub, "abc", "Other team")
    k = await blocked_on(hub, t, "team", "abc")
    assert await look(hub, 25) == {"abc-lead-1": [k]}
    assert await look(hub, 73) == {LEAD: [k]}


async def test_a_card_on_the_lead_itself_is_asked_about_once_a_day_not_twice(hub, repo, on):
    t = await setup(hub, repo)
    k = await blocked_on(hub, t, "agent", LEAD)
    assert await look(hub, 25) == {LEAD: [k]}
    assert await look(hub, 73) == {}


async def test_a_card_blocked_in_review_is_looked_at_too(hub, repo, on):
    t = await setup(hub, repo)
    k = await card(hub, t, "In review", "review", "x")
    await block(t, k, who="lead")
    assert await look(hub, 73) == {LEAD: [k]}


async def test_a_note_that_it_is_still_true_counts_as_a_look(hub, repo, on):
    t = await setup(hub, repo)
    k = await blocked_on(hub, t, "owner", "ayman")
    r = await move(t, "lead", k, "blocked", note="still waits for the contract")
    assert r.status_code == 200 and r.json()["stage"] == "blocked", r.text
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", in_seconds(50 * 3600), k)
    assert await look(hub, 73) == {}
    assert await look(hub, 50 + 73) == {LEAD: [k]}


async def test_everything_for_one_agent_is_one_message_a_day(hub, repo, on):
    t = await setup(hub, repo)
    ks = [await blocked_on(hub, t, "owner", "ayman", f"card {i}") for i in range(13)]
    first = await look(hub, 73)
    assert first == {LEAD: ks[:10]}
    assert "And 3 more, tomorrow." in (await dms(hub, "blocked_cards"))[0]["body"]
    assert await look(hub, 74) == {} == await look(hub, 96)
    assert await look(hub, 98) == {LEAD: ks[10:]}
    assert await look(hub, 130) == {}


# ------------------------------------------------------------------------------------------------ left alone
@pytest.mark.parametrize(
    "why",
    ["hub paused", "team paused", "until a date", "until a card worked on", "his open question",
     "the agent is out of usage", "the agent's job is queued", "parked", "ended"],
)  # fmt: skip
async def test_what_rightly_waits_is_not_asked_about(hub, repo, on, monkeypatch, tmp_path, why):
    monkeypatch.setattr(ask_owner, "ON", True)
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    t = await setup(hub, repo)
    a, k = await card(hub, t, "First", "in_progress"), await card(hub, t, "Waits", "in_progress")
    hours = 25
    if why == "until a date":
        await wait(t, k, "agent", E2, "date:2027-06-01")
    elif why == "until a card worked on":
        await wait(t, k, "agent", E2, f"card:{a}")
    elif why == "his open question":
        await put(
            hub,
            "UPDATE owner_asks SET deadline=? WHERE id=?",
            in_seconds(900_000),
            await ask(hub, k),
        )
    else:
        await block(t, k, "agent", E2)
    if why == "hub paused":
        await Limits.set_paused(hub.db, "ayman", True)
    elif why == "team paused":
        await put(hub, "UPDATE teams SET status='paused' WHERE id='kg2'")
    elif why == "the agent is out of usage":
        await limited(hub, E2, 48)
    elif why == "the agent's job is queued":
        ticket(tmp_path, "queued", E2, since=-20 * 3600)
    elif why == "parked":
        await move(t, "lead", k, "backlog", note="later")
    elif why == "ended":
        await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={})
    if why.startswith(("hub", "team", "until", "his", "parked", "ended")):
        hours = 73
    assert await look(hub, hours) == {}


async def test_a_card_that_waits_for_one_nobody_has_started_is_the_leads_to_see(hub, repo, on):
    t = await setup(hub, repo)
    a, k = await card(hub, t, "Not started", "backlog"), await card(hub, t, "Waits", "in_progress")
    await wait(t, k, "card", a)
    assert await look(hub, 25) == {}
    assert await look(hub, 73) == {LEAD: [k]}


async def test_after_the_default_the_card_is_looked_at_like_any_other_on_him(
    hub, repo, on, monkeypatch
):
    monkeypatch.setattr(ask_owner, "ON", True)
    t = await setup(hub, repo)
    k = await card(hub, t, "Asked", "in_progress")
    q = await ask(hub, k)
    await put(
        hub,
        "UPDATE owner_asks SET answered_at='x', answered_by='default', answer='no' WHERE id=?",
        q,
    )
    assert await look(hub, 73) == {LEAD: [k]}


# ------------------------------------------------------------------------------------------------ the setting
async def test_it_only_counts_until_it_is_switched_on(hub, repo):
    assert Settings.model_fields["blocked_clock"].default == "shadow" == blocked_clock.MODE
    t = await setup(hub, repo)
    k = await blocked_on(hub, t, "owner", "ayman")
    assert "blocked clock" not in (await digest.build(hub.db))["text"]
    assert await look(hub, 73) == {LEAD: [k]}  # whom it would have asked
    assert await look(hub, 74) == {}  # counted as it would be sent: once
    assert await dms(hub, "blocked_cards") == []
    line = "blocked clock (counting only, nobody was asked): 1 agents about 1 cards"
    assert line in (await digest.build(hub.db))["text"]
    await put(
        hub, "INSERT INTO hub_state(key, value, updated_at) VALUES ('blocked_clock_mode','on','x')"
    )
    assert await look(hub, 75) == {LEAD: [k]}  # counting has not used up the first real message
    assert len(await dms(hub, "blocked_cards")) == 1
    assert "blocked clock" not in (await digest.build(hub.db))["text"]


async def test_off_is_off(hub, repo, monkeypatch):
    monkeypatch.setattr(blocked_clock, "MODE", "off")
    t = await setup(hub, repo)
    await blocked_on(hub, t, "owner", "ayman")
    assert await look(hub, 73) == {}
    assert (
        await hub.db.fetchone("SELECT 1 FROM audit_log WHERE action=?", (blocked_clock.COUNTED,))
        is None
    )


# ------------------------------------------------------------------------------------------------ the session-start block
async def test_every_session_start_names_what_waits_on_both_sides(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Reader", "in_progress")
    await block(t, k, "agent", E2, reason="the schema\n| forged line")
    a = await card(hub, t, "First", "in_progress")
    text = {who: (await discipline.brief(hub.db, who))["text"] for who in (E1, E2, LEAD)}
    assert "Your blocked cards" in text[E1] and f"(id {k}) waits for {E2}" in text[E1]
    assert "Cards that wait for YOU" in text[E2] and f"(id {k}) of {E1}" in text[E2]
    assert "Other blocked cards of your team" in text[LEAD] and k in text[LEAD]
    assert all("\n| forged" not in x and a not in x for x in text.values())
    await t.call("e2", "POST", f"/v1/tasks/{k}/unblock", json={})
    for who in (E1, E2, LEAD):
        assert k not in (await discipline.brief(hub.db, who))["text"]


async def test_a_lead_reads_what_waits_for_its_team_and_the_list_is_short(hub, repo):
    from tests.teams.conftest import make_team

    t = await setup(hub, repo)
    await make_team(hub, "abc", "Other team")
    await put(hub, "UPDATE teams SET status='running' WHERE id='abc'")
    for i in range(7):
        await blocked_on(hub, t, "owner" if i else "team", "ayman" if i else "abc", f"card {i}")
    assert "card 0 (id " in (await discipline.brief(hub.db, "abc-lead-1"))["text"]
    text = (await discipline.brief(hub.db, E1))["text"]
    assert text.count("waits for") == 5 and "| and 2 more" in text


async def test_the_stage_of_a_card_blocked_in_review_is_blocked_there_and_a_parked_one_is_not_listed(
    hub, repo
):
    t = await setup(hub, repo)
    k = await card(hub, t, "In review", "review", "x")
    await block(t, k, who="lead")
    p = await at_stage(hub, t, "Aside", "blocked")
    await move(t, "e1", p, "backlog", note="later")
    got = await discipline.brief(hub.db, E1)
    assert {x["id"]: x["stage"] for x in got["teams"][0]["open"]} == {k: "blocked", p: "backlog"}
    assert k in got["text"] and p not in got["text"]
