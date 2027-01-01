"""RM-6 step 2, part 3: the supervisor closes a member to sleep and opens it again, on a tmux server of its own with a stand-in
claude: nothing restarts a sleeper, a reason opens the same conversation and rings it, two at a time, and a start that
fails twice is told once."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from hub_teams import identity, launcher, signin_restart, supervisor
from hub_teams.api import ApiError
from hub_teams.resources import control, refresh
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401


def windows(rig) -> list[str]:  # noqa: F811
    return sorted(rig.tmux.windows(f"team-{rig.slug}"))


def member(rig, agent):  # noqa: F811
    return rig.spec().member(agent)


def starts(rig, agent) -> list[str]:  # noqa: F811
    return rig.team_file(f"starts-{agent}.log").read_text().splitlines()


def look(rig) -> None:  # noqa: F811
    rig.now += supervisor.WAKE_POLL_S + 1
    rig.sup.wake_sleepers()


def up(rig) -> None:  # noqa: F811
    assert rig.provision().ok
    assert wait_for(lambda: rig.team_file(f"starts-{rig.eng}.log").exists())
    sid = member(rig, rig.eng).session_id
    (rig.projects / "p").mkdir(exist_ok=True)
    (rig.projects / "p" / f"{sid}.jsonl").write_text("{}\n")  # there is something to resume


@needs_tmux
def test_a_sleeper_is_closed_left_alone_and_opened_in_the_same_conversation(rig, monkeypatch):  # noqa: F811
    # launch.sh looks for the conversation under the home folder (it clears CLAUDE_CONFIG_DIR): one of this test's own
    monkeypatch.setenv("HOME", str(rig.tmp))
    up(rig)
    own = rig.tmp / ".claude" / "projects" / "p"
    own.mkdir(parents=True, exist_ok=True)
    (own / f"{member(rig, rig.eng).session_id}.jsonl").write_text("{}\n")
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng)) is True
    assert windows(rig) == ["lead-0"] and rig.hub.asleep == {rig.eng}
    for _ in range(4):  # no crash check takes it for dead, however long it lasts
        rig.now += 600
        rig.sup.tick()
        look(rig)
    assert windows(rig) == ["lead-0"]
    before, sid = len(starts(rig, rig.eng)), member(rig, rig.eng).session_id
    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    look(rig)
    assert windows(rig) == ["engineer-1", "lead-0"] and rig.hub.asleep == set()
    assert wait_for(lambda: len(starts(rig, rig.eng)) == before + 1)
    assert starts(rig, rig.eng)[-1] == "resume" and member(rig, rig.eng).session_id == sid
    assert wait_for(lambda: supervisor.DOORBELL_TEXT in rig.messages(rig.eng))
    assert not rig.reg.memory(rig.slug).get("asleep")


@needs_tmux
def test_paused_puts_nobody_to_sleep_and_wakes_all_the_same(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng)) is True
    control.set_pause(rig.reg.base, True, "Ayman")
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.lead)) is False
    assert windows(rig) == ["lead-0"]
    rig.hub.wakes = {rig.eng: "the sender said now"}
    look(rig)
    assert windows(rig) == ["engineer-1", "lead-0"]


@needs_tmux
def test_two_open_at_a_time_and_what_the_hub_did_not_hear_is_put_right(rig):  # noqa: F811
    up(rig)
    real, seen = rig.sup.open_sleepers, []
    rig.sup.open_sleepers = lambda due: seen.append([m.agent_id for _, m, _ in due])
    for agent in (rig.eng, rig.lead):
        assert rig.sup.sleep_member(rig.spec(), member(rig, agent))
    rig.hub.asleep.clear()  # its report got lost
    look(rig)
    assert rig.hub.asleep == {rig.eng, rig.lead}
    rig.hub.wakes = {rig.eng: "x", rig.lead: "x"}
    look(rig)
    assert len(seen[-1]) == supervisor.WAKE_AT_ONCE == 2
    rig.sup.open_sleepers = real
    rig.sup.stop_team(rig.spec())  # a stopped team has no sleepers
    assert rig.hub.asleep == set() and not rig.reg.memory(rig.slug).get("asleep")


@needs_tmux
def test_a_start_that_fails_twice_is_told_once_to_the_lead_and_to_ayman(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    # a patch of its own: undoing `monkeypatch` would also undo the fixture that gives this test its own tmux server
    broken = pytest.MonkeyPatch()
    broken.setattr(
        rig.launcher, "settle_member", lambda spec, m: False
    )  # the window opens, claude never gets to its prompt
    rig.hub.wakes = {rig.eng: "a task or review for it"}
    told = lambda: [to for to, _, data in rig.hub.dms if data.get("kind") == "team_wake_failed"]  # noqa: E731
    look(rig)
    assert told() == [] and rig.hub.asleep == {rig.eng}
    assert windows(rig) == ["lead-0"], "a start that did not come up leaves no window"
    look(rig)
    assert told() == [rig.lead, "ayman"]
    for _ in range(3):
        look(rig)
    assert len(told()) == 2, "told once, and not tried again before the wait is over"
    broken.undo()
    rig.now += supervisor.WAKE_RETRY_S
    look(rig)
    assert windows(rig) == ["engineer-1", "lead-0"] and rig.hub.asleep == set()


@needs_tmux
def test_stopped_by_hand_or_resumed_by_hand_it_sleeps_no_more(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    rig.sup.stop_member(rig.spec(), member(rig, rig.eng))
    assert rig.hub.asleep == set()
    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    look(rig)
    assert windows(rig) == ["lead-0"], "stopped by hand: no message opens it"
    assert rig.sup.resume_member(rig.spec(), member(rig, rig.eng))
    assert windows(rig) == ["engineer-1", "lead-0"]


@needs_tmux
def test_a_renewed_login_leaves_a_sleeper_closed(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    assert signin_restart._member(rig.sup, rig.spec(), "running", member(rig, rig.eng), "claude") is None  # fmt: skip
    assert windows(rig) == ["lead-0"] and rig.hub.asleep == {rig.eng}


@needs_tmux
def test_a_start_that_cannot_be_made_counts_only_after_a_while(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    busy = pytest.MonkeyPatch()
    busy.setattr(
        rig.launcher, "start_member", lambda spec, m: False
    )  # as when the Claude config is busy
    rig.hub.wakes = {rig.eng: "the sender said now"}
    told = lambda: [to for to, _, data in rig.hub.dms if data.get("kind") == "team_wake_failed"]  # noqa: E731
    for _ in range(5):
        look(rig)
    assert told() == [] and not rig.reg.memory(rig.slug).get("wake_failed"), (
        "seconds of it are no failed start"
    )
    for _ in range(3):  # it lasts: two failed starts, told once
        rig.now += supervisor.NOT_STARTED_S
        look(rig)
    assert told() == [rig.lead, "ayman"]
    busy.undo()
    rig.now += supervisor.WAKE_RETRY_S
    look(rig)
    assert windows(rig) == ["engineer-1", "lead-0"] and not rig.reg.memory(rig.slug).get(
        "wake_waiting"
    )


@needs_tmux
def test_it_opens_in_the_conversation_it_had_last_not_the_specs(rig, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HOME", str(rig.tmp))
    up(rig)
    own = rig.tmp / ".claude" / "projects" / "p"
    own.mkdir(parents=True, exist_ok=True)
    later = "11111111-2222-4333-8444-555555555555"  # what a /clear left behind
    for folder in (own, rig.projects / "p"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{later}.jsonl").write_text("{}\n")
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    identity.write_record(
        launcher.member_dir(rig.spec(), member(rig, rig.eng)), later, "hook", rig.now
    )
    asked = []
    real = rig.launcher.start_member
    monkeypatch.setattr(
        rig.launcher, "start_member", lambda spec, m: asked.append(m.session_id) or real(spec, m)
    )
    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    look(rig)
    assert asked == [later] and later != member(rig, rig.eng).session_id
    assert windows(rig) == ["engineer-1", "lead-0"] and rig.hub.asleep == set()


@needs_tmux
@pytest.mark.parametrize("hub_told", [False, True])
def test_one_that_runs_though_marked_asleep_is_awake_on_both_sides_and_not_started(rig, hub_told):  # noqa: F811
    up(rig)  # as a supervisor leaves it that ended between the mark and the close
    mem = rig.reg.memory(rig.slug)
    mem.setdefault("asleep", {})[rig.eng] = rig.now
    rig.reg.save_memory(rig.slug, mem)
    if hub_told:
        rig.hub.asleep = {rig.eng}  # the fake has the list only once something is reported
    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    pane, before = rig.tmux.pane_id(f"team-{rig.slug}", "engineer-1"), starts(rig, rig.eng)
    look(rig)
    assert rig.hub.asleep == set() and not rig.reg.memory(rig.slug).get("asleep")
    assert (
        rig.tmux.pane_id(f"team-{rig.slug}", "engineer-1") == pane
        and starts(rig, rig.eng) == before
    )


@needs_tmux
def test_a_report_the_hub_missed_is_repeated_and_the_waiting_message_opens_it(rig):  # noqa: F811
    up(rig)
    real, lost = rig.hub.set_asleep, []

    def once(*a):
        if lost:
            return real(*a)
        lost.append(a)
        raise ApiError(503, "unavailable", "the hub is busy")

    rig.hub.set_asleep = once
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    assert lost and not getattr(rig.hub, "asleep", set())
    rig.hub.wakes = {rig.eng: "a message from Ayman"}  # it arrives before the hub knows
    look(rig)
    assert rig.hub.asleep == {rig.eng} and windows(rig) == ["lead-0"]
    look(rig)
    assert windows(rig) == ["engineer-1", "lead-0"] and rig.hub.asleep == set()


def still(rig, seconds: float = 600) -> None:  # noqa: F811
    """The engineer's conversation last said something this long ago."""
    at = datetime.fromtimestamp(rig.now - seconds, UTC).isoformat().replace("+00:00", "Z")
    (rig.projects / "p" / f"{member(rig, rig.eng).session_id}.jsonl").write_text(
        json.dumps({"type": "assistant", "timestamp": at, "message": {"content": []}}) + "\n"
    )


def command(rig, status: str = "running") -> str:  # noqa: F811
    return rig.sup._sleep_on_command(rig.spec(), member(rig, rig.eng), status)


@needs_tmux
def test_on_command_it_is_closed_when_nothing_holds_it_and_the_run_says_so(rig):  # noqa: F811
    up(rig)
    still(rig)
    run = {"run": {"options": {"member": rig.eng}}}
    assert wait_for(lambda: not rig.sup._holds(rig.spec(), member(rig, rig.eng))), rig.sup._holds(rig.spec(), member(rig, rig.eng))  # fmt: skip
    rig.sup._member_action("r1", rig.spec(), "member_sleep", run)
    assert rig.hub.finished[-1] == ("r1", "succeeded", "running", "")
    assert windows(rig) == ["lead-0"] and rig.hub.asleep == {rig.eng}
    rig.sup._member_action("r2", rig.spec(), "member_sleep", run)
    assert rig.hub.finished[-1][1] == "failed" and "asleep already" in rig.hub.finished[-1][3]


@needs_tmux
def test_on_command_every_reason_of_the_hub_and_of_this_machine_refuses(rig, monkeypatch):  # noqa: F811
    up(rig)
    still(rig)
    assert wait_for(lambda: not rig.sup._holds(rig.spec(), member(rig, rig.eng)))

    def refused(words: str, status: str = "running") -> None:
        said = command(rig, status)
        assert said.startswith("not put to sleep: ") and words in said, (words, said)
        assert windows(rig) == ["engineer-1", "lead-0"] and not rig.reg.memory(rig.slug).get("asleep")  # fmt: skip

    refused("the team is paused", "paused")
    refused("the team is stopped", "stopped")
    rig.hub.against_sleep = ["it has an unread message", "it is working on a card"]
    refused("it has an unread message; it is working on a card")
    rig.hub.against_sleep = []
    rig.hub.fail["sleep_reasons"] = 1
    refused("the hub could not be asked")
    control.set_pause(rig.reg.base, True, "Ayman")
    refused("the resource manager is paused")
    control.set_pause(rig.reg.base, False, "Ayman")
    with (
        monkeypatch.context() as patch
    ):  # a context of its own: `monkeypatch.undo` would give up the test's tmux server
        patch.setattr(refresh, "releasing", lambda folder: True)
        refused("a deploy is at work")
        patch.setattr(refresh, "releasing", lambda folder: False)
        patch.setattr(refresh, "queued_jobs", lambda folder: {rig.eng})
        refused("it has a job queued or running")
    still(rig, 30)
    refused("its conversation moved in the last 2 minutes")
    still(rig)
    assert command(rig) == "" and windows(rig) == ["lead-0"]


def rings(rig) -> int:  # noqa: F811
    return rig.messages(rig.eng).count(supervisor.DOORBELL_TEXT)


def owed(rig) -> list[str]:  # noqa: F811
    return sorted(rig.reg.memory(rig.slug).get("ring_owed", {}))


@needs_tmux
def test_a_supervisor_that_dies_while_the_window_starts_leaves_its_ring_to_the_next(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))

    def dies(spec, m):
        raise RuntimeError("the supervisor is gone")

    gone = pytest.MonkeyPatch()
    gone.setattr(rig.launcher, "settle_member", dies)
    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    with pytest.raises(RuntimeError):
        look(rig)
    gone.undo()
    assert owed(rig) == [rig.eng] and rings(rig) == 0
    assert wait_for(lambda: rig.launcher.member_alive(rig.spec(), member(rig, rig.eng)))
    rig.hub.wakes = {}  # the next one knows only what is written down

    def rung() -> bool:
        look(rig)
        return not owed(rig)

    assert wait_for(rung) and rig.hub.asleep == set()
    assert wait_for(lambda: rings(rig) == 1)


@needs_tmux
def test_a_hub_that_is_away_when_it_opens_is_rung_again_once_it_answers(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    real = rig.hub.set_asleep

    def away(*a):
        raise ConnectionError("the hub is restarting")  # not an ApiError: nothing answered at all

    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    rig.hub.set_asleep = away
    look(rig)
    assert windows(rig) == ["engineer-1", "lead-0"] and owed(rig) == [rig.eng]
    assert wait_for(lambda: rings(rig) == 1), "rung all the same"
    rig.hub.set_asleep = real

    def settled() -> bool:
        look(rig)
        return not owed(rig) and rig.hub.asleep == set()

    assert wait_for(settled)
    assert wait_for(lambda: rings(rig) == 2)
    look(rig)
    assert rings(rig) == 2, "not again"


@needs_tmux
def test_a_ring_that_did_not_go_stays_owed_and_not_for_ever(rig):  # noqa: F811
    up(rig)
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    busy = pytest.MonkeyPatch()
    busy.setattr(rig.sup, "_ring_one", lambda spec, m: "skipped:busy")
    rig.hub.wakes = {rig.eng: "a message from Ayman"}
    look(rig)
    look(rig)
    assert owed(rig) == [rig.eng]
    rig.now += supervisor.RING_OWED_S
    look(rig)
    assert owed(rig) == [], "the hub's own rings and the alarm have it from here"
    assert rig.sup.sleep_member(rig.spec(), member(rig, rig.eng))
    assert owed(rig) == []
    busy.undo()
