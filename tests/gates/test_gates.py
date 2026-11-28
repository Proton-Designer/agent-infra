# ruff: noqa: F811
"""EVIDENCE-GATES P1: the three modes, the two escapes, who may switch them, and the digest line."""

from __future__ import annotations

import json

import pytest

from hub.delivery import digest
from hub.gates import service as gates
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401

AGENT, OTHER = "builder", "reviewer"


@pytest.fixture(autouse=True)
def switched_on(hub, monkeypatch):  # after the app: creating it reads the flag
    monkeypatch.setattr(gates, "ON", True)


async def events(hub):
    return [
        (r["gate"], r["agent_id"], r["outcome"])
        for r in await hub.db.fetchall("SELECT * FROM gate_events ORDER BY rowid")
    ]


async def notices(hub):
    return await hub.db.fetchall(
        "SELECT body FROM messages WHERE json_extract(data,'$.alert')='gate_repair'"
    )


async def setup(hub):
    await hub.make(AGENT)
    await hub.make(OTHER)


async def run(hub, agent=AGENT, **kw):
    return await gates.check(hub.db, None, "proof_done", agent, "no evidence", **kw)


async def test_observe_is_the_default_and_never_blocks(hub):
    await setup(hub)
    for _ in range(5):
        got = await run(hub, session="s1", task_id="T1")
        assert (got.blocked, got.mode) == (False, "observe") and "Would be blocked" in got.message
    assert await events(hub) == [("proof_done", AGENT, "would_block")] * 5
    assert await notices(hub) == []


async def test_off_records_nothing_and_so_does_the_flag(hub, monkeypatch):
    await setup(hub)
    await gates.set_mode(hub.db, "ayman", "proof_done", "off")
    assert not (await run(hub)).blocked
    await gates.set_mode(hub.db, "ayman", "proof_done", "enforce")
    monkeypatch.setattr(gates, "ON", False)
    assert not (await run(hub)).blocked
    assert await events(hub) == []


async def test_an_agent_s_own_mode_wins_and_inherit_removes_it(hub):
    await setup(hub)
    await gates.set_mode(hub.db, "ayman", "proof_done", "enforce")
    await gates.set_mode(hub.db, "ayman", "proof_done", "off", AGENT)
    assert await gates.mode_of(hub.db, "proof_done", AGENT) == "off"
    assert await gates.mode_of(hub.db, "proof_done", OTHER) == "enforce"
    assert await gates.mode_of(hub.db, "claims", AGENT) == "observe"
    await gates.set_mode(hub.db, "ayman", "proof_done", "inherit", AGENT)
    assert await gates.mode_of(hub.db, "proof_done", AGENT) == "enforce"
    for bad in (("nope", "off", ""), ("claims", "maybe", ""), ("claims", "off", "nobody")):
        with pytest.raises(gates.GateError):
            await gates.set_mode(hub.db, "ayman", *bad)


async def test_after_two_blocks_in_a_session_the_next_attempt_passes(hub):
    await setup(hub)
    await gates.set_mode(hub.db, "ayman", "proof_done", "enforce")
    got = [(await run(hub, session="s1")).blocked for _ in range(4)]
    assert got == [True, True, False, True]  # one attempt passes, then it blocks again
    assert (await run(hub, session="s2")).blocked  # a new session starts again
    assert (await run(hub, OTHER, session="s1")).blocked  # and so does another agent
    assert [e[2] for e in await events(hub)][:4] == ["blocked", "blocked", "escaped", "blocked"]
    on = [(await run(hub, session="s3", task_id="A")).blocked for _ in range(3)]
    assert on == [True, True, False]
    assert [(await run(hub, session="s3", task_id=t)).blocked for t in "BC"] == [
        True,
        True,
    ]  # per task


async def test_three_failed_rounds_on_one_task_tell_the_owner_once(hub):
    await setup(hub)
    await gates.set_mode(hub.db, "ayman", "proof_done", "enforce")
    for session in ("a", "b"):
        await run(hub, session=session, task_id="T9")
    assert await notices(hub) == []
    for session in ("c", "d"):
        await run(hub, session=session, task_id="T9")
    [note] = await notices(hub)
    assert AGENT in note["body"] and "T9" in note["body"]


async def test_the_digest_counts_what_the_gates_caught(hub):
    await setup(hub)
    assert "gates:" not in (await digest.build(hub.db))["text"]
    await run(hub, session="s1")
    await gates.set_mode(hub.db, "ayman", "claims", "enforce")
    await gates.check(hub.db, None, "claims", AGENT, "said tests pass", session="s1")
    text = (await digest.build(hub.db))["text"]
    assert "gates: claims 1 blocked; proof_done 1 would block" in text


async def test_only_the_owner_switches_gates(hub, monkeypatch):
    await setup(hub)
    token = await hub.make("worker")
    r = await hub.client.put("/v1/gates/claims", json={"mode": "off"}, headers=hub.h(token))
    assert r.status_code == 403
    r = await hub.client.put("/v1/gates/claims", json={"mode": "enforce"}, headers=hub.h(hub.admin))
    assert r.status_code == 200, r.text
    got = (await hub.client.get("/v1/gates", headers=hub.h(hub.admin))).json()["gates"]
    assert {g["gate"]: g["mode"] for g in got}["claims"] == "enforce"
    c = await login(hub)
    page = (await c.get("/dashboard/rules")).text
    assert 'data-qa="gates"' in page and 'data-qa-id="review_rerun"' in page
    form = {"gate": "claims", "mode": "off", "agent": AGENT}
    assert (await c.post("/dashboard/gates/mode", data=form)).status_code == 403  # no CSRF header
    r = await c.post("/dashboard/gates/mode", data=form, headers=HX)
    assert f"{AGENT}: off" in r.text
    assert await gates.mode_of(hub.db, "claims", AGENT) == "off"
    audits = await hub.db.fetchall("SELECT detail FROM audit_log WHERE action='gate.mode'")
    assert json.loads(audits[-1]["detail"])["agent"] == AGENT
    monkeypatch.setattr(gates, "ON", False)
    assert (await hub.client.get("/v1/gates", headers=hub.h(hub.admin))).status_code == 404
    assert 'data-qa="gates"' not in (await c.get("/dashboard/rules")).text
