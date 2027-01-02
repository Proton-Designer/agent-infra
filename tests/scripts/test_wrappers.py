"""TASK-068: every scripts/*.sh wrapper starts from ANY working directory, and every script that imports the repo's own
packages can find them (`uv run python scripts/x.py` puts scripts/, not the repo, on sys.path: oauth-smoke.sh died with
ModuleNotFoundError: hub on its first live run)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
REPO_PACKAGES = {"hub", "workers", "brain", "ops", "hub_node", "integrations"}
# wrappers that run a python script, with the env they need to get past their own token checks, and a harmless argument
WRAPPERS = {
    "demo-resume.sh": ["--help"],
    "console-qa.sh": ["--help"],
    "demo-phase3.sh": ["--help"],
    "selftest-task.sh": ["--help"],
    "outside-test.sh": ["--help"],
    "oauth-smoke.sh": ["--help"],
    "drill-backup.sh": ["--help"],
    "dod-check.sh": ["--help"],
    "staging-smoke.sh": ["--help"],
    "final-proof.sh": ["--help"],
    "rules-proof.sh": ["--help"],
}
ENV = {"HUB_TOKEN_ADMIN": "x", "HUB_TOKEN_OUTSIDE": "x"}


def run(
    argv: list[str], cwd: Path, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **ENV, **(extra or {})}
    env.pop("PYTHONPATH", None)  # the point: the wrapper must not rely on the caller's environment
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


# python-using wrappers NOT run here: they need real services, a launchd domain or sudo, and are covered by their own tests
OTHER = {
    "brain-dev.sh",
    "hub-dev.sh",
    "librarian.sh",  # TASK-168: runs hub_teams.librarian_compact each watchdog tick; tests/scripts/test_librarian.py covers it
    "drill-neo4j.sh",
    "drill-restart.sh",
    "prod.sh",
    "selftest.sh",
    "weekly-drills.sh",  # SELFTEST-EXERCISE: runs real drills; tests/scripts/test_selftest_weekly.py runs it against fake drills
    "weekly-probe.sh",  # DMs live agents; tests/scripts/test_selftest_weekly.py covers selftest_weekly.py against a fake hub
    "setup-claude-mcp.sh",  # no --help, and it changes account settings: tests/scripts/test_setup_claude_mcp.py
    "setup-linux.sh",  # needs apt, systemd and a hub: tests/scripts/test_setup_linux.py runs it against fakes
    "setup-macbook.sh",  # needs a Keychain, launchd and a hub: tests/scripts/test_setup_macbook.py runs it against fakes
    "redteam-due.sh",  # runs uv run python scripts/redteam_due.py; tested in test_redteam_due.py + test_selftest.py
    "tailscale-expose.sh",
    "team-task.sh",  # TASK-188: needs a hub and the caller's token; tests/scripts/test_team_task.py runs it against a fake hub
    "keeper.sh",  # finds its own Python; tests/scripts/test_keeper_sh.py
    "heartbeat.sh",  # runs none: it only names run/say/keeper-python.txt; tests/scripts/test_heartbeat.py
}


@pytest.mark.guard
def test_every_python_wrapper_is_either_tested_here_or_listed_as_other():
    """A new scripts/*.sh that runs python must be added to WRAPPERS (or consciously to OTHER)."""
    shells = {p.name for p in SCRIPTS.glob("*.sh") if re.search(r"\bpython3?\b", p.read_text())}
    assert shells == set(WRAPPERS) | OTHER, shells ^ (set(WRAPPERS) | OTHER)


@pytest.mark.parametrize("name", sorted(WRAPPERS))
def test_wrapper_prints_help_from_another_working_directory(name, tmp_path):
    p = run([str(SCRIPTS / name), *WRAPPERS[name]], tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "usage" in (p.stdout + p.stderr).lower()
    assert "ModuleNotFoundError" not in p.stderr


def test_oauth_smoke_wrapper_reaches_the_hub_imports_from_another_working_directory(tmp_path):
    """--help never touches `import hub`; this run does (tool_sets) and stops at the missing database with exit 2."""
    p = run(
        [
            str(SCRIPTS / "oauth-smoke.sh"),
            "--base",
            "https://x.example.org",
            "--db",
            str(tmp_path / "none.db"),
        ],
        tmp_path,
    )
    assert p.returncode == 2 and "hub database not found" in p.stderr, p.stdout + p.stderr
    assert "ModuleNotFoundError" not in p.stderr


def test_the_python_entry_point_also_works_without_the_wrapper(tmp_path):
    """Run directly (no PYTHONPATH export from the wrapper): the script puts the repo on sys.path itself."""
    p = run(
        [
            "uv",
            "run",
            "--project",
            str(ROOT),
            "python",
            str(SCRIPTS / "oauth_smoke.py"),
            "--base",
            "https://x.example.org",
            "--db",
            str(tmp_path / "none.db"),
        ],
        tmp_path,
    )
    assert p.returncode == 2 and "hub database not found" in p.stderr, p.stdout + p.stderr


def _imports_repo_packages(tree: ast.AST) -> set[str]:
    found = set()
    for node in ast.walk(tree):  # includes imports inside functions (the lazy ones are what bit us)
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found & REPO_PACKAGES


def scripts_importing_the_repo() -> list[Path]:
    out = []
    for p in sorted(SCRIPTS.glob("*.py")):
        if _imports_repo_packages(ast.parse(p.read_text())):
            out.append(p)
    return out


@pytest.mark.guard
@pytest.mark.parametrize("path", scripts_importing_the_repo(), ids=lambda p: p.name)
def test_a_script_that_imports_repo_packages_puts_the_repo_on_sys_path(path):
    src = path.read_text()
    assert re.search(r"sys\.path\.insert\(\s*0\s*,", src), (
        f"{path.name} imports repo packages but never adds the repo root to sys.path"
    )


@pytest.mark.guard
def test_the_guard_can_fail():
    """Positive control for the AST guard: a synthetic script with a lazy `import hub` and no sys.path line is flagged."""
    src = "def f():\n    from hub.mcp import tools\n"
    assert _imports_repo_packages(ast.parse(src)) == {"hub"} and not re.search(
        r"sys\.path\.insert", src
    )
