"""RUNAWAY-GUARD B + C: a team is held to its share of the cores (slow it, then pause it), and a sustained overload is named."""

import os
from typing import Any

from hub_teams import budget, guard
from hub_teams.registry import Registry
from hub_teams.spec import parse_spec
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.test_spec_charter import base


def test_a_teams_share_is_the_cores_minus_the_reserve_split_over_the_running_teams():
    assert budget.team_share(12, 1) == 10 and budget.team_share(12, 2) == 5
    assert budget.team_share(2, 3) == 1  # never below one core
    assert budget.team_share(12, 2, override=3) == 3


def test_slowed_after_three_minutes_over_paused_after_seven_and_forgiven_the_moment_it_is_under():
    b = budget.Budget()
    assert b.step(0, {"ulm": 11.0}, 10.0) == []  # just started being over
    assert b.step(100, {"ulm": 11.0}, 10.0) == []
    assert b.step(190, {"ulm": 11.0}, 10.0) == [("ulm", "renice")]
    assert b.step(300, {"ulm": 11.0}, 10.0) == []  # slowed once, not again and again
    assert b.step(430, {"ulm": 11.0}, 10.0) == [("ulm", "pause")]
    assert b.step(500, {"ulm": 11.0}, 10.0) == []  # paused once
    assert b.step(510, {"ulm": 2.0}, 10.0) == []  # under: everything is forgotten
    assert b.step(520, {"ulm": 11.0}, 10.0) == [] and b.step(710, {"ulm": 11.0}, 10.0) == [
        ("ulm", "renice")
    ]


def test_a_team_under_its_share_is_never_touched_and_each_team_is_judged_alone():
    b = budget.Budget()
    for t in range(0, 1000, 50):
        assert b.step(t, {"quiet": 3.0, "loud": 3.0}, 10.0) == []
    acts = []
    for t in range(0, 500, 50):
        acts += b.step(t, {"quiet": 3.0, "loud": 12.0}, 10.0)
    assert {t for t, _ in acts} == {"loud"}


def test_load_must_stay_above_twice_the_cores_for_five_minutes_and_a_dip_resets_it():
    w = budget.LoadWatch()
    assert not w.observe(0, 30.0, 12) and not w.observe(200, 30.0, 12)
    assert w.observe(301, 147.0, 12)
    assert not w.observe(310, 5.0, 12)  # a dip
    assert (
        not w.observe(320, 30.0, 12) and not w.observe(600, 30.0, 12) and w.observe(621, 30.0, 12)
    )


def test_the_alert_names_the_busiest_processes_with_their_owner():
    t = budget.alert_text(
        147.2,
        12,
        5,
        [
            {"owner": "ulm/ulm-engineer-1", "name": "zsh: -c while :", "pct": 100},
            {"owner": "", "name": "mds", "pct": 40},
        ],
    )
    assert "Load 147 on 12 cores for 5+ min" in t and "ulm/ulm-engineer-1" in t and "zsh: -c while :" in t and "mds (not a team's) 40%" in t  # fmt: skip


def test_renice_lowers_the_priority_of_a_real_process_and_skips_one_that_is_gone():
    import subprocess

    p = subprocess.Popen(["sleep", "30"])
    try:
        assert budget.renice([p.pid, 2**22 - 7]) == [p.pid]
        # 19 is the target; a run that is itself niced (agent-job adds 10 to a niced session) starts the child at 20, lower still
        assert os.getpriority(os.PRIO_PROCESS, p.pid) >= 19
    finally:
        p.kill()


# ---------------------------------------------------------------- the supervisor wires it: only owned processes, only running teams
def _sup(tmp_path, procs, cpu, tags=None):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    reg = Registry(tmp_path / "state", roots=(tmp_path,))
    reg.save(spec, "running")
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)
    sup.reg, sup.host, sup.clock = reg, "mini", lambda: now[0]
    sup.logs = []
    sup._log = lambda e, kw: sup.logs.append((e, kw))
    sup.reaper = guard.Reaper(
        lambda: procs, lambda: tags or {}, lambda *_: None, lambda e, **kw: sup.logs.append((e, kw))
    )
    sup.budget, sup.loadwatch, sup.alert = budget.Budget(), budget.LoadWatch(), None
    sup.paused = []
    sup.pause_team = lambda s, reason, at: sup.paused.append((s.slug, reason, at))
    return spec, sup


now = [1000.0]


def test_the_supervisor_slows_then_pauses_the_team_whose_members_processes_use_too_much_and_never_touches_others(
    tmp_path, monkeypatch
):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    agent = spec.members[0].agent_id
    procs = [
        guard.Proc(100, 1, 100, 9999, "/usr/local/bin/claude --resume x"),
        guard.Proc(101, 100, 101, 9999, "/bin/zsh -c run"),
        guard.Proc(102, 101, 101, 9999, "/bin/zsh"),  # a busy loop below the member
        guard.Proc(
            900, 1, 900, 9999, "/usr/bin/python3 -m hub serve"
        ),  # the hub: busy too, not a member's
    ]
    cpu = {101: 0.1, 102: 6.0, 900: 8.0}
    _, sup = _sup(tmp_path, procs, cpu, tags={100: agent})
    monkeypatch.setattr(guard, "read_procs", lambda: procs)
    monkeypatch.setattr(budget, "read_cpu", lambda: cpu)
    monkeypatch.setenv("HUB_TEAM_CORES", "3")
    reniced = []
    monkeypatch.setattr(
        budget, "renice", lambda pids, value=19: reniced.append(sorted(pids)) or pids
    )
    for t in (1000.0, 1100.0, 1200.0):
        now[0] = t
        sup.guard_cycle()
    assert reniced == [[101, 102]], (
        "only the member's processes below its claude, not claude itself and never the hub"
    )
    assert sup.paused == []
    for t in (1300.0, 1400.0, 1450.0):
        now[0] = t
        sup.guard_cycle()
    assert (
        len(sup.paused) == 1 and sup.paused[0][0] == spec.slug and "CPU budget" in sup.paused[0][1]
    )
    assert any(e == "team_reniced" for e, _ in sup.logs) and any(
        e == "team_paused_budget" for e, _ in sup.logs
    )


def test_a_sustained_overload_goes_into_the_machine_report_with_the_owner_named_and_clears_when_the_load_drops(
    tmp_path, monkeypatch
):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    agent = spec.members[0].agent_id
    procs = [
        guard.Proc(100, 1, 100, 9999, "/usr/local/bin/claude x"),
        guard.Proc(102, 100, 100, 9999, "/bin/zsh -c while :; do :; done"),
        guard.Proc(900, 1, 900, 9999, "/usr/sbin/mds"),
    ]
    cpu = {102: 1.0, 900: 0.6}
    _, sup = _sup(tmp_path, procs, cpu, tags={100: agent})
    monkeypatch.setattr(guard, "read_procs", lambda: procs)
    monkeypatch.setattr(budget, "read_cpu", lambda: cpu)
    load = [147.0]
    monkeypatch.setattr(os, "getloadavg", lambda: (load[0], load[0], load[0]))
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    for t in (0.0, 100.0, 200.0):
        now[0] = t
        sup.guard_cycle()
        assert sup.guard_metrics() == {}
    now[0] = 301.0
    sup.guard_cycle()
    m = sup.guard_metrics()
    assert (
        "Load 147 on 12 cores" in m["alert"]
        and f"{spec.slug}/{agent}" in m["alert"]
        and "mds (not a team's)" in m["alert"]
    )
    assert m["hogs"][0]["owner"] == f"{spec.slug}/{agent}"
    load[0] = 3.0
    now[0] = 310.0
    sup.guard_cycle()
    assert sup.guard_metrics() == {}


def test_the_team_rules_forbid_unbounded_background_loops(tmp_path):
    from hub_teams.charter import render_team_md

    text = render_team_md(parse_spec(base(tmp_path), roots=(tmp_path,)))
    assert "Never start unbounded background loops" in text and "agent-job" in text
