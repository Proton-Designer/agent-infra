# ruff: noqa: F811
"""COMPACT-ENFORCE: an adopted team is compacted at each member's `compact_at_pct`, only when its pane is waiting with nothing
typed, and every adopted launch carries Claude Code's own net just above that."""

from __future__ import annotations

import os
import time
from dataclasses import replace

import pytest

from hub_teams import launcher, supervisor
from hub_teams.spec import parse_spec, spec_dict_from_hub
from tests.hub_teams.test_adopted import E1, E2, LEAD, Rig, payload, rig  # noqa: F401


def pane(ctx: int, typed: str = "", busy: bool = False) -> str:
    work = "✢ Reading… (2m · esc to interrupt)\n" if busy else ""
    return f"{work}────────\n❯ {typed}\n────────\n  me ~/dev/agent-infra | Sonnet 5.5 | ctx {ctx}% | 5h 38%\n"


def spec_of(rig: Rig, policies: dict | None = None):
    p = payload(rig.home)
    if policies is not None:
        p["policies"] = p["team"]["policies"] = policies
    d = spec_dict_from_hub(p)
    d["run_id"] = "R"
    return parse_spec(d, (rig.home.parent,))


@pytest.fixture
def team(rig: Rig, monkeypatch):
    monkeypatch.setattr(supervisor, "DOORBELL_SETTLE_S", 0)
    assert rig.run().ok
    spec = spec_of(rig)
    rig.sup._compact_at[spec.slug] = {LEAD: 55, E1: 55, E2: 55}
    for window in ("lead", "eng1", "eng2"):
        rig.tmux.win[window] = pane(12)
    return rig, spec


def typed(rig: Rig) -> list[tuple[str, str]]:
    return [(m[2], m[3]) for m in rig.tmux.mutations if m[0] == "type"]


def test_an_idle_member_over_its_threshold_is_checkpointed_compacted_and_told_to_go_on(team):
    rig, spec = team
    rig.now = time.time()  # the plan's age is read against the supervisor's clock
    plan = spec.team_dir / f"RESUME_PLAN-{E1}.md"
    os.utime(plan, (rig.now - 600, rig.now - 600))  # written long before: not this checkpoint
    rig.tmux.win["eng1"] = pane(73)
    rig.sup.compact_adopted(spec, rig.now)
    [(window, said)] = typed(rig)
    assert window == "eng1" and str(plan) in said
    rig.sup.compact_adopted(spec, rig.now + 5)  # nothing until it has written its plan
    assert len(typed(rig)) == 1
    plan.write_text("where I was")
    rig.sup.compact_adopted(spec, rig.now + 10)
    assert typed(rig)[-1][1].startswith("/compact") and "/clear" not in str(typed(rig))
    rig.tmux.win["eng1"] = pane(9)
    rig.sup.compact_adopted(spec, rig.now + 40)
    assert typed(rig)[-1][1].startswith("Resume:")
    rig.tmux.win["eng1"] = pane(70)
    rig.sup.compact_adopted(spec, rig.now + 60)  # cooldown
    assert len(typed(rig)) == 3


@pytest.mark.parametrize(
    "shown",
    [pane(73, busy=True), pane(73, typed="half a line from Ayman"), pane(40)],
    ids=["busy", "typed", "below"],
)
def test_nothing_is_typed_into_a_busy_or_half_typed_pane(team, shown):
    rig, spec = team
    rig.tmux.win["lead"] = shown
    rig.sup.compact_adopted(spec, rig.now)
    assert typed(rig) == []


def test_no_threshold_from_the_hub_or_the_policy_off_compacts_nothing(team):
    rig, spec = team
    rig.tmux.win["eng1"] = pane(90)
    off = spec_of(rig, {"compaction_members": {"mode": "off"}, "compaction_lead": {"mode": "off"}})
    assert off.policies.compaction_members == "off"
    rig.sup.compact_adopted(off, rig.now)
    rig.sup._compact_at[spec.slug] = {}
    rig.sup.compact_adopted(spec, rig.now)
    assert typed(rig) == []


def test_one_member_at_a_time(team):
    rig, spec = team
    rig.tmux.win["eng1"], rig.tmux.win["eng2"] = pane(73), pane(80)
    rig.sup.compact_adopted(spec, rig.now)
    assert [w for w, _ in typed(rig)] == ["eng1"]


def test_an_adopted_launch_script_carries_the_native_net_above_the_rule(team):
    rig, spec = team
    member = next(m for m in spec.members if m.agent_id == E1)
    for rule, want in ((55, 60), (88, 90)):
        assert launcher.autocompact_export(spec, member, 0, rule) == (
            f"export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={want}\n"
        )
    rig.launcher.compact_at = {}
    rig.sup.compact_adopted(spec, rig.now)  # writes the scripts with the thresholds the hub told
    rig.launcher.compact_at = dict(rig.sup._compact_at[spec.slug])
    rig.sup._net_written.clear()
    rig.sup.compact_adopted(spec, rig.now)
    script = (launcher.member_dir(spec, member) / "launch.sh").read_text()
    assert "export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=60" in script


def test_the_resume_waits_for_a_free_pane_and_is_not_lost(team):
    rig, spec = team
    rig.now = time.time()
    plan = spec.team_dir / f"RESUME_PLAN-{E1}.md"
    os.utime(plan, (rig.now - 600, rig.now - 600))
    rig.tmux.win["eng1"] = pane(73)
    rig.sup.compact_adopted(spec, rig.now)
    plan.write_text("state")
    rig.sup.compact_adopted(spec, rig.now + 10)  # /compact
    rig.tmux.win["eng1"] = pane(9, typed="Ayman is writing")
    rig.sup.compact_adopted(spec, rig.now + 40)  # done, but the pane is not free
    assert len(typed(rig)) == 2
    rig.sup.compact_adopted(spec, rig.now + 50)
    assert len(typed(rig)) == 2
    rig.tmux.win["eng1"] = pane(9)
    rig.sup.compact_adopted(spec, rig.now + 60)
    assert typed(rig)[-1][1].startswith("Resume:")
    rig.sup.compact_adopted(spec, rig.now + 70)
    assert len(typed(rig)) == 3


def test_a_dropped_checkpoint_still_resumes_and_a_paused_hosted_member_is_left_alone(team):
    rig, spec = team
    rig.tmux.win["eng1"] = pane(73)
    rig.sup.compact_adopted(spec, rig.now)  # checkpoint, never answered
    rig.sup.compact_adopted(spec, rig.now + supervisor.ADOPTED_OP_MAX_S + 5)
    rig.sup.compact_adopted(spec, rig.now + supervisor.ADOPTED_OP_MAX_S + 15)
    assert typed(rig)[-1][1].startswith("Resume:")
    hosted = replace(
        spec, members=tuple(replace(m, managed=m.agent_id == E2) for m in spec.members)
    )
    mem = rig.sup.reg.memory(spec.slug)
    mem["hosted_paused"] = {"reason": "usage"}
    rig.sup.reg.save_memory(spec.slug, mem)
    rig.tmux.win["eng2"], rig.tmux.win["eng1"] = pane(80), pane(12)
    before = len(typed(rig))
    rig.sup.compact_adopted(hosted, rig.now + 5000)
    assert len(typed(rig)) == before
