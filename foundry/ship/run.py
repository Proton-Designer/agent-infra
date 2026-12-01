"""merge -> make check -> deploy, the lead's sequence. It only moves forward: a conflicting merge is aborted, and after a failed
check or deploy it stops and says what is on main and what is live. Nothing is reset, forced or retried. After a full success
the worktree whose head was shipped is removed, if removing it loses nothing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import worktrees  # this folder's own file, so the approval hash covers it

# the check and the deploy get neither the runner's import path (the tests could import another checkout's code) nor the
# caller's hub token and session; the merge keeps them, for its git hooks
NOT_FOR_STEPS = (
    "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "HUB_TOKEN", "HUB_TOKEN_FILE", "CLAUDE_CODE_SESSION_ID", "NEO4J_TEST_URI",
    "FOUNDRY_SCRIPTS", "FOUNDRY_STATE",
)  # fmt: skip


class Stop(Exception):
    pass


def _git(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def _out(repo: str, *args: str) -> str:
    done = _git(repo, *args)
    if done.returncode:
        raise Stop(f"git {args[0]} failed: {done.stderr.strip()[:200]}")
    return done.stdout.strip()


def _job(repo: str, kind: str, command: list[str]) -> list[str]:
    queue = Path(repo, ".agent-team", "bin", "agent-job")
    return [str(queue), kind, "--", *command] if queue.is_file() else command


def _step(repo: str, kind: str, command: list[str], log: Path) -> bool:
    env = {k: v for k, v in os.environ.items() if k not in NOT_FOR_STEPS}
    env["JARVIS_MUTE"] = "1"
    # agent-job still records the step's exit for the caller's session, which the step itself does not get. Only a copy of
    # agent-job that knows the variable (and so removes it) is given it: an older one would pass it on to the step
    env.pop("AGENT_JOBS_SESSION", None)
    argv = _job(repo, kind, command)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid and argv != command and "AGENT_JOBS_SESSION" in Path(argv[0]).read_text():
        env["AGENT_JOBS_SESSION"] = sid
    with log.open("w") as out:
        return subprocess.run(
            argv, cwd=repo, env=env, stdout=out, stderr=subprocess.STDOUT, check=False
        ).returncode == 0  # fmt: skip


def _tidy(repo: str, sha: str) -> list[str]:
    """Remove the card's worktree: the one whose head is the shipped commit. Never a failure of the ship itself."""
    try:
        found = worktrees.listed(Path(repo))
        mine = [w for w in found if w.head == sha]
        busy = worktrees.busy_paths() if mine else set()
        out = []
        for wt in mine:
            why = worktrees.kept_because(wt, found, busy) or worktrees.remove(Path(repo), wt)
            out.append(f"kept worktree {wt.path.name}: {why}" if why else f"removed worktree {wt.path.name}")  # fmt: skip
        return out
    except OSError as e:
        return [f"worktree cleanup skipped: {str(e)[:120]}"]


def ship(given: dict[str, Any]) -> dict[str, Any]:
    repo, card = str(Path(given["repo"]).resolve()), given["card"]
    steps: list[str] = []
    try:
        if _out(repo, "symbolic-ref", "--short", "HEAD") != "main":
            raise Stop("the repository is not on main")
        if _out(repo, "status", "--porcelain", "--untracked-files=no"):
            raise Stop("there are uncommitted changes on main")
        sha = _out(repo, "rev-parse", "--verify", f"{given['sha']}^{{commit}}")
        if _git(repo, "merge-base", "--is-ancestor", sha, "HEAD").returncode == 0:
            raise Stop(f"{sha[:12]} is already on main")
        title = " ".join(
            (given.get("title") or _out(repo, "log", "-1", "--format=%s", sha)).split()
        )
        message = f"Merge {title}\n\ncard: {card}"
        check, deploy = ["make", "check"], ["./scripts/prod.sh", "deploy"]
        if not given.get("execute"):
            steps = [
                f"git merge --no-ff {sha[:12]} ({title[:80]}; card: {card})",
                " ".join(check),
                " ".join(deploy),
            ]
            return {
                "ok": True,
                "line": "dry run: nothing was changed (execute: true to ship)",
                "steps": steps,
            }
        merged = _git(repo, "merge", "--no-ff", "-m", message, sha)
        if merged.returncode:
            _git(repo, "merge", "--abort")
            raise Stop(
                f"the merge did not go through and was aborted: {(merged.stdout + merged.stderr).strip()[-200:]}"
            )
        head = _out(repo, "rev-parse", "HEAD")
        steps.append(f"merged {sha[:12]} as {head[:12]}")
        logs = Path(_out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        for name, kind, command in (("check", "test", check), ("deploy", "deploy", deploy)):
            log = logs / f"ship-{name}.log"
            if not _step(repo, kind, command, log):
                live = (
                    "NOT deployed"
                    if name == "check"
                    else "deploy FAILED: look before doing anything"
                )
                raise Stop(f"{name} failed ({log}): {head[:12]} is on main, {live}")
            steps.append(f"{name} passed")
        steps += _tidy(repo, sha)
        return {"ok": True, "line": f"shipped {head[:12]} for card {card}", "steps": steps}
    except Stop as e:
        return {"ok": False, "line": str(e), "steps": steps}


if __name__ == "__main__":
    print(json.dumps(ship(json.load(sys.stdin))))
