# ruff: noqa: F811
"""The host's record of a team and the hub's must not stay apart: the CPU budget paused the adopted first team on 29 December and
nothing ever resumed it, so for days the host did nothing for it that it does only for a running team."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from hub_teams import supervisor
from hub_teams.registry import Registry
from hub_teams.spec import parse_spec
from tests.hub_teams.test_adopted import Rig, rig  # noqa: F401
from tests.hub_teams.test_budget import base


def test_an_adopted_team_the_host_once_paused_is_running_again_at_the_next_pass(rig: Rig):
    assert rig.run().ok
    [slug] = rig.reg.slugs()
    loaded = rig.reg.load(slug)
    assert loaded
    spec = loaded[0]
    assert spec.adopted
    rig.sup.pause_team(spec, "CPU budget: 6.8 cores for 7+ min (share 3.3 of 12)", rig.now + 1800)
    assert rig.reg.status(slug) == "paused" and (spec.team_dir / "PAUSE").exists()
    rig.now += 3 * 86400
    rig.tmux.mutations.clear()
    rig.sup.tick()
    assert rig.reg.status(slug) == "running"
    assert not (spec.team_dir / "PAUSE").exists() and "paused" not in rig.reg.memory(slug)
    assert not [m for m in rig.tmux.mutations if m[0] == "type" and "pause" in str(m).lower()]


def test_a_pause_file_that_is_not_the_hosts_own_stays(rig: Rig):
    assert rig.run().ok
    [slug] = rig.reg.slugs()
    loaded = rig.reg.load(slug)
    assert loaded
    spec = loaded[0]
    (spec.team_dir / "PAUSE").write_text(json.dumps({"reason": "a person's own"}))
    rig.reg.set_status(slug, "paused")
    rig.sup.tick()
    assert rig.reg.status(slug) == "running" and (spec.team_dir / "PAUSE").exists()


class Hub:
    def __init__(self) -> None:
        self.status, self.sent = "running", []

    def team_status(self, team_id: str) -> str:
        return self.status

    def send_dm(self, to: str, text: str, data: Any = None) -> None:
        self.sent.append((to, text, data))


def _sup(tmp_path):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    reg = Registry(tmp_path / "state", roots=(tmp_path,))
    reg.save(spec, "running")
    sup: Any = supervisor.TeamSupervisor.__new__(supervisor.TeamSupervisor)
    sup.reg, sup.host, sup.api, sup.logs = reg, "mini", Hub(), []
    sup._log = lambda e, kw: sup.logs.append((e, kw))
    sup._record_asked, sup._record_differs = {}, {}
    return spec, sup


def passes(sup, spec, start: float, end: float) -> None:
    for at in range(int(start), int(end), 30):
        sup.check_record(spec, float(at))


def test_a_difference_of_ten_minutes_is_said_once_and_nothing_is_resumed(tmp_path):
    spec, sup = _sup(tmp_path)
    sup.reg.set_status(
        spec.slug, "paused"
    )  # the hub says running; no pause of the host's own with an end
    passes(sup, spec, 0, 590)
    assert sup.api.sent == []
    passes(sup, spec, 590, 3600)
    [(to, text, data)] = sup.api.sent
    assert to == spec.lead.agent_id and "as paused, the hub as running" in text
    assert data["kind"] == "team_record_differs" and sup.reg.status(spec.slug) == "paused"


@pytest.mark.parametrize(
    "why", ["the same", "a timed pause of the host's own", "a state not compared", "the hub away"]
)
def test_what_is_no_difference_is_not_said(tmp_path, why):
    spec, sup = _sup(tmp_path)
    if why == "a timed pause of the host's own":
        sup.reg.set_status(spec.slug, "paused")
        sup.reg.save_memory(spec.slug, {"paused": {"reason": "5h window", "resume_at": 10_000}})
    if why == "a state not compared":
        sup.api.status = "down"
    if why == "the hub away":
        sup.reg.set_status(spec.slug, "stopped")

        def away(team_id: str) -> str:
            raise ConnectionError("no hub")

        sup.api.team_status = away
    passes(sup, spec, 0, 3600)
    assert sup.api.sent == []


def test_a_difference_that_ends_and_comes_back_is_counted_anew(tmp_path):
    spec, sup = _sup(tmp_path)
    sup.api.status = "stopped"
    passes(sup, spec, 0, 400)
    sup.api.status = "running"
    passes(sup, spec, 400, 600)
    sup.api.status = "stopped"
    passes(sup, spec, 600, 1100)
    assert sup.api.sent == []
    passes(sup, spec, 1100, 1500)
    assert len(sup.api.sent) == 1


@pytest.mark.parametrize(("mode", "said"), [("managed", 1), ("adopted", 0)])
def test_a_pause_by_the_lead_of_an_adopted_team_is_on_the_hub_only(tmp_path, mode, said):
    spec, sup = _sup(tmp_path)
    spec = replace(spec, mode=mode, session="agent-infra")
    sup.api.status = "paused"
    passes(sup, spec, 0, 3600)
    assert len(sup.api.sent) == said


def test_the_budget_never_pauses_an_adopted_team(tmp_path, monkeypatch):
    from hub_teams import budget, guard
    from tests.hub_teams import test_budget

    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    agent = spec.members[0].agent_id
    procs = [
        guard.Proc(100, 1, 100, 9999, "/usr/local/bin/claude --resume x"),
        guard.Proc(101, 100, 101, 9999, "/bin/zsh -c run"),
    ]
    cpu = {101: 9.0}
    _, sup = test_budget._sup(tmp_path, procs, cpu, tags={100: agent})
    sup.reg.save(replace(spec, mode="adopted", session="agent-infra"), "running")
    loaded = sup.reg.load(spec.slug)
    assert (
        loaded and loaded[0].adopted
    )  # else the budget looks at no team, and "not paused" says nothing
    monkeypatch.setattr(guard, "read_procs", lambda: procs)
    monkeypatch.setattr(budget, "read_cpu", lambda: cpu)
    monkeypatch.setattr(budget, "renice", lambda pids, value=19: pids)
    monkeypatch.setenv("HUB_TEAM_CORES", "3")
    for at in (1000.0, 1100.0, 1200.0, 1300.0, 1400.0, 1500.0):
        test_budget.now[0] = at
        sup.guard_cycle()
    assert sup.paused == [] and any(e == "team_over_share" for e, _ in sup.logs)
