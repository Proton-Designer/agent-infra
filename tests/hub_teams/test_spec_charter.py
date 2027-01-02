"""Spec validation, the hub wire-format adapter, charter generation (idempotent), the SessionStart hook."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hub_teams import charter, launcher
from hub_teams.hooks import session_start as hook
from hub_teams.spec import SpecError, parse_spec, spec_dict_from_hub, spec_to_dict
from tests.hub_teams.fakes import hub_payload


def spec_for(tmp_path, **kw):
    home = tmp_path / "proj"
    d = spec_dict_from_hub(
        hub_payload("alpha-team", str(home), **kw),
        [{"title": "Ship v1", "definition_of_done": "green", "due_at": None}],
    )
    return parse_spec(d, roots=(tmp_path,))


def base(tmp_path):
    return spec_dict_from_hub(hub_payload("alpha-team", str(tmp_path / "proj")))


# ---------------------------------------------------------------- validation
def test_good_spec_and_round_trip(tmp_path):
    s = spec_for(tmp_path)
    assert (
        s.slug == "alpha-team"
        and s.lead.agent_id == "alpha-team-lead-1"
        and s.tmux_session == "team-alpha-team"
    )
    assert [m.window for m in s.members] == ["lead-0", "engineer-1"]
    assert (
        s.member("alpha-team-engineer-1").session_id == spec_to_dict(s)["members"][1]["session_id"]
    )
    assert parse_spec(spec_to_dict(s), roots=(tmp_path,)) == s  # the registry copy is faithful


def test_session_ids_are_stable_across_parses(tmp_path):
    assert spec_for(tmp_path).members[1].session_id == spec_for(tmp_path).members[1].session_id


@pytest.mark.parametrize(
    "mutate,msg",
    [
        (lambda d: d.update(slug="Bad_Slug"), "slug"),
        (lambda d: d.update(slug="a"), "slug"),
        (lambda d: d["members"][1].update(parent="nobody"), "not a member"),
        (lambda d: d["members"][1].update(parent=None), "exactly one root"),
        (lambda d: d["members"][0].update(parent="alpha-team-engineer-1"), "root"),
        (lambda d: d["members"][1].update(model="gpt-9"), "model"),
        (lambda d: d["members"][1].update(effort="turbo"), "effort"),
        (lambda d: d["members"][1].update(agent_id="Bad Id"), "agent_id"),
        (lambda d: d["members"][1].update(agent_id="alpha-team-lead-1"), "duplicate"),
        (lambda d: d["members"][1].update(role_key="wizard"), "role_key"),
        (lambda d: d.update(kind="claude_cloud"), "claude_code"),
        (lambda d: d.update(members=[]), "members"),
        (lambda d: d.update(run_id="a b"), "run_id"),
        (lambda d: d["policies"].update(compaction_lead_pct=10), "40-80"),
        (lambda d: d["policies"].update(usage_pct=50), "90-99"),
    ],
)
def test_bad_specs_are_rejected_with_the_field_named(tmp_path, mutate, msg):
    d = base(tmp_path)
    mutate(d)
    with pytest.raises(SpecError, match=msg):
        parse_spec(d, roots=(tmp_path,))


def test_cycle_and_two_roots(tmp_path):
    d = base(tmp_path)
    d["members"].append(
        {"agent_id": "x-1", "role_key": "engineer", "model": "haiku", "parent": "x-2"}
    )
    d["members"].append(
        {"agent_id": "x-2", "role_key": "engineer", "model": "haiku", "parent": "x-1"}
    )
    with pytest.raises(SpecError, match="cycle"):
        parse_spec(d, roots=(tmp_path,))


def test_home_dir_must_be_inside_an_allowed_root_symlinks_resolved(tmp_path):
    d = base(tmp_path)
    for bad in ("/etc", str(tmp_path), "relative/dir", "/"):
        d["home_dir"] = bad
        with pytest.raises(SpecError, match="home_dir"):
            parse_spec(d, roots=(tmp_path,))
    outside = tmp_path.parent / "elsewhere"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "link"
    link.symlink_to(outside)
    d["home_dir"] = str(link / "team")
    with pytest.raises(SpecError, match="home_dir"):
        parse_spec(d, roots=(tmp_path,))  # a symlink out of the root does not pass
    for climb in (  # eng2 B1: '..' in the not-yet-existing tail used to pass the textual root test
        str(tmp_path / "new" / ".." / ".." / ".." / "etc" / "zz"),
        str(tmp_path / "x" / ".." / ".." / "escape"),
        str(tmp_path / ".." / "etc"),
        str(
            tmp_path / "new" / ".." / "inside"
        ),  # even a harmless '..' is refused: no path may climb
    ):
        d["home_dir"] = climb
        with pytest.raises(SpecError, match="home_dir"):
            parse_spec(d, roots=(tmp_path,))
    d["home_dir"] = str(tmp_path / "new" / "deep")  # a new directory under the root is fine
    assert parse_spec(d, roots=(tmp_path,)).home_dir.name == "deep"


def test_hub_policy_shapes_map_to_ours(tmp_path):
    pol = {
        "compaction_lead": {"mode": "task_boundary"}, "compaction_members": {"mode": "off"}, "compaction_mode": "rotate",
        "usage_monitor": {"enabled": True, "percent": 92}, "weekly_guard": {"enabled": True, "percent": 80},
        "permission_mode": "accept_edits", "desktop_control": {"allowed_roles": ["engineer"]}, "max_busy": 2,
        "quiet_hours": {"start": "22:00", "end": "06:30"}, "hard_stop": "2030-01-01T05:00:00Z",
    }  # fmt: skip
    p = spec_for(tmp_path, policies=pol).policies
    assert (p.compaction_lead, p.compaction_members, p.compaction_mode) == (
        "boundary",
        "off",
        "rotate",
    )
    assert (p.usage_pct, p.weekly_guard_pct, p.permission_mode, p.max_busy) == (
        92,
        80,
        "acceptEdits",
        2,
    )
    assert (
        p.desktop_roles == ("engineer",)
        and p.quiet_hours == "22:00-06:30"
        and p.hard_stop == "2030-01-01T05:00"
    )


# ---------------------------------------------------------------- charter
def test_charter_files_and_managed_block(tmp_path):
    s = spec_for(tmp_path)
    s.home_dir.mkdir(parents=True)
    (s.home_dir / "CLAUDE.md").write_text("# My project\nKeep this line.\n")
    changed = charter.write_charter(s)
    d = s.team_dir
    for f in (
        "TEAM.md",
        "hierarchy.json",
        "directives.json",
        "ROLE-alpha-team-lead-1.md",
        "ROLE-alpha-team-engineer-1.md",
        "RESUME_PLAN-alpha-team-lead-1.md",
        "LANE-alpha-team-engineer-1.md",
    ):
        assert (d / f).exists(), f
    team = (d / "TEAM.md").read_text()
    assert (
        "Team lead" in team
        and "alpha-team-engineer-1" in team
        and "block_task" in team
        and "NO AI/Co-Authored-By" in team
    )
    assert "Compaction" in team and "55%" in team and "95%" in team  # policies in plain words
    role = (d / "ROLE-alpha-team-engineer-1.md").read_text()
    assert (
        "Reports to:** `alpha-team-lead-1`" in role
        and "my_role()" in role
        and "may NOT use desktop" in role
    )
    md = (s.home_dir / "CLAUDE.md").read_text()
    assert (
        md.startswith("# My project\nKeep this line.")
        and "@.agent-team/TEAM.md" in md
        and md.count(charter.BEGIN) == 1
    )
    assert "../CLAUDE.md" in changed


def test_charter_is_idempotent_and_keeps_agent_owned_files(tmp_path):
    s = spec_for(tmp_path)
    s.home_dir.mkdir(parents=True)
    charter.write_charter(s)
    plan = s.team_dir / "RESUME_PLAN-alpha-team-lead-1.md"
    plan.write_text("MY STATE")
    assert charter.write_charter(s) == []  # nothing changed: nothing rewritten
    assert plan.read_text() == "MY STATE"  # never overwritten
    again = (s.home_dir / "CLAUDE.md").read_text()
    charter.write_charter(s)
    assert (s.home_dir / "CLAUDE.md").read_text() == again and again.count(charter.BEGIN) == 1


def test_charter_regenerates_on_edit_and_retires_removed_roles(tmp_path):
    s = spec_for(tmp_path)
    s.home_dir.mkdir(parents=True)
    charter.write_charter(s)
    d = base(tmp_path)
    d["members"] = d["members"][:1]
    d["focus"] = "new focus"
    s2 = parse_spec(d, roots=(tmp_path,))
    changed = charter.write_charter(s2)
    assert "TEAM.md" in changed and any("retired" in c for c in changed)
    assert (s.team_dir / "ROLE-alpha-team-engineer-1.removed.md").exists() and "new focus" in (
        s.team_dir / "TEAM.md"
    ).read_text()
    assert (s.team_dir / "LANE-alpha-team-engineer-1.md").exists()  # history kept


# ---------------------------------------------------------------- SessionStart hook
@pytest.mark.parametrize("source", ["startup", "clear", "compact"])
def test_session_start_injects_identity_role_plan_directives(tmp_path, source):
    s = spec_for(tmp_path)
    s.home_dir.mkdir(parents=True)
    charter.write_charter(s)
    (s.team_dir / "RESUME_PLAN-alpha-team-engineer-1.md").write_text(
        "NEXT STEP: finish the parser tests"
    )
    launcher.install_bin(s)
    env = {
        "PATH": "/usr/bin:/bin",
        "AGENT_TEAM_DIR": str(s.team_dir),
        "AGENT_TEAM_AGENT": "alpha-team-engineer-1",
    }
    r = subprocess.run(
        [sys.executable, str(s.team_dir / "bin" / "session_start.py")],
        input=json.dumps({"source": source}),
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    t = out["additionalContext"]
    assert source in t and "alpha-team-engineer-1" in t and "Reports to: alpha-team-lead-1" in t
    assert "NEXT STEP: finish the parser tests" in t  # the RESUME_PLAN
    assert "Ship v1" in t and "done when: green" in t  # active directives
    assert "no hub token" in t  # the open-tasks section says why it is empty, never silently


def test_session_start_names_what_it_cannot_load(tmp_path):
    t = hook.build("startup", tmp_path / "nothing", "ghost-1", "(open tasks: x)")
    assert (
        "hierarchy.json unreadable" in t
        and "missing: call my_role()" in t
        and "directives unavailable" in t
    )


def test_session_start_open_tasks_from_hub(monkeypatch):
    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"tasks":[{"message_id":"01ABC","state":"working"}]}'

    monkeypatch.setattr(hook.urllib.request, "urlopen", lambda req, timeout=0: R())
    assert "01ABC [working]" in hook.open_tasks("http://127.0.0.1:8700", "tok")
    monkeypatch.setattr(
        hook.urllib.request,
        "urlopen",
        lambda req, timeout=0: (_ for _ in ()).throw(OSError("down")),
    )
    assert "unavailable: OSError" in hook.open_tasks("http://127.0.0.1:8700", "tok")


# ---------------------------------------------------------------- launcher files (no tmux)
def test_member_files_gate_always_on_and_desktop_denied_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.stores, "PLATFORM", "darwin")  # the Keychain, also on a Linux host
    s = spec_for(tmp_path)
    s.home_dir.mkdir(parents=True)
    for m in s.members:
        launcher.write_member_files(s, m, "http://127.0.0.1:8700", Path("/repo"), "claude")
        md = launcher.member_dir(s, m)
        cfg = json.loads((md / "settings.json").read_text())
        pre = json.dumps(cfg["hooks"]["PreToolUse"])
        assert (
            "forbidden-ops-gate.sh" in pre
            and "pause-gate.sh" in pre
            and str(s.team_dir / "PAUSE") in pre
        )
        assert cfg["permissions"]["deny"] == list(
            launcher.DESKTOP_DENY
        )  # subagents allowed unless the team says no
        assert cfg["permissions"]["defaultMode"] == "bypassPermissions"
        assert (
            cfg["cleanupPeriodDays"] == 365
        )  # never the 30-day default over everyone's transcripts
        for event in ("PostToolUse", "PostToolUseFailure"):  # EVIDENCE-GATES P2
            assert "member-evidence" in cfg["hooks"][event][0]["hooks"][0]["command"]
        for event, command in (("UserPromptSubmit", "member-prompt"), ("Stop", "member-stop")):
            assert f"hub_hook.py {command}" in json.dumps(cfg["hooks"][event]).replace("'", "")
        bell = cfg["hooks"]["Stop"][0]["hooks"][1]
        assert bell["command"].startswith("exec ") and bell["command"].endswith("member-doorbell")
        assert (bell["asyncRewake"], bell["timeout"]) == (True, 1860)
        mcp = json.loads((md / "mcp.json").read_text())["mcpServers"]["hub"]
        assert mcp["env"]["HUB_TOKEN"] == "${HUB_TOKEN}" and mcp["env"]["HUB_CHANNEL_PUSH"] == "0"
        sh = (md / "launch.sh").read_text()
        assert "development-channels" not in sh
        assert "security find-generic-password -s agent-hub-team" in sh and f"-a {m.agent_id}" in sh
        assert (
            "--strict-mcp-config" in sh
            and "--setting-sources project,local" in sh
            and f"--model {m.model}" in sh
        )
        assert "--session-id" in sh and "--resume" in sh and os.access(md / "launch.sh", os.X_OK)


def test_desktop_allowed_only_for_named_roles(tmp_path):
    s = spec_for(tmp_path, policies={"desktop_control": {"allowed_roles": ["engineer"]}})
    deny = {
        m.agent_id: json.loads(json.dumps(launcher.render_settings(s, m)))["permissions"]["deny"]
        for m in s.members
    }
    assert deny["alpha-team-lead-1"] and deny["alpha-team-engineer-1"] == []


# ---------------------------------------------------------------- TASK-164: desktop roles, permission mode, quiet none
def _three_members(slug="alpha-team"):
    def m(i, rk, parent, pos):
        return {
            "agent_id": f"{slug}-{rk}-{i}",
            "role_title": rk.title(),
            "role_key": rk,
            "parent_agent_id": parent,
            "model": "sonnet",
            "effort": None,
            "position": pos,
        }

    return [
        m(1, "lead", None, 0),
        m(1, "manager", f"{slug}-lead-1", 1),
        m(1, "engineer", f"{slug}-manager-1", 2),
    ]


def test_lead_plus_managers_reaches_the_managers_settings_and_charter(tmp_path):
    s = spec_for(
        tmp_path,
        members=_three_members(),
        policies={"desktop_control": {"allowed_roles": ["lead", "manager"]}},
    )
    by = {m.role_key: m for m in s.members}
    deny = {k: launcher.render_settings(s, m)["permissions"]["deny"] for k, m in by.items()}
    assert deny["lead"] == [] and deny["manager"] == [] and "mcp__cua-driver__*" in deny["engineer"]
    mgr = charter.render_role_md(s, by["manager"])
    assert (
        "You MAY use desktop control" in mgr and "gui.lock" in mgr
    )  # the one-at-a-time lock has teeth
    assert f"{s.team_dir}/gui.lock" in mgr and by["manager"].agent_id in mgr
    assert "may NOT use desktop" in charter.render_role_md(s, by["engineer"])
    assert "gui.lock" not in charter.render_role_md(s, by["engineer"])


def test_auto_permission_mode_reaches_the_cli_and_settings_with_the_gate_on(tmp_path):
    s = spec_for(tmp_path, policies={"permission_mode": "auto"})
    assert s.policies.permission_mode == "auto"
    s.home_dir.mkdir(parents=True)
    for m in s.members:
        launcher.write_member_files(s, m, "http://127.0.0.1:8700", Path("/repo"), "claude")
        md = launcher.member_dir(s, m)
        cfg = json.loads((md / "settings.json").read_text())
        assert cfg["permissions"]["defaultMode"] == "auto"
        assert "--permission-mode auto" in (md / "launch.sh").read_text()
        assert "forbidden-ops-gate.sh" in json.dumps(cfg["hooks"]["PreToolUse"])  # on in every mode
    assert "always on" in charter._plain_policies(s.policies)
    # every API value maps to a claude CLI mode
    for api, cli in (
        ("auto", "auto"),
        ("bypass_gate", "bypassPermissions"),
        ("accept_edits", "acceptEdits"),
        ("default", "default"),
    ):
        assert spec_for(tmp_path, policies={"permission_mode": api}).policies.permission_mode == cli


def test_quiet_none_is_start_equals_end_everywhere(tmp_path):
    s = spec_for(tmp_path, policies={"quiet_hours": {"start": "00:00", "end": "00:00"}})
    assert s.policies.quiet_hours == "00:00-00:00"
    assert "no quiet hours" in charter._plain_policies(s.policies)
    from hub_teams import policies as pol

    for h in range(24):
        assert not pol.in_quiet_hours("00:00-00:00", 1_700_000_000 + h * 3600)
    assert "stay quiet 22:00-08:00" in charter._plain_policies(
        spec_for(tmp_path, policies={"quiet_hours": {"start": "22:00", "end": "08:00"}}).policies
    )


# ---------------------------------------------------------------- TASK-248: a team may forbid subagents (default: it may use them)
def test_no_subagents_is_off_by_default_and_adds_the_agent_deny_beside_the_others(tmp_path):
    off = spec_for(tmp_path)
    assert off.policies.no_subagents is False
    assert all(
        "Agent" not in launcher.render_settings(off, m)["permissions"]["deny"] for m in off.members
    )
    assert "--disallowedTools" not in launcher.render_launch_sh(
        off, off.members[0], "http://127.0.0.1:8700"
    )
    on = spec_for(
        tmp_path,
        policies={"no_subagents": True, "desktop_control": {"allowed_roles": ["engineer"]}},
    )
    deny = {m.role_key: launcher.render_settings(on, m)["permissions"]["deny"] for m in on.members}
    assert deny["engineer"] == ["Agent", "Workflow"]
    assert deny["lead"] == [*launcher.DESKTOP_DENY, "Agent", "Workflow"]
    assert parse_spec(spec_to_dict(on), (tmp_path,)) == on  # the host's registry keeps it


def test_with_the_channel_on_a_member_gets_no_stop_hook_of_ours(tmp_path):
    """REVIEW-NITS: the channel pushes the message; a Stop block and a doorbell beside it were two more nudges for the same one."""
    s = spec_for(tmp_path)
    s.home_dir.mkdir(parents=True)
    for m in s.members:
        launcher.write_member_files(
            s, m, "http://127.0.0.1:8700", Path("/repo"), "claude", dev_channel=True
        )
        cfg = json.loads((launcher.member_dir(s, m) / "settings.json").read_text())
        said = json.dumps(cfg["hooks"])
        assert (
            "member-stop" not in said
            and "member-doorbell" not in said
            and cfg["hooks"]["Stop"] == []
        )
        assert "member-prompt" in said and "forbidden-ops-gate.sh" in said


# ---------------------------------------------------------------- NATIVE-FIRST: native auto-compaction under the managed one
def test_the_compaction_safety_net_is_off_by_default_and_never_below_the_managed_step(tmp_path):
    s = spec_for(tmp_path)
    lead = next(m for m in s.members if m.is_lead)
    url = "http://127.0.0.1:8700"
    assert "AUTOCOMPACT" not in launcher.render_launch_sh(s, lead, url)
    for m in s.members:
        sh = launcher.render_launch_sh(s, m, url, autocompact_pct=62)
        assert "export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=62\n" in sh
    assert "=60\n" in launcher.autocompact_export(s, lead, 40)  # managed at 55: never first
    off = spec_for(tmp_path, policies={"compaction_members": {"mode": "off"}})
    assert off.policies.compaction_members == "off"
    others = [m for m in off.members if not m.is_lead]
    assert others and all(launcher.autocompact_export(off, m, 62) == "" for m in others)
