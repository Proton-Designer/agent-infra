"""TEAM-HOOKS: team provisioning installs the pipeline git hooks into EVERY team's repository (ULM's commits bound no card because
only a member window opened later ever installed them). Idempotent, never refuses a commit (the commit gate stays in observe), a hook
that is not ours is left alone."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hub_teams import launcher
from hub_teams.supervisor import TeamSupervisor

SRC = launcher.repo_root() / "scripts" / "git-hooks" / "pipeline-refs"


class Rig:
    def __init__(self, truth: bool = True):
        self.events: list[tuple[str, dict[str, Any]]] = []
        sup: Any = object.__new__(TeamSupervisor)
        sup._hooks_fresh = set()
        sup._log = lambda e, k: self.events.append((e, k))
        sup.launcher = SimpleNamespace(pipeline_truth=truth)
        self.sup = sup


def repo(tmp_path: Path, name: str = "team-repo") -> Path:
    r = tmp_path / name
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    return r


def team(r: Path, slug: str = "ulm") -> Any:
    return SimpleNamespace(slug=slug, home_dir=str(r))


def hooks(r: Path) -> Path:
    return r / ".git" / "hooks"


def test_a_team_repository_without_the_hooks_gets_them_once_and_unchanged_ones_are_not_touched(
    tmp_path,
):
    r = repo(tmp_path)
    rig = Rig()
    assert launcher.git_hooks_behind(r) == list(launcher.GIT_HOOK_NAMES)
    rig.sup.refresh_hooks(team(r))
    for name in launcher.GIT_HOOK_NAMES:
        assert (hooks(r) / name).read_bytes() == SRC.read_bytes()
        assert os.access(hooks(r) / name, os.X_OK)
    assert [e for e, _ in rig.events] == ["git_hooks_installed"]
    assert launcher.git_hooks_behind(r) == []
    stamp = {n: (hooks(r) / n).stat().st_mtime_ns for n in launcher.GIT_HOOK_NAMES}
    again = Rig()  # the next supervisor start: current, so nothing is written and nothing is said
    again.sup.refresh_hooks(team(r))
    assert again.events == []
    assert stamp == {n: (hooks(r) / n).stat().st_mtime_ns for n in launcher.GIT_HOOK_NAMES}
    assert launcher.install_git_hooks(r) == []


def test_nothing_is_installed_while_the_hub_has_the_pipeline_off_or_for_a_folder_that_is_no_repository(
    tmp_path,
):
    r = repo(tmp_path)
    Rig(truth=False).sup.refresh_hooks(team(r))
    assert launcher.git_hooks_behind(r) == list(launcher.GIT_HOOK_NAMES)  # still none
    plain = tmp_path / "plain"
    plain.mkdir()
    rig = Rig()
    rig.sup.refresh_hooks(team(plain, "plain"))
    assert rig.events == [] and not (plain / ".git").exists()


def test_a_hook_that_is_not_ours_is_left_alone_and_the_rest_are_installed(tmp_path):
    r = repo(tmp_path)
    (hooks(r) / "post-commit").write_text("#!/bin/sh\necho theirs\n")
    rig = Rig()
    rig.sup.refresh_hooks(team(r))
    assert (hooks(r) / "post-commit").read_text() == "#!/bin/sh\necho theirs\n"
    assert (hooks(r) / "post-merge").read_bytes() == SRC.read_bytes()
    (event,) = [k for e, k in rig.events if e == "git_hooks_installed"]
    assert event["still_behind"] == ["post-commit"]  # said, so someone can look


def test_a_commit_in_a_team_repository_with_the_hooks_is_never_refused(tmp_path):
    """Binding is active (post-commit), the commit gate is observe: no token, an unreachable hub or no card never stops git."""
    r = repo(tmp_path)
    Rig().sup.refresh_hooks(team(r))
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUB_")} | {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }  # fmt: skip
    (r / "a").write_text("x")
    subprocess.run(["git", "-C", str(r), "add", "a"], check=True)
    done = subprocess.run(
        ["git", "-C", str(r), "commit", "-q", "-m", "a commit that names no card"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr


def test_the_hub_starts_every_gate_in_observe():
    from hub.gates import service

    assert (
        service.DEFAULT_MODE == "observe"
    )  # card_commit included: the commit gate refuses nothing until switched


def test_every_supervision_pass_looks_after_the_hooks_for_every_team_not_only_for_one_whose_window_opens(
    tmp_path,
):
    """The wiring: supervise() reaches refresh_hooks for an adopted (running) team before anything else can stop it."""
    r = repo(tmp_path)
    rig = Rig()
    sup: Any = rig.sup
    sup._bin_fresh = set()
    sup._brain_said = {}
    sup.refresh_bin = lambda spec: None

    class Stop(Exception):
        pass

    def stop(*_a):
        raise Stop

    sup.check_identity = stop
    spec = SimpleNamespace(slug="ulm", home_dir=str(r), adopted=True)
    try:
        sup.supervise(spec, "stopped", None, 0.0)
    except Stop:
        pass
    assert launcher.git_hooks_behind(r) == []


def test_a_hooks_folder_inside_the_working_tree_is_left_alone_and_said(tmp_path):
    r = repo(tmp_path)
    (r / ".husky").mkdir()
    subprocess.run(["git", "-C", str(r), "config", "core.hooksPath", ".husky"], check=True)
    rig = Rig()
    rig.sup.refresh_hooks(team(r))
    assert list((r / ".husky").iterdir()) == []  # nothing landed as untracked files
    assert [e for e, _ in rig.events] == ["git_hooks_skipped"]
    assert launcher.install_git_hooks(r) == []


def test_a_commit_that_names_its_card_in_the_subject_binds_in_both_written_forms():
    """hub-card's reader finds `(card <id>)` and `(<id>)` in the subject; an id only in the body binds nothing."""
    from hub_teams.assets import hub_card

    cid = "01M91PC615AD6HQ67M0YQPA8GR"
    assert hub_card.cards_in(f"Phone app: a thing (card {cid})") == [cid]
    assert hub_card.cards_in(f"Phone app: a thing ({cid})") == [cid]
    assert hub_card.cards_in(f"A thing\n\ncard: {cid}") == [cid]
    assert hub_card.cards_in(f"A thing\n\nsee {cid} for why") == []
