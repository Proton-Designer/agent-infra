"""Team teardown (TASK-151 gap found by eng1's verify): archive and delete, as a run of visible steps, idempotent, safe to kill and retry.

archive  = stop the team, revoke every member agent on the hub (hub:provision, only agents this identity created), delete their Keychain
           items, move `<home>/.agent-team/` to `<home>/.agent-team.archived-<date>/` (charter and history survive), take the managed block
           out of the home's CLAUDE.md, and drop the team from the host supervisor. The hub marks the team `archived` (finish_run).
delete   = archive, then OPTIONALLY remove the team home. Only when (a) `confirm` is set, (b) provisioning created the directory (marker
           file in the charter), (c) it is strictly inside an allowed root (not a root itself, no symlink escape), (d) no git repo in it has
           unpushed or uncommitted work (changes, stashes, commits not on the upstream). It is MOVED to the Trash, never rmtree'd.
           Otherwise the `delete` step says why it was skipped and the archive stands.

Order matters for retries: the registry entry (which names the members) is dropped LAST, so a run killed at any point is simply run again
and converges: a revoke that finds the agent gone (404), a Keychain item that is missing, a directory already moved are all "done". A member the hub says has moved to another team
(409 "moved") keeps its identity and its Keychain item.
Steps reported to provision_runs: stop revoke keychain charter [delete] supervisor. Detail strings never carry tokens or message text.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from hub_teams import charter, launcher
from hub_teams.api import ApiError, HubApi
from hub_teams.provision import Outcome, StepFailed
from hub_teams.registry import Registry
from hub_teams.secrets import SecretStore
from hub_teams.spec import SpecError, TeamSpec, allowed_roots, parse_spec, spec_dict_from_hub

ARCHIVE_PREFIX = ".agent-team.archived-"
CREATED_MARKER = charter.CREATED_MARKER
STEPS = ("stop", "revoke", "keychain", "charter", "delete", "supervisor")


def archived_dirs(home: Path) -> list[Path]:
    """Oldest first: by date, then the -n of a second archive on that day (-10 after -2)."""

    def when(p: Path) -> tuple[str, int]:
        date, _, n = p.name.removeprefix(ARCHIVE_PREFIX).partition("-")
        return date, int(n) if n.isdigit() else 0

    return sorted((p for p in home.glob(ARCHIVE_PREFIX + "*") if p.is_dir()), key=when)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30
    )


def _git_unsafe(home: Path) -> str:
    """'<repo>: <why>' for the first git repo under `home` (depth <= 3) whose work exists only here: uncommitted or untracked changes,
    stashes, commits not on its upstream, or commits with no upstream at all. '' when every repo is fully pushed and clean."""
    for g in list(home.glob(".git")) + list(home.glob("*/.git")) + list(home.glob("*/*/.git")):
        repo = g.parent
        name = str(repo.relative_to(home)) or "."
        st = _git(repo, "status", "--porcelain")
        if st.returncode != 0:
            return f"{name}: git status failed"
        if st.stdout.strip():
            return f"{name}: uncommitted or untracked changes"
        if _git(repo, "stash", "list").stdout.strip():
            return f"{name}: stashed changes"
        if _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
            continue  # no commits at all: nothing to lose
        ahead = _git(repo, "rev-list", "--count", "@{u}..HEAD")
        if ahead.returncode != 0:
            return f"{name}: commits with no upstream branch"
        if ahead.stdout.strip() != "0":
            return f"{name}: {ahead.stdout.strip()} commit(s) not pushed"
    return ""


def trash_dir() -> Path:
    return Path(os.environ.get("TEAMS_TRASH_DIR") or "~/.Trash").expanduser()


class Teardown:
    def __init__(
        self,
        api: HubApi,
        store: SecretStore,
        team_launcher: launcher.TeamLauncher,
        registry: Registry,
        roots: tuple[Path, ...] | None = None,
        stop: Callable[[TeamSpec], None] | None = None,
        today: Callable[[], str] = lambda: datetime.now().strftime("%Y%m%d"),
        log: Callable[[str], None] = lambda s: None,
    ):
        self.api, self.store, self.launcher, self.registry = api, store, team_launcher, registry
        self.roots = roots if roots is not None else allowed_roots()
        self.stop = stop or team_launcher.stop
        self.today, self.log = today, log

    # ---- reporting (rid None = a local run with no hub run to report to)
    def _step(self, rid: str | None, name: str, state: str, detail: str = "") -> None:
        if rid is None:
            return
        try:
            self.api.step(rid, name, state, detail)
        except ApiError as e:
            self.log(f"step report failed ({name}/{state}): {e}")

    def _run_step(self, rid: str | None, name: str, fn: Callable[[], str]) -> str:
        self._step(rid, name, "running")
        try:
            detail = fn() or ""
        except StepFailed as e:
            self._step(rid, name, "failed", e.detail)
            raise
        except ApiError as e:
            d = f"hub {e.status} {e.code}: {e.message}".strip()
            self._step(rid, name, "failed", d)
            raise StepFailed(name, d) from e
        except Exception as e:  # noqa: BLE001  one clear line, never a traceback or a secret
            d = f"{type(e).__name__}: {str(e)[:200]}"
            self._step(rid, name, "failed", d)
            raise StepFailed(name, d) from e
        self._step(rid, name, "ok", detail)
        return detail

    # ---- which team
    def _spec(self, slug: str, payload: dict[str, Any] | None) -> TeamSpec | None:
        loaded = self.registry.load(slug)
        if loaded is not None:
            return loaded[0]
        if payload:
            try:
                d = spec_dict_from_hub(payload, [])
                if d.get("members"):
                    return parse_spec(d, self.roots)
            except SpecError:
                return None
        return None

    # ---- the steps
    def _stop(self, spec: TeamSpec) -> str:
        # "archived" = the supervisor leaves the team alone (no restarts mid-teardown). A repeat run may have only the hub's spec.
        if self.registry.status(spec.slug) is not None:
            self.registry.set_status(spec.slug, "archived")
        self.stop(spec)
        return "members stopped"

    def _revoke(self, spec: TeamSpec, moved: set[str]) -> str:
        done = gone = 0
        for m in spec.members:
            try:
                self.api.revoke_agent(m.agent_id)
                done += 1
            except ApiError as e:
                if e.status == 409 and e.code == "moved":
                    moved.add(m.agent_id)  # it is another team's now: not ours to end
                    continue
                if e.status != 404:
                    raise
                gone += 1  # already revoked (an earlier, interrupted run)
        there = f", moved to another team {len(moved)}" if moved else ""
        return f"revoked {done}, already gone {gone}{there}"

    def _keychain(self, spec: TeamSpec, moved: set[str]) -> str:
        """A moved member's item stays: it is the token that member runs with in its new team."""
        mine = [m for m in spec.members if m.agent_id not in moved]
        for m in mine:
            self.store.delete(m.agent_id)
        return f"{len(mine)} Keychain items removed"

    def _charter(self, spec: TeamSpec) -> str:
        home, src = spec.home_dir, spec.team_dir
        note = ""
        if src.is_dir():
            n = 1
            dest = home / f"{ARCHIVE_PREFIX}{self.today()}"
            while dest.exists():
                n += 1
                dest = home / f"{ARCHIVE_PREFIX}{self.today()}-{n}"
            src.rename(dest)
            note = f"charter kept in {dest.name}"
        elif kept := archived_dirs(home):  # a retried run: name the folder, the team page shows it
            note = f"charter kept in {kept[-1].name}"
        else:
            note = "no charter directory"
        if charter.remove_managed_block(home / "CLAUDE.md"):
            note += "; CLAUDE.md block removed"
        return note

    def _supervisor(self, spec: TeamSpec) -> str:
        self.registry.remove(spec.slug)
        return "removed from the host supervisor"

    def _delete(self, spec: TeamSpec, confirm: bool) -> str:
        """Returns a detail starting with 'skipped:' when it declines (not a failure: the archive stands)."""
        if not confirm:
            return "skipped: delete needs the explicit confirm flag; the home directory was kept"
        home = spec.home_dir
        if not home.exists():
            return "home directory already gone"
        real = home.resolve()
        roots = [r.resolve() for r in self.roots]
        if home.is_symlink() or real in roots or not any(r in real.parents for r in roots):
            return (
                "skipped: home is a symlink, an allowed root itself, or outside the allowed roots"
            )
        if not any((a / CREATED_MARKER).exists() for a in archived_dirs(home)):
            return "skipped: this directory was not created by provisioning, so it is kept"
        unsafe = _git_unsafe(home)
        if unsafe:
            return f"skipped: work that exists only here ({unsafe}); push or discard it first"
        # Not rmtree: the directory goes to the Trash (recoverable), under a unique name.
        trash = trash_dir()
        trash.mkdir(parents=True, exist_ok=True)
        dest = trash / f"{real.name}-teamdelete-{self.today()}"
        n = 1
        while dest.exists():
            n += 1
            dest = trash / f"{real.name}-teamdelete-{self.today()}-{n}"
        shutil.move(str(real), str(dest))
        return f"moved {real.name} to the Trash ({dest.name})"

    # ---- the run
    def run(
        self,
        rid: str | None,
        slug: str,
        payload: dict[str, Any] | None = None,
        delete: bool = False,
        confirm: bool = False,
    ) -> Outcome:
        spec = self._spec(slug, payload)
        if spec is None:
            self._step(rid, "stop", "ok", "nothing left on this host for this team")
            return Outcome(True, "", "nothing left on this host for this team")
        moved: set[str] = set()  # the hub says so at each run's revoke, which comes before keychain
        try:
            self._run_step(rid, "stop", lambda: self._stop(spec))
            self._run_step(rid, "revoke", lambda: self._revoke(spec, moved))
            self._run_step(rid, "keychain", lambda: self._keychain(spec, moved))
            self._run_step(rid, "charter", lambda: self._charter(spec))
            if delete:
                self._run_step(rid, "delete", lambda: self._delete(spec, confirm))
            self._run_step(
                rid, "supervisor", lambda: self._supervisor(spec)
            )  # last: a killed run still knows its members
        except StepFailed as e:
            return Outcome(False, e.step, e.detail)
        return Outcome(True)
