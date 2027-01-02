"""MEMBER-RESTART: a lead's restart of one member is queued, and done at the first moment nothing is lost by it, in the same
session. On a tmux server of its own with a stand-in claude."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

from hub_teams import identity, launcher
from hub_teams.resources import refresh
from hub_teams.supervisor import RESTART_HELD_TELL_S
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401
from tests.hub_teams.test_sleep_wake import member, starts, still, up, windows

RUN = "member_restart"


def ask(rig, agent=None, run_id: str = "r1") -> tuple[str, str]:  # noqa: F811
    """The run as the hub hands it over; (result, error)."""
    options = {"run": {"options": {"member": agent or rig.eng}}}
    rig.sup._member_action(run_id, rig.spec(), RUN, options)
    _, result, _, error = rig.hub.finished[-1]
    return result, error


def queued(rig) -> list[str]:  # noqa: F811
    return rig.reg.memory(rig.slug).get("restart_asked", [])


def ticks(rig, n: int = 1) -> None:  # noqa: F811
    for _ in range(n):
        rig.now += 20
        rig.sup.tick()


def free(rig) -> bool:  # noqa: F811
    return wait_for(lambda: not rig.sup._holds(rig.spec(), member(rig, rig.eng)))


def session_running(rig) -> str:  # noqa: F811
    proc = rig.sup._proc(rig.spec(), member(rig, rig.eng), rig.sup.procs())
    return "" if proc is None else identity.session_of(proc.command)


def restarted(rig) -> int:  # noqa: F811
    return sum(1 for e, _ in rig.events if e == "asked_restart")


@needs_tmux
def test_it_starts_again_with_new_settings_in_the_session_it_is_in(rig, monkeypatch):  # noqa: F811
    # launch.sh looks for the conversation under the home folder (it clears CLAUDE_CONFIG_DIR): one of this test's own
    monkeypatch.setenv("HOME", str(rig.tmp))
    up(rig)
    own = rig.tmp / ".claude" / "projects" / "p"
    own.mkdir(parents=True, exist_ok=True)
    (own / f"{member(rig, rig.eng).session_id}.jsonl").write_text("{}\n")
    still(rig)
    assert free(rig)
    settings = launcher.member_dir(rig.spec(), member(rig, rig.eng)) / "settings.json"
    settings.write_text("{}")  # what an older launcher would have left
    before, sid = len(starts(rig, rig.eng)), member(rig, rig.eng).session_id
    assert ask(rig) == ("succeeded", "") and queued(rig) == [rig.eng]
    assert len(starts(rig, rig.eng)) == before  # queued, not done by the run itself
    ticks(rig)
    assert wait_for(lambda: len(starts(rig, rig.eng)) == before + 1)
    assert starts(rig, rig.eng)[-1] == "resume" and wait_for(lambda: session_running(rig) == sid)
    assert "SessionStart" in settings.read_text()
    assert queued(rig) == [] and restarted(rig) == 1
    assert rig.reg.memory(rig.slug)["restarted"][rig.eng] > 0  # what `hub-card restart` reads
    ticks(rig, 3)
    assert len(starts(rig, rig.eng)) == before + 1  # once


@needs_tmux
def test_it_waits_while_anything_would_be_lost(rig, monkeypatch):  # noqa: F811
    up(rig)
    still(rig)
    assert free(rig)
    before = len(starts(rig, rig.eng))
    assert ask(rig) == ("succeeded", "")

    def held() -> None:
        ticks(rig, 2)
        assert len(starts(rig, rig.eng)) == before and queued(rig) == [rig.eng]

    still(rig, 30)  # its conversation moved just now
    held()
    still(rig)
    with monkeypatch.context() as patch:  # a job of its own would be cut off
        patch.setattr(refresh, "queued_jobs", lambda folder: {rig.eng})
        held()
    rig.busy(rig.eng)
    assert wait_for(lambda: rig.sup._holds(rig.spec(), member(rig, rig.eng)))
    held()
    rig.busy(rig.eng, False)
    assert free(rig)
    for key in "half":  # typed and not sent: a restart would lose it
        rig.tmux.key(f"team-{rig.slug}", "engineer-1", key)
    assert wait_for(lambda: rig.sup._holds(rig.spec(), member(rig, rig.eng)))
    held()
    rig.tmux.key(f"team-{rig.slug}", "engineer-1", "Enter")  # sent: nothing is left in the box
    assert free(rig)
    ticks(rig)
    assert wait_for(lambda: len(starts(rig, rig.eng)) == before + 1) and queued(rig) == []


@needs_tmux
def test_after_a_clear_it_is_the_new_session_that_is_resumed(rig):  # noqa: F811
    up(rig)
    new = "22222222-2222-4222-8222-222222222222"
    (rig.projects / "p" / f"{new}.jsonl").write_text(
        (rig.projects / "p" / f"{member(rig, rig.eng).session_id}.jsonl").read_text()
    )
    identity.write_record(
        launcher.member_dir(rig.spec(), member(rig, rig.eng)), new, "hook", rig.now
    )
    sent = []
    real = rig.launcher.start_member
    rig.launcher.start_member = lambda s, m: sent.append(m.session_id) or real(s, m)  # type: ignore[method-assign]
    rig.sup._held_now = lambda spec, m, quiet_s=0: []  # type: ignore[method-assign]
    assert ask(rig) == ("succeeded", "")
    ticks(rig)
    assert sent == [new]


@needs_tmux
def test_one_that_died_while_queued_is_started_once(rig):  # noqa: F811
    up(rig)
    rig.sup._held_now = lambda spec, m, quiet_s=0: [("job", "held")]  # type: ignore[method-assign]
    assert ask(rig) == ("succeeded", "")
    before = len(starts(rig, rig.eng))
    rig.tmux.kill_window(f"team-{rig.slug}", "engineer-1")
    ticks(rig, 4)
    assert wait_for(lambda: len(starts(rig, rig.eng)) == before + 1)  # the crash restart
    assert queued(rig) == [] and restarted(rig) == 0
    rig.sup._held_now = lambda spec, m, quiet_s=0: []  # type: ignore[method-assign]
    ticks(rig, 3)
    assert len(starts(rig, rig.eng)) == before + 1


@needs_tmux
def test_who_is_never_restarted(rig):  # noqa: F811
    up(rig)

    def refused(words: str, agent=None) -> None:
        result, error = ask(rig, agent)
        assert result == "failed" and words in error, (words, error)
        assert queued(rig) == []

    refused("the lead is not restarted", rig.lead)
    refused("not in this team", "somebody-else")
    for key, words in (("asleep", "asleep"), ("stopped_members", "stopped")):
        mem = rig.reg.memory(rig.slug)
        mem[key] = {rig.eng: rig.now} if key == "asleep" else [rig.eng]
        rig.reg.save_memory(rig.slug, mem)
        refused(words)
        mem.pop(key)
        rig.reg.save_memory(rig.slug, mem)
    rig.reg.set_status(rig.slug, "paused")
    refused("the team is paused")
    rig.reg.set_status(rig.slug, "running")
    adopted = replace(rig.spec(), mode="adopted")
    said = rig.sup._restart_on_command(adopted, member(rig, rig.eng), "running")
    assert "adopted" in said and queued(rig) == []
    assert windows(rig) == ["engineer-1", "lead-0"]


@needs_tmux
def test_a_model_change_does_not_wait_for_quiet_but_does_not_cut_off_a_timer(rig):  # noqa: F811
    up(rig)
    path = rig.projects / "p" / f"{member(rig, rig.eng).session_id}.jsonl"

    def said(*content: dict) -> None:
        """The conversation's last word, 10 seconds ago."""
        at = datetime.fromtimestamp(rig.now - 10, UTC).isoformat().replace("+00:00", "Z")
        row = {"type": "assistant", "timestamp": at, "message": {"content": list(content)}}
        path.write_text(json.dumps(row) + "\n")

    said({"type": "tool_use", "name": "CronCreate", "input": {"cron": "0 * * * *"}})
    mem = rig.reg.memory(rig.slug)
    mem["restart_at_idle"] = [rig.eng]  # as a model change leaves it
    rig.reg.save_memory(rig.slug, mem)
    before = len(starts(rig, rig.eng))
    ticks(rig, 3)
    assert len(starts(rig, rig.eng)) == before
    assert rig.reg.memory(rig.slug)["restart_at_idle"] == [rig.eng]
    said()  # no timer, and still only 10 seconds ago
    assert wait_for(lambda: ticks(rig) or rig.reg.memory(rig.slug)["restart_at_idle"] == [])
    assert wait_for(lambda: len(starts(rig, rig.eng)) == before + 1)


def held_words(rig) -> list[tuple[str, str]]:  # noqa: F811
    return [(to, text) for to, text, data in rig.hub.dms if data.get("kind") == "team_restart_held"]


@needs_tmux
def test_a_restart_held_for_hours_is_told_to_the_lead_once(rig):  # noqa: F811
    up(rig)
    rig.sup._held_now = lambda spec, m, quiet_s=0: [("job", "it has a job queued or running")]  # type: ignore[method-assign]
    assert ask(rig) == ("succeeded", "")
    ticks(rig, 2)
    assert held_words(rig) == []
    rig.now += RESTART_HELD_TELL_S
    rig.hub.fail = {"send_dm": 1000}  # the hub is away: said when it is back
    ticks(rig)
    rig.hub.fail = {}
    ticks(rig, 3)
    ((to, text),) = held_words(rig)
    assert to == rig.spec().lead.agent_id
    assert f"{rig.eng} has waited 2 h: it has a job queued or running." in text
    assert queued(rig) == [rig.eng]  # told, not forced
    assert ask(rig, run_id="r2") == ("succeeded", "")  # asked again: the clock starts again
    ticks(rig, 2)
    assert len(held_words(rig)) == 1
