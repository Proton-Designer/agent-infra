# ruff: noqa
"""Item 11: what the Board makes one, and what it cannot."""
import pytest
from hub.agents import service as agents_service
from hub.teams import ask_owner
from tests.board.conftest import *  # noqa
from tests.board.conftest import mail
from tests.board.test_cases import *  # noqa
from tests.board.test_cases import FRIEND
for _n in [n for n in dir() if n.startswith("test_")]:
    del globals()[_n]


async def _flight_change(h):
    h.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 9:00 PM"))
    await h.run(local(11))
    h.google.deliver(mail(GATE.format("C42")))
    await h.run(h.now + 5 * MIN)


async def test_control_the_hub_alone_buzzes_once(h):
    await _flight_change(h)
    assert len(h.told()) + len(h.rings) == 1, (h.told(), h.rings)


async def test_control_an_agents_dm_about_it_adds_no_buzz(h):
    await _flight_change(h)
    r = await h.call("alpha", "POST", "/v1/dm/ayman/messages", body="your gate changed to C42")
    assert r.status_code == 201, r.text
    await h.run(h.now + 5 * MIN)
    assert len(h.told()) + len(h.rings) == 1, (h.told(), h.rings)


async def test_an_agents_question_about_the_same_thing_adds_no_buzz(h, monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)
    await _flight_change(h)
    ctx = type("C", (), {"agent_id": "alpha", "tier": "local", "scopes": frozenset({"hub:send"}), "kind": "claude_code"})()
    await ask_owner.create(h.db, h.app.state, ctx, "AB1234 now leaves from C42, rebook the car?", ["yes", "no"], "no", 600, now=h.now)
    await h.run(h.now + 5 * MIN)
    assert len(h.told()) + len(h.rings) == 1, f"item push {[t for _, t in h.told()]} and {len(h.rings)} ring for the question"


async def test_a_cloud_agent_that_saw_the_mail_itself_can_say_so(h):
    """Duet, Gemini, ChatGPT: public or external tier. They cannot put what they saw on the board, nor ask whether it is told."""
    got = {}
    for tier in ("public", "external"):
        a = await agents_service.create_permanent(h.db, None, id=f"cloud-{tier}", kind="claude_app", tier=tier, scopes=["hub:read", "hub:send"])
        h.tokens[a.id] = a.token
        r = await h.call(a.id, "POST", "/v1/items/report", ids=[["message_id", "<one@bluekite.example>"]], kind="mail")
        got[tier] = r.status_code
    assert set(got.values()) <= {200, 201}, got
