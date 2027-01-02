"""RM-3 switched on: a grown, quiet member is started again in its conversation, and everything that must stop it does. On a tmux
server of its own with a stand-in claude."""

from __future__ import annotations

import json
import os

import pytest

from hub_teams import supervisor
from hub_teams.resources import control, refresh, renew
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401
from tests.hub_teams.test_member_restart import free, session_running
from tests.hub_teams.test_sleep_wake import member, starts, still, up

LEADS = ("lead", "agent-hub-2-lead-1")


def switch(base, team="", lead="") -> None:
    for who in LEADS:
        assert control.switch(base, "refresh", who, True)[0]
    if team:
        assert control.join(base, "refresh", team, lead, lead, True)[0]


def plan(rig, ago: float = 700) -> None:  # noqa: F811
    path = rig.spec().team_dir / f"RESUME_PLAN-{rig.eng}.md"
    path.write_text("next step\n")
    os.utime(path, (rig.now - ago, rig.now - ago))


@pytest.fixture
def grown(rig, monkeypatch):  # noqa: F811
    """A running team whose engineer holds too much and has nothing against a new start, switched on and joined."""
    monkeypatch.setenv("HOME", str(rig.tmp))  # launch.sh looks for the conversation there
    monkeypatch.setattr(refresh, "SESSION_BYTES", 1)
    up(rig)
    own = rig.tmp / ".claude" / "projects" / "p"
    own.mkdir(parents=True, exist_ok=True)
    (own / f"{member(rig, rig.eng).session_id}.jsonl").write_text("{}\n")
    still(rig, 1000)
    plan(rig, 1100)
    assert free(rig)
    switch(rig.reg.base, rig.slug, rig.lead)
    rig.before = len(starts(rig, rig.eng))
    return rig


def ticks(rig, n: int = 1, step: float = 61) -> None:  # noqa: F811
    for _ in range(n):
        rig.now += step
        rig.sup.tick()


def events(rig, name: str) -> list[dict]:  # noqa: F811
    return [k for e, k in rig.events if e == name]


def did(rig) -> list[dict]:  # noqa: F811
    path = rig.reg.base / "did.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


@needs_tmux
def test_it_comes_back_in_its_conversation_and_what_it_freed_is_written(grown):
    sid, lead_starts = member(grown, grown.eng).session_id, len(starts(grown, grown.lead))
    ticks(grown)
    assert wait_for(lambda: len(starts(grown, grown.eng)) == grown.before + 1)
    assert starts(grown, grown.eng)[-1] == "resume" and wait_for(lambda: session_running(grown) == sid)  # fmt: skip
    assert not grown.reg.memory(grown.slug).get("restart_asked")
    assert did(grown) == []  # not said before it was seen
    ticks(grown, 3)
    line = did(grown)[0]
    assert line["practice"] is False and "same conversation" in line["what"] and grown.eng in line["what"]  # fmt: skip
    still(grown, 1000)
    ticks(grown, 30, 600)  # once a day, and the lead never
    assert len(starts(grown, grown.eng)) == grown.before + 1
    assert len(starts(grown, grown.lead)) == lead_starts


@needs_tmux
@pytest.mark.parametrize(
    "stop",
    ["one lead", "not joined", "another lead joined", "paused", "release", "hub says", "hub away", "old plan", "no plan", "typed",
     "job", "talk", "ring owed", "small"],
)  # fmt: skip
def test_each_thing_that_must_stop_it_does(grown, monkeypatch, stop):
    base = grown.reg.base
    if stop == "one lead":
        control.switch(base, "refresh", LEADS[0], False)
        control.switch(base, "refresh", LEADS[1], True)
    elif stop == "not joined":
        control.join(base, "refresh", grown.slug, grown.lead, grown.lead, False)
    elif stop == "another lead joined":
        control.join(base, "refresh", grown.slug, "someone-else", "someone-else", True)
    elif stop == "paused":
        control.set_pause(base, True, "Ayman")
    elif stop == "release":
        monkeypatch.setattr(refresh, "releasing", lambda folder: True)
    elif stop == "hub says":
        grown.hub.against_sleep = ["it has an unread message"]
    elif stop == "hub away":

        def away(host, agent):
            raise supervisor.ApiError(503, "away")

        grown.hub.sleep_reasons = away
    elif stop == "old plan":
        plan(grown, 1000 + renew.HANDOFF_S + 60)
    elif stop == "no plan":
        (grown.spec().team_dir / f"RESUME_PLAN-{grown.eng}.md").unlink()
    elif stop == "typed":
        for key in "half":
            grown.tmux.key(f"team-{grown.slug}", "engineer-1", key)
        assert wait_for(lambda: grown.sup._holds(grown.spec(), member(grown, grown.eng)))
    elif stop == "job":
        monkeypatch.setattr(refresh, "queued_jobs", lambda folder: {grown.eng})
    elif stop == "talk":
        still(grown, 800)
        plan(grown, 801)
    elif stop == "ring owed":
        grown.sup._ring_owed = lambda members: None
        grown.sup._owe_ring(grown.spec(), grown.eng)
    elif stop == "small":
        monkeypatch.setattr(refresh, "SESSION_BYTES", 1 << 50)
    grown.sup.tick()
    grown.now += 61
    if stop == "talk":  # 800 s ago is not yet 15 minutes
        still(grown, 860)
    grown.sup.tick()
    assert len(starts(grown, grown.eng)) == grown.before, stop
    assert not grown.reg.memory(grown.slug).get("restart_asked") and not (base / renew.STATE).exists()  # fmt: skip


@needs_tmux
def test_one_that_begins_to_work_in_that_moment_is_left_and_keeps_its_turn(grown):
    grown.sup._may_restart = lambda *a: False
    ticks(grown)
    assert len(starts(grown, grown.eng)) == grown.before
    assert not grown.reg.memory(grown.slug).get("restart_asked")
    assert events(grown, "refresh_put_off") and renew.load(grown.reg.base)["members"] == {}


def away(*_a: object, **_kw: object) -> None:
    raise ConnectionError("the hub is away")


@needs_tmux
def test_one_that_does_not_come_back_takes_its_team_off_the_list(grown):
    base, now = grown.reg.base, grown.now
    renew.taken(base, grown.eng, grown.slug, 500 << 20, "a-session-it-is-not-in", now)
    ticks(grown, 1, renew.SEEN_S + 1)
    assert renew.load(base)["open"] and control.joined(base, "refresh")  # it may still be starting
    say, grown.hub.send_dm = grown.hub.send_dm, away
    ticks(grown, 1, renew.GONE_S)
    assert (
        control.joined(base, "refresh") == {} and renew.load(base)["open"]
    )  # off at once; the lead is told when the hub is back
    grown.hub.send_dm = say
    ticks(grown, 1)
    assert renew.load(base)["open"] is None and did(grown)[-1]["what"].startswith(f"{grown.eng} did not come back")  # fmt: skip
    assert [to for to, _, data in grown.hub.dms if data.get("kind") == "team_refresh_failed"] == [grown.lead]  # fmt: skip
    ticks(grown, 4, 900)
    assert len(starts(grown, grown.eng)) == grown.before


def test_who_is_never_taken():
    assert renew.may_ever("a-engineer-1", "a-lead-1")
    assert not any(renew.may_ever(x, "a-lead-1") for x in ("a-lead-1", "jarvis-orch", "librarian"))


def test_a_record_that_cannot_be_read_takes_nobody(tmp_path):
    assert renew.load(tmp_path)["last"] == 0
    (tmp_path / renew.STATE).write_text("{cut")
    assert renew.load(tmp_path)["last"] == float("inf")


def test_a_team_joins_by_its_own_lead_only_and_an_agent_hub_lead_may_end_it(tmp_path):
    def join(who, on=True, kind="refresh"):
        return control.join(tmp_path, kind, "blue", "blue-lead-1", who, on)[0]

    assert (
        not join("lead") and not join("blue-engineer-1") and not join("blue-lead-1", kind="caches")
    )
    assert join("blue-lead-1")
    assert not control.on_for(tmp_path, "refresh", "blue", "blue-lead-1")  # the two leads did not
    switch(tmp_path)
    assert control.on_for(tmp_path, "refresh", "blue", "blue-lead-1")
    assert not control.on_for(tmp_path, "refresh", "red", "red-lead-1")
    assert not control.on_for(tmp_path, "refresh", "blue", "blue-lead-2")  # a new lead joins anew
    assert control.switches(tmp_path)["refresh"]["teams"] == {"blue": "blue-lead-1"}
    control.switch(tmp_path, "refresh", "lead", False)
    assert control.joined(tmp_path, "refresh")  # the team's yes is its own
    assert not join("red-lead-1", False) and join("lead", False)
    assert control.joined(tmp_path, "refresh") == {}
