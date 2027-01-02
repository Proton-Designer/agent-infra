"""AGENT-HOMES: one approval from Ayman, then his always-on agents start in their own folders without a question. Throwaway
homes and config folders, a fake tmux and claude: no real config, account or session is touched."""

from __future__ import annotations

import json
import os
import pty
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hub_teams import accounts, agent_homes
from tests.hub_teams import test_identity as kept
from tests.scripts.test_claude_account import REPO, Box
from tests.scripts.test_librarian import Rig

SCRIPT = str(REPO / "scripts" / "claude_account.py")
HINT = "\n Enter to confirm · Esc to cancel\n"
# the screen that stopped the librarian, word for word (Claude Code 2.1.358, 30 Dec 2026)
CHROME = """  Claude in Chrome extension detected
  Claude will use your Chrome browser by default — navigating sites, filling forms, and capturing screenshots in your existing session.
  This session is in Auto mode, which checks routine browser actions — you are only prompted when it is unsure. Turn browser tools off for future sessions with /chrome.
  ❯ No, keep browser tools off
    Yes, use my browser
  enter to confirm · esc to keep browser tools off
"""


def approve(home: Path, say: str, **extra: str) -> tuple[int, str]:
    """Run approve-agents on a real terminal of its own (a pty) and type `say`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "LIBRARIAN", "ORCH"))}
    env |= {"HOME": str(home)} | extra
    main, side = pty.openpty()
    p = subprocess.Popen(
        [sys.executable, SCRIPT, "approve-agents"], stdin=side, stdout=side, stderr=side, env=env
    )
    os.close(side)
    os.write(main, f"{say}\n".encode())
    out = b""
    while True:
        try:
            got = os.read(main, 4096)
        except OSError:
            break
        if not got:
            break
        out += got
    os.close(main)
    return p.wait(timeout=30), out.decode()


def given(home: Path) -> Path:
    return home / ".agent-infra" / "agents-approved"


@pytest.mark.guard
def test_every_service_has_a_home_or_a_reason_and_bypass_is_the_orchestrator_alone():
    assert set(accounts.SERVICES) == set(accounts.HOMES) | set(accounts.HEADLESS)
    assert not set(accounts.HOMES) & set(accounts.HEADLESS)
    assert accounts.BYPASS == ("jarvis-orch",)


@pytest.mark.guard
def test_every_other_first_run_question_has_a_launch_setting_that_answers_it():
    """librarian: what is below. jarvis-orch is launched from the Jarvis repo: its supervisor answers trust, bypass, new MCP
    servers and development channels, and it passes --chrome itself."""
    sh = (REPO / "scripts" / "librarian.sh").read_text()
    lib = REPO / "integrations" / "librarian"
    names = set(json.loads((lib / "mcp.json").read_text())["mcpServers"])
    listed = set(json.loads((lib / "settings.json").read_text())["enabledMcpjsonServers"])
    answers = {
        "folder trust": "homes trust librarian" in sh,  # the approval
        "Claude in Chrome": sh.count('"${flags[@]}"') == 2 and "flags=(--no-chrome)" in sh,
        "new MCP servers": names <= listed,
        "development channels": "--dangerously-load-development-channels" not in sh,
        "bypass permissions": "bypassPermissions" not in sh and "dangerously-skip" not in sh,
    }
    assert set(answers) == {name for _, name in agent_homes.QUESTIONS}
    assert all(answers.values()), answers


def test_only_his_typed_yes_on_a_terminal_writes_the_approval(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    r = subprocess.run(
        [sys.executable, SCRIPT, "approve-agents"],
        input="yes\n", env=env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert r.returncode == 1 and "only Ayman" in r.stdout and not given(tmp_path).exists()
    code, out = approve(tmp_path, "yes", CLAUDECODE="1")
    assert code == 1 and "only Ayman" in out and not given(tmp_path).exists()
    code, out = approve(tmp_path, "y")
    assert code == 1 and "nothing was written" in out and not given(tmp_path).exists()
    code, out = approve(tmp_path, "yes")
    assert code == 0, out
    for words in (
        "librarian starts trusted in",
        "jarvis-orch only",
        "added later",
        "not your home",
    ):
        assert words in out, out
    assert "with or without this approval" in out, out
    assert given(tmp_path).read_text().startswith("approved ")
    assert given(tmp_path).stat().st_mode & 0o777 == 0o600


def test_it_covers_the_homes_the_code_names_and_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    lib = tmp_path / accounts.HOMES["librarian"]
    other = tmp_path / "elsewhere"
    for d in (lib, other):
        d.mkdir(parents=True)
    assert not accounts.covers("librarian", lib)
    given(tmp_path).write_text("approved today\n")
    assert accounts.covers("librarian", lib)
    assert not accounts.covers("librarian", other)  # an environment override
    assert not accounts.covers("librarian", tmp_path)
    assert not accounts.covers("jarvis-haiku", lib) and not accounts.covers("new-one", lib)
    lib.rmdir()
    lib.symlink_to(other)
    assert not accounts.covers("librarian", lib)  # a link to another folder is not the home


def test_check_and_use_name_the_one_command_and_stop_no_more_once_it_is_given(tmp_path):
    box = Box(tmp_path)
    box.ready()
    box.put(box.second / ".claude.json", {})
    box.put(box.home / ".claude.json", {})
    for service in ("librarian", "jarvis-orch"):
        out = box.run("check", service, str(box.second)).stdout
        assert "approve-agents once" in out and "accept, leave" not in out, out
    assert "no approval" in box.run("status").stdout
    given(box.home).write_text("approved today\n")
    for service in ("librarian", "jarvis-orch"):
        r = box.run("check", service, str(box.second))
        assert r.returncode == 0 and "NOT READY" not in r.stdout, r.stdout
        assert "the launch sets that" in r.stdout
    assert "the launch answers it" in r.stdout
    assert "agent homes: approved today" in box.run("status").stdout
    moved = box.run("check", "librarian", str(box.second), LIBRARIAN_DIR=str(tmp_path))
    assert "covers only the folders the code names" in moved.stdout and moved.returncode == 1
    back = box.run("revoke-agents")
    assert back.returncode == 0 and not given(box.home).exists()
    assert "with or without this approval" in back.stdout
    assert box.run("check", "librarian", str(box.second)).returncode == 1


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.instructions()
    return r


def trusted(config: Path) -> list[str]:
    try:
        projects = json.loads(config.read_text())["projects"]
    except (OSError, ValueError, KeyError):
        return []
    return [k for k, v in projects.items() if v.get("hasTrustDialogAccepted")]


@pytest.mark.parametrize("moved", [False, True])
def test_the_librarian_starts_trusted_on_the_account_it_is_on_only_with_the_approval(rig, moved):
    config = rig.home / ".claude.json"
    if moved:
        second = rig.home / ".claude-b"
        second.mkdir()
        (rig.home / ".agent-infra" / "claude-accounts").write_text(f"librarian={second}\n")
        config = second / ".claude.json"
    r = rig.lib("ensure")
    assert r.returncode == 0 and not config.exists(), r.stdout + r.stderr  # as before
    assert "--no-chrome" in rig.starts()[0]
    rig.lib("stop")
    given(rig.home).write_text("approved today\n")
    r = rig.lib("ensure")
    assert r.returncode == 0, r.stdout + r.stderr
    assert trusted(config) == [os.path.realpath(rig.dir)]
    assert len(rig.starts()) == 2 and "--no-chrome" in rig.starts()[1]


def test_a_busy_config_waits_for_the_next_check_instead_of_starting_untrusted(rig):
    given(rig.home).write_text("approved today\n")
    lock = rig.home / ".claude.json.lock"
    lock.mkdir()  # Claude Code is writing
    r = rig.lib("ensure")
    assert r.returncode == 0 and "busy" in r.stdout and not rig.starts(), r.stdout + r.stderr
    lock.rmdir()
    assert rig.lib("ensure").returncode == 0 and len(rig.starts()) == 1


def test_a_session_stopped_at_a_question_is_named_by_status_and_noted_for_the_hub(rig):
    rig.lib("ensure")
    pane = rig.ft / "pane"
    pane.write_text(CHROME)
    r = rig.lib("status")
    assert r.returncode == 1 and "stopped at a startup question (Claude in Chrome)" in r.stdout
    assert agent_homes.stopped_at(rig.dir) == "Claude in Chrome"
    assert "startup question" in rig.lib("ensure").stdout
    rig.lib("stop")
    assert not agent_homes.stopped_at(rig.dir)
    rig.lib("ensure")
    pane.write_text("some words\n❯ \n  ? for shortcuts\n")
    r = rig.lib("status")
    assert r.returncode == 0 and "running" in r.stdout and not agent_homes.stopped_at(rig.dir)


def wrapped(screen: str, width: int) -> str:
    """As a narrower pane shows it."""
    return "\n".join(
        part for line in screen.splitlines() for part in textwrap.wrap(line, width) or [""]
    )


def test_the_real_dialogs_are_named_also_in_a_narrow_pane():
    ask = agent_homes.startup_question
    assert ask(CHROME) == ask(wrapped(CHROME, 80)) == "Claude in Chrome"
    for width in (40, 20, 12):  # whatever it is called there, it is not silent
        assert ask(wrapped(CHROME, width)) != "", width
    # the texts the launcher's tests keep (captured or as Claude Code writes them)
    assert ask(kept.TRUST) == "folder trust"
    assert ask(kept.BYPASS) == "bypass permissions"
    assert ask(kept.MCP) == "new MCP servers"
    assert ask(kept.CHANNELS) == "development channels"
    assert ask(kept.RESUME) == ask(kept.QUOTA) == "not one we know"
    # the Jarvis repo's form of the MCP checklist (test_orch.py MCP_DIALOG)
    jarvis = "  3 new MCP servers found in this project\n  ❯ [✔] hub\n       Enable selected\n Space to select · Esc to reject all"
    assert ask(jarvis) == "new MCP servers"


def test_only_a_pane_that_ends_in_a_question_counts():
    ask = agent_homes.startup_question
    assert ask("Something new\n❯ 1. A\n  2. B" + HINT) == "not one we know"
    assert ask(CHROME + kept.INPUT_BOX) == ""  # quoted in a transcript
    assert (
        ask(
            "Which one?\n❯ 1. Staging\n  2. Production\n Enter to select · ↑/↓ to navigate · Esc to cancel\n"
        )
        == ""
    )
    assert (
        ask("Bash command\n Do you want to proceed?\n❯ 1. Yes\n Esc to cancel · Tab to amend\n")
        == ""
    )
    assert ask("") == ""
