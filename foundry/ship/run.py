"""merge -> make check -> deploy, the lead's sequence. The check is skipped, and the step line says so, when the merged tree is exactly
one a full `make check` already passed (agent-job remembers it by git tree hash) or when the merge changed only docs (every path under docs/, adr/, research/, audit/ or board/: a *.md elsewhere is runtime).
It only moves forward: a conflicting merge is aborted, and after a failed
check or deploy it stops and says what is on main and what is live. Nothing is reset, forced or retried. After a full success
the worktree whose head was shipped is removed, if removing it loses nothing.
After the check and before the deploy it tells the hub, which records the ship as the lead's review of the card ("reviewed by shipping"),
so that the deploy completes the card. The hub decides whether it counts; no answer from it ever stops a ship."""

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


def _agent_job(repo: str) -> list[str] | None:
    """The agent-job to ask about passed trees: the repo's team copy, else the checkout's own file; None when there is neither."""
    for path in (Path(repo, ".agent-team", "bin", "agent-job"), Path(repo, "hub_teams", "jobs.py")):
        if path.is_file():
            return [sys.executable, str(path)]
    return None


def _green(repo: str, tree: str) -> str | None:
    """Who and when, if this exact tree already passed a full check; None when unknown, older tool, or not recorded."""
    argv = _agent_job(repo)
    if argv is None:
        return None
    try:
        done = subprocess.run(
            [*argv, "pass", "check", tree], capture_output=True, text=True, timeout=20, check=False
        )
        got = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if not isinstance(got, dict):
        return None
    return f"by {got.get('who', '?')} in {got.get('where', '?')}"


DOC_DIRS = ("docs/", "adr/", "research/", "audit/", "board/")


def _docs_only(repo: str, head: str) -> bool:
    """The merge changed docs only: every path is under docs/, adr/, research/, audit/ or board/. A Markdown file anywhere else is
    RUNTIME (plugin skills/*/SKILL.md served over MCP, templates/*.md parsed by tests, a live prompt such as integrations/librarian/
    CLAUDE.md, CLAUDE.md itself) and is checked. An empty change is not docs-only."""
    done = _git(repo, "diff", "--name-only", f"{head}^1", head)
    names = [n for n in done.stdout.splitlines() if n]
    return done.returncode == 0 and bool(names) and all(n.startswith(DOC_DIRS) for n in names)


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


def _reviewed(card: str, sha: str) -> str:
    """What the hub says about the ship as a review of the card. Never a failure of the ship: a hub that is older, down or refuses is
    named, and the card then waits for its reviewer as before."""
    try:
        from hubkit import ApiError, Hub

        try:
            got = Hub().request("POST", f"/v1/tasks/{card}/shipped", {"sha": sha})
            return f"card: {got['line']}"
        except ApiError as e:
            detail = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
            why = str(detail or f"it answered {e.status}")[:200]
            if e.status == 404 and why == "Not Found":
                why = "this hub does not record it yet"
            elif e.status == 0:
                why = "the hub did not answer"
    except Exception as e:  # noqa: BLE001  the work is merged and checked: nothing here may stop the deploy
        why = f"no usable answer ({type(e).__name__})"
    return f"card: not recorded as reviewed by shipping: {why}. If a review was asked for, it still needs that verdict"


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
                "tell the hub: your ship is your review of the card, if you did not write it",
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
        tree = _out(repo, "rev-parse", "HEAD^{tree}")
        for name, kind, command in (("check", "test", check), ("deploy", "deploy", deploy)):
            log = logs / f"ship-{name}.log"
            if name == "deploy":  # before it: the deploy is what completes an approved card
                steps.append(_reviewed(card, sha))
            if name == "check":
                if _docs_only(repo, head):
                    steps.append(
                        "check skipped: the merge changed only docs (no code to lint or test)"
                    )
                    continue
                if (passed := _green(repo, tree)) is not None:
                    steps.append(
                        f"check skipped: tree {tree[:12]} already passed a full make check ({passed})"
                    )
                    continue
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
