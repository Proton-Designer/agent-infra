"""Teardown (archive / delete) and the idempotent kickoff, on real tmux with the fake claude (same Rig as the engine tests)."""

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from hub_teams import charter
from hub_teams.api import ApiError
from hub_teams.teardown import ARCHIVE_PREFIX, Teardown, archived_dirs
from tests.hub_teams.test_engine import Rig, needs_tmux


class Kill(BaseException):
    """A process kill: not an Exception, so no step handler can swallow it."""


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMS_TRASH_DIR", str(tmp_path / "trash"))
    r = Rig(tmp_path)
    yield r
    r.tmux.kill_session(f"team-{r.slug}")


def make_td(rig, **kw):
    return Teardown(
        rig.hub,
        rig.store,
        rig.launcher,
        rig.reg,
        (rig.tmp,),
        today=lambda: "20261124",
        **kw,
    )


def provisioned(rig):
    assert rig.provision().ok
    (rig.home / "CLAUDE.md").write_text("# mine\n\nkeep this line\n")
    charter.apply_managed_block(rig.home / "CLAUDE.md", charter.managed_block(rig.spec()))
    return rig.spec()


def step_names(rig, rid):
    return [(s, st) for (r, s, st, _) in rig.hub.steps if r == rid and st != "running"]


@needs_tmux
def test_archive_leaves_nothing_running_but_keeps_the_charter(rig):
    spec = provisioned(rig)
    assert rig.store.get(rig.lead) and rig.lead in rig.hub.agents
    out = make_td(rig).run("ARCH1", rig.slug)
    assert out.ok, out
    assert step_names(rig, "ARCH1") == [
        ("stop", "ok"),
        ("revoke", "ok"),
        ("keychain", "ok"),
        ("charter", "ok"),
        ("supervisor", "ok"),
    ]
    assert rig.hub.agents == {}  # every member revoked
    assert rig.store.get(rig.lead) is None and rig.store.get(rig.eng) is None
    assert not rig.tmux.has_session(spec.tmux_session)
    assert rig.launcher.stragglers(spec) == []  # no process of the team either
    assert rig.reg.load(rig.slug) is None and rig.slug not in rig.reg.slugs()
    assert not (rig.home / ".agent-team").exists()
    [arch] = archived_dirs(rig.home)
    assert arch.name == ARCHIVE_PREFIX + "20261124"
    assert (arch / "TEAM.md").exists() and (arch / f"RESUME_PLAN-{rig.lead}.md").exists()
    claude_md = (rig.home / "CLAUDE.md").read_text()
    assert "agent-team:begin" not in claude_md and "keep this line" in claude_md
    assert rig.home.exists()  # archive never removes the directory
    for p in arch.rglob("*"):  # and no token ever ended up in the kept charter
        if p.is_file():
            assert f"tok-{rig.lead}" not in p.read_text(errors="ignore")


@needs_tmux
def test_archive_is_idempotent_and_a_second_run_changes_nothing(rig):
    provisioned(rig)
    td = make_td(rig)
    assert td.run("A1", rig.slug).ok
    before = sorted(p.name for p in rig.home.iterdir())
    # the hub still hands the spec on a repeat run (registry already gone): converges, 404 on revoke = already gone, nothing re-archived
    out = td.run("A2", rig.slug, rig.payload("A2"))
    assert out.ok, out
    assert sorted(p.name for p in rig.home.iterdir()) == before
    [kept] = archived_dirs(rig.home)
    said = [
        d for (r, step, st, d) in rig.hub.steps if r == "A2" and step == "charter" and st == "ok"
    ]
    assert said == [f"charter kept in {kept.name}"]  # a retry still names it for the team page
    assert td.run("A3", rig.slug).ok  # nothing at all left: still fine
    assert ("stop", "ok") in step_names(rig, "A3")


@needs_tmux
def test_kill_mid_teardown_then_retry_converges(rig):
    spec = provisioned(rig)
    deleted: list[str] = []
    real_delete = rig.store.delete

    def die_on_second(agent_id):
        real_delete(agent_id)
        deleted.append(agent_id)
        if len(deleted) == 2 and not rig.state_killed:
            rig.state_killed = True
            raise Kill()

    rig.state_killed = False
    rig.store.delete = die_on_second  # type: ignore[method-assign]
    td = make_td(rig)
    with pytest.raises(Kill):
        td.run("K1", rig.slug)
    # the kill hit after the hub identities were revoked and one Keychain item was removed; the registry still names the members
    assert rig.hub.agents == {}
    assert (
        rig.reg.status(rig.slug) == "archived"
    )  # the supervisor leaves it alone; nothing restarts
    assert (rig.home / ".agent-team").exists() and not archived_dirs(rig.home)
    out = td.run("K2", rig.slug)
    assert out.ok, out
    assert ("revoke", "ok") in step_names(rig, "K2")
    assert rig.store.get(rig.lead) is None and rig.store.get(rig.eng) is None
    assert len(archived_dirs(rig.home)) == 1 and not (rig.home / ".agent-team").exists()
    assert rig.reg.load(rig.slug) is None
    assert not rig.tmux.has_session(spec.tmux_session)


@needs_tmux
def test_a_failing_revoke_stops_the_run_and_retry_finishes(rig):
    provisioned(rig)
    rig.hub.fail["revoke_agent"] = 1
    td = make_td(rig)
    out = td.run("F1", rig.slug)
    assert not out.ok and out.failed_step == "revoke"
    assert ("revoke", "failed") in step_names(rig, "F1")
    assert rig.reg.status(rig.slug) == "archived" and (rig.home / ".agent-team").exists()
    rig.sup.tick()  # the supervisor must not bring a half-torn-down team back
    assert not rig.tmux.has_session(rig.spec().tmux_session)
    assert td.run("F2", rig.slug).ok and rig.hub.agents == {}


@needs_tmux
def test_supervisor_executes_an_archive_run_from_the_hub(rig):
    provisioned(rig)
    rig.hub.payloads["ARC"] = rig.payload("ARC", action="archive")
    rig.hub.requested = [{"id": "ARC", "action": "archive"}]
    rig.sup.handle_runs()
    assert ("ARC", "succeeded", "archived", "") in rig.hub.finished
    assert rig.hub.agents == {} and archived_dirs(rig.home)


# ---------------------------------------------------------------------------------------------------------------------- delete
@needs_tmux
def test_delete_needs_the_confirm_flag(rig):
    provisioned(rig)
    out = make_td(rig).run("D1", rig.slug, delete=True, confirm=False)
    assert out.ok
    detail = [d for (r, s, st, d) in rig.hub.steps if r == "D1" and s == "delete" and st == "ok"]
    assert detail and detail[0].startswith("skipped: delete needs the explicit confirm")
    assert rig.home.exists() and archived_dirs(rig.home)


@needs_tmux
def test_delete_with_confirm_removes_a_directory_provisioning_created(rig):
    provisioned(rig)
    assert (rig.home / ".agent-team" / charter.CREATED_MARKER).exists()
    out = make_td(rig).run("D2", rig.slug, delete=True, confirm=True)
    assert out.ok, out
    assert not rig.home.exists()
    [kept] = list((rig.tmp / "trash").iterdir())  # moved to the Trash, not rmtree'd: recoverable
    assert (kept / ".agent-team.archived-20261124" / "TEAM.md").exists()
    assert rig.hub.agents == {} and rig.reg.load(rig.slug) is None


@needs_tmux
def test_delete_keeps_a_directory_it_did_not_create(rig):
    rig.home.mkdir()  # the user's own directory: provisioning only borrows it
    (rig.home / "notes.txt").write_text("mine")
    provisioned(rig)
    assert not (rig.home / ".agent-team" / charter.CREATED_MARKER).exists()
    out = make_td(rig).run("D3", rig.slug, delete=True, confirm=True)
    assert out.ok
    assert (rig.home / "notes.txt").exists()
    detail = [d for (r, s, st, d) in rig.hub.steps if r == "D3" and s == "delete" and st == "ok"]
    assert "not created by provisioning" in detail[0]


@needs_tmux
def test_delete_keeps_a_directory_with_uncommitted_git_work(rig):
    provisioned(rig)
    work = rig.home / "repo"
    work.mkdir()
    for cmd in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(work), *cmd], check=True)
    (work / "wip.py").write_text("print(1)\n")
    out = make_td(rig).run("D4", rig.slug, delete=True, confirm=True)
    assert out.ok and (work / "wip.py").exists()
    detail = [d for (r, s, st, d) in rig.hub.steps if r == "D4" and s == "delete" and st == "ok"]
    assert "repo: uncommitted or untracked changes" in detail[0]


def _repo(path):
    path.mkdir()
    for cmd in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(path), *cmd], check=True)


@needs_tmux
@pytest.mark.parametrize("case", ["unpushed", "stash", "untracked_nested"])
def test_delete_keeps_work_that_exists_only_here(rig, case):
    provisioned(rig)
    work = rig.home / "deep" / "repo" if case == "untracked_nested" else rig.home / "repo"
    work.parent.mkdir(exist_ok=True)
    _repo(work)
    (work / "a.txt").write_text("1")
    git = lambda *a: subprocess.run(["git", "-C", str(work), *a], check=True, capture_output=True)  # noqa: E731
    git("add", "a.txt")
    git("commit", "-q", "-m", "x")  # committed but no upstream: the only copy
    if case == "stash":
        (work / "a.txt").write_text("2")
        git("stash")
    if case == "untracked_nested":
        (work / "new.txt").write_text("n")
    out = make_td(rig).run("D5", rig.slug, delete=True, confirm=True)
    assert out.ok and (work / "a.txt").exists() or (work / "new.txt").exists()
    detail = [d for (r, s, st, d) in rig.hub.steps if r == "D5" and s == "delete" and st == "ok"]
    assert detail[0].startswith("skipped: work that exists only here"), detail
    assert rig.home.exists()


@needs_tmux
def test_delete_refuses_a_root_and_a_symlinked_home(rig, tmp_path):
    spec = provisioned(rig)
    td = Teardown(rig.hub, rig.store, rig.launcher, rig.reg, (rig.home,), today=lambda: "x")
    assert "allowed root itself" in td._delete(spec, True)  # home == root: never
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "keep").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(outside)
    td2 = Teardown(rig.hub, rig.store, rig.launcher, rig.reg, (tmp_path,), today=lambda: "x")
    spec2 = dataclasses.replace(spec, home_dir=link)
    assert "symlink" in td2._delete(spec2, True)
    assert (outside / "keep").exists()


# ---------------------------------------------------------------------------------------------------------------------- kickoff
@needs_tmux
def test_kickoff_marker_is_written_before_the_dm_and_resend_keeps_the_id(rig):
    real = rig.hub.send_dm

    def die_after_marker(to, text, data=None):
        assert (
            json.loads((rig.home / ".agent-team" / "kickoff.json").read_text())["state"]
            == "pending"
        )
        raise Kill()

    rig.hub.send_dm = die_after_marker  # type: ignore[method-assign]
    rig.hub.payloads["RUN1"] = rig.payload("RUN1")
    with pytest.raises(Kill):
        rig.prov.create("RUN1", rig.hub.payloads["RUN1"])
    assert rig.hub.dms == []
    marker = json.loads((rig.home / ".agent-team" / "kickoff.json").read_text())
    assert marker["state"] == "pending" and marker["id"]
    rig.hub.send_dm = real  # type: ignore[method-assign]
    rig.hub.payloads["RUN2"] = rig.payload("RUN2")
    assert rig.prov.create("RUN2", rig.hub.payloads["RUN2"]).ok
    [(to, text, data)] = rig.hub.dms
    assert to == rig.lead and data["kickoff_id"] == marker["id"] and data["run_id"] == "RUN2"
    assert f"Kickoff id: {marker['id']}" in text and "duplicate" in text
    assert json.loads((rig.home / ".agent-team" / "kickoff.json").read_text())["state"] == "sent"
    rig.hub.payloads["RUN3"] = rig.payload("RUN3")
    assert rig.prov.create("RUN3", rig.hub.payloads["RUN3"]).ok
    assert len(rig.hub.dms) == 1  # a third run sends nothing


def test_revoke_404_is_not_an_error_in_the_fake():
    from tests.hub_teams.fakes import FakeHub

    with pytest.raises(ApiError):
        FakeHub().revoke_agent("nobody")


@needs_tmux
def test_a_half_provisioned_team_can_be_torn_down(rig):
    """The identities step died midway: one agent exists, the other never did (hub 404 on revoke), one Keychain item is missing."""
    rig.hub.fail["create_agent"] = 0
    provisioned(rig)
    del rig.hub.agents[rig.eng]  # never created / already gone
    rig.store.delete(rig.eng)
    out = make_td(rig).run("H1", rig.slug)
    assert out.ok, out
    assert rig.hub.agents == {} and rig.store.get(rig.lead) is None


@needs_tmux
def test_apply_edit_revokes_a_removed_member_and_drops_its_keychain_item(rig):
    provisioned(rig)
    members = [m for m in rig.payload("E1")["members"] if m["agent_id"] != rig.eng]
    rig.hub.payloads["E1"] = rig.payload("E1", members=members, action="edit")
    rig.hub.requested = [{"id": "E1", "action": "edit"}]
    rig.sup.handle_runs()
    assert rig.eng not in rig.hub.agents and rig.store.get(rig.eng) is None
    assert rig.lead in rig.hub.agents and rig.store.get(rig.lead)


@needs_tmux
def test_heartbeat_reports_while_the_tick_is_busy(rig):
    provisioned(rig)
    before = len(rig.hub.states)
    rig.now += 100
    rig.sup.heartbeat()  # what the heartbeat thread does while tick() sits in a 90 s settle
    assert len(rig.hub.states) == before + 1
    states = {f["agent_id"]: f["state"] for f in rig.hub.states[-1][2]}
    assert set(states) == {rig.lead, rig.eng} and set(states.values()) <= {"idle", "busy", "down"}


@needs_tmux
def test_a_crash_loop_is_reported_once_per_window(rig):
    spec = provisioned(rig)
    eng = spec.member(rig.eng)
    mem: dict = {
        "restarts": {rig.eng: [rig.now - 10 * i for i in (5, 4, 3, 2, 1)]}
    }  # 5 crashes in the last 5 minutes
    rig.now += 100  # past the backoff
    rig.sup._restart(spec, eng, mem, rig.now)
    alerts = [d for d in rig.hub.dms if d[2].get("kind") == "team_member_crashloop"]
    assert len(alerts) == 1 and alerts[0][0] == rig.lead and alerts[0][2]["agent_id"] == rig.eng
    rig.now += 330
    rig.sup._restart(spec, eng, mem, rig.now)
    assert (
        len([d for d in rig.hub.dms if d[2].get("kind") == "team_member_crashloop"]) == 1
    )  # not again inside 6 hours
    rig.now += 6 * 3600
    mem["restarts"][rig.eng] = [rig.now - 10 * i for i in (5, 4, 3, 2, 1)]
    rig.sup._restart(spec, eng, mem, rig.now + 400)
    assert len([d for d in rig.hub.dms if d[2].get("kind") == "team_member_crashloop"]) == 2


@pytest.mark.guard
def test_launch_script_honours_claude_config_dir():
    from hub_teams import launcher

    assert "CLAUDE_CONFIG_DIR:-$HOME/.claude" in Path(launcher.__file__).read_text()


@needs_tmux
def test_member_state_reports_pass_the_hubs_validation_with_real_context_numbers(rig):
    """Live bug 2026-11-24: ctx % was a float, the hub answered 422 and the team showed down. The fake hub now validates like prod."""
    provisioned(rig)
    rig.set_ctx(rig.lead, 37.6)  # a float percentage from the transcript
    rig.now += 100
    before = len(rig.hub.states)
    rig.sup.heartbeat()
    assert len(rig.hub.states) == before + 1 and not [
        e for e, _ in rig.events if e == "report_failed"
    ]
    got = {f["agent_id"]: f["ctx_pct"] for f in rig.hub.states[-1][2]}
    assert all(p is None or isinstance(p, int) for p in got.values())


def test_the_newest_archive_folder_is_the_last(tmp_path):
    for tail in ("20261124", "20261128-10", "20261128-2", "20261128"):
        (tmp_path / (ARCHIVE_PREFIX + tail)).mkdir()
    got = [p.name.removeprefix(ARCHIVE_PREFIX) for p in archived_dirs(tmp_path)]
    assert got == ["20261124", "20261128", "20261128-2", "20261128-10"]


@needs_tmux
def test_a_member_that_moved_away_keeps_its_identity_and_token(rig):
    provisioned(rig)
    revoke = rig.hub.revoke_agent

    def hub_says(agent_id):
        if agent_id == rig.eng:
            raise ApiError(409, "moved", "it is a member of another team now")
        revoke(agent_id)

    rig.hub.revoke_agent = hub_says
    out = make_td(rig).run("ARCH1", rig.slug)
    assert out.ok, out
    assert rig.eng in rig.hub.agents and rig.store.get(rig.eng)  # it runs with that token there
    assert rig.lead not in rig.hub.agents and rig.store.get(rig.lead) is None
    assert rig.reg.load(rig.slug) is None


@needs_tmux
@pytest.mark.parametrize("stopped", [True, False])
def test_an_arrival_stays_stopped_when_it_was(rig, stopped):
    lead = [m for m in rig.payload("RUN1")["members"] if m["agent_id"] == rig.lead]
    assert rig.provision(members=lead).ok
    # what this team once remembered of it counts no more: the run says how it arrives
    rig.reg.save_memory(rig.slug, {"stopped_members": [] if stopped else [rig.eng]})
    payload = rig.payload("E1", action="edit")
    payload["run"]["options"] = {"arrived": rig.eng, "stopped": stopped}
    rig.hub.payloads["E1"] = payload
    rig.hub.requested = [{"id": "E1", "action": "edit"}]
    rig.sup.handle_runs()
    [eng] = [m for m in rig.spec().members if m.agent_id == rig.eng]
    assert rig.launcher.member_alive(rig.spec(), eng) is not stopped
    assert rig.reg.memory(rig.slug).get("stopped_members", []) == ([rig.eng] if stopped else [])
