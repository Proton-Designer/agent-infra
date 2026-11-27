"""RULES.md "Enforcement" in the plugin hook, run as Claude Code runs it (a subprocess, event JSON on stdin) against a fake hub that
speaks the agreed /v1/rules contract: the rule block in every new context, only the change at a prompt, tool denials from the cache
(also with the hub down), violations reported without the command text."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "integrations/claude-code/plugin/scripts/hub_hook.py"


def rule(key: str, value: Any = True, enforcement: str = "tools") -> dict[str, Any]:
    return {"key": key, "value": value, "enforcement": enforcement, "locked": False}


def lock(key: str, scope: str = "all") -> dict[str, Any]:
    """A locked rule as the hub sends it; only an all/platform lock carries `everyone`."""
    out = {**rule(key), "locked": True}
    if scope in ("all", "platform"):
        out["everyone"] = {"value": True, "scope_kind": scope}
    return out


class FakeHub:
    def __init__(self) -> None:
        self.rules = [rule("no_subagents"), rule("no_push_main"), rule("no_destructive_git")]
        self.version = 1
        self.words = ""  # the block to serve instead of the plain listing
        self.violations: list[dict[str, Any]] = []
        self.gets: list[tuple[str, str]] = []
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def send(self, code: int, body: Any = None, etag: str = "") -> None:
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                if etag:
                    self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path.startswith("/v1/inbox"):
                    return self.send(200, {"messages": []})
                if not self.path.startswith("/v1/rules/me"):
                    return self.send(404, {"detail": "no"})
                hub.gets.append((self.path, self.headers.get("If-None-Match") or ""))
                tag = f'"h{hub.version}"'
                if self.headers.get("If-None-Match") == tag:
                    return self.send(304, etag=tag)
                text = hub.words or "YOUR RULES\n" + "\n".join(
                    f"{r['key']}={r['value']}" for r in hub.rules
                )
                self.send(200, {"hash": f"h{hub.version}", "rules": hub.rules, "text": text}, tag)

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/v1/agents/spawn":
                    return self.send(200, {"token": "ahk_fake_session_token", "id": "cc-t-x-0001"})
                if self.path == "/v1/rules/violations":
                    hub.violations.append(json.loads(raw))
                    return self.send(200, {"id": "v1"})
                self.send(404, {"detail": "no"})

            do_PUT = do_DELETE = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def change(self, rules: list[dict[str, Any]]) -> None:
        self.rules, self.version = rules, self.version + 1

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hub():
    h = FakeHub()
    yield h
    h.stop()


def run(tmp: Path, url: str, event: str, data: dict[str, Any], **extra: str) -> str:
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("HUB_", "CLAUDE_", "AGENT_TEAM"))
    }
    env.pop("TMUX_PANE", None)
    env.update(HUB_URL=url, HUB_SESSION_DIR=str(tmp / "state"), HUB_MACHINE="testbox", HUB_CLAUDE_PID="4242",
               HUB_TEST_MODE="1", HUB_TEST_LAUNCHER_TOKEN="ahk_fake_launcher_token")  # fmt: skip
    env.update(extra)
    p = subprocess.run(
        [sys.executable, str(SCRIPT), event], input=json.dumps(data), env=env,
        capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    return p.stdout


def start(tmp: Path, url: str, source: str = "startup", sid: str = "s1", cwd: str = "/w") -> str:
    out = run(tmp, url, "session-start", {"session_id": sid, "source": source, "cwd": cwd})
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""


def tool(tmp: Path, url: str, name: str, command: str = "", cwd: str = "/w", **extra: str) -> str:
    data = {"session_id": "s1", "tool_name": name, "tool_input": {"command": command}, "cwd": cwd}
    out = run(tmp, url, "rules-gate", data, **extra)
    if not out.strip():
        return ""
    got = json.loads(out)["hookSpecificOutput"]
    assert got["hookEventName"] == "PreToolUse" and got["permissionDecision"] == "deny"
    return got["permissionDecisionReason"]


def cache(tmp: Path, sid: str = "s1") -> dict[str, Any]:
    return json.loads((tmp / "state" / f"{sid}.rules.json").read_text())


def age_cache(tmp: Path) -> None:
    path = tmp / "state" / "s1.rules.json"
    path.write_text(json.dumps({**cache(tmp), "at": time.time() - 3600}))


def test_every_new_context_gets_the_rules_also_after_a_compaction_and_with_the_hub_down(
    tmp_path, hub
):
    for source in ("startup", "compact", "clear", "resume"):
        assert "YOUR RULES\nno_subagents=True" in start(tmp_path, hub.url, source)
    assert (tmp_path / "state" / "s1.rules.json").stat().st_mode & 0o077 == 0
    assert LABEL not in start(tmp_path, hub.url, "compact")
    hub.stop()
    after = start(tmp_path, hub.url, "compact")
    assert LABEL in after and "YOUR RULES" in after


LABEL = "(rules: last known, hub unreachable)"
LOCKED_HEAD = "Locked rules for every session on this machine:\n- "
DOWN = "http://127.0.0.1:9"


def test_a_new_session_that_gets_no_identity_still_gets_the_locked_rules(tmp_path, hub):
    assert start(tmp_path, DOWN) == ""  # nothing known yet: nothing invented
    hub.change([lock("no_subagents"), rule("no_push_main")])
    start(tmp_path, hub.url, sid="earlier")
    got = start(tmp_path, DOWN, sid="new")  # the spawn fails
    assert LABEL in got and LOCKED_HEAD + "no_subagents=True" in got and "no_push_main" not in got
    # no launcher token at all (PATH without `security`, so the Keychain is never asked)
    data = {"session_id": "none", "source": "startup", "cwd": "/w"}
    out = run(
        tmp_path, hub.url, "session-start", data, HUB_TEST_LAUNCHER_TOKEN="", PATH="/nonexistent"
    )
    assert LOCKED_HEAD in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_the_machine_copy_lists_every_locked_rule_in_the_hub_s_words_and_denies_on_tools_only(
    tmp_path, hub
):
    """The text is the hub's real rendering: every locked rule of any tier is listed; the gate acts on tools-tier ones."""
    from hub.rules.catalog import CATALOG
    from hub.rules.resolve import Agent, Rule, resolve

    locked = [
        Rule("a", "default", "all", "", "commit_identity", True, True),
        Rule("t", "default", "team", "agent-hub", "no_destructive_git", True, True),
        Rule("b", "default", "all", "", "no_subagents", True, True),
        Rule("c", "default", "all", "", "custom:tone", "Plain words only.", True),
        Rule("d", "default", "all", "", "no_push_main", True, False),
    ]
    out = resolve(Agent("a1", "claude_code", ("agent-hub",)), locked, [], CATALOG)
    hub.rules, hub.words = out["rules"], out["text"]
    start(tmp_path, hub.url, sid="earlier")
    got = start(tmp_path, DOWN, sid="new")
    for key in ("commit_identity", "no_subagents"):
        assert f"- {CATALOG[key].say[True]}" in got
    assert "- Plain words only." in got and CATALOG["no_push_main"].say[True] not in got
    assert (
        CATALOG["no_destructive_git"].say[True] not in got
    )  # the team's lock does not cover an unknown session
    data = {"session_id": "new", "tool_name": "Agent", "tool_input": {}}
    assert "no_subagents" in run(tmp_path, DOWN, "rules-gate", data)
    data = {
        "session_id": "new",
        "tool_name": "Bash",
        "tool_input": {"command": "git push origin main"},
    }
    assert run(tmp_path, DOWN, "rules-gate", data) == ""


def test_a_fixed_identity_with_the_hub_down_gets_its_own_last_rules(tmp_path, hub):
    me = {"HUB_FIXED_AGENT": "librarian", "HUB_FIXED_TOKEN_ITEM": "agent-hub-librarian",
          "HUB_TEST_FIXED_TOKEN": "ahk_fake_fixed_token"}  # fmt: skip

    def begin(url: str, sid: str) -> str:
        data = {"session_id": sid, "source": "startup", "cwd": "/w"}
        out = run(tmp_path, url, "session-start", data, **me)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    first = begin(hub.url, "s1")
    assert first.startswith("You are hub agent `librarian`") and "YOUR RULES" in first
    assert LABEL not in first
    again = begin(DOWN, "another-day")  # the token check fails: no identity this time
    assert LABEL in again and "YOUR RULES\nno_subagents=True" in again
    assert tool_in(tmp_path, DOWN, "another-day", "Agent")  # and the gate has them too


def test_a_team_s_lock_never_reaches_a_plain_session_but_still_holds_for_its_member(tmp_path, hub):
    """A member's answer carries its team's locked no_subagents. Ayman's own session on the same machine, hub down, may still use
    subagents; the member, with a new session and the hub down, may not."""
    member = {"AGENT_TEAM_AGENT": "agent-hub-eng1", "HUB_TOKEN": "ahk_fake_member_token"}
    hub.change([lock("no_subagents", "team"), lock("no_push_main")])
    data = {"session_id": "m1", "source": "startup", "cwd": "/w"}
    run(tmp_path, hub.url, "rules-start", data, **member)

    plain = start(tmp_path, DOWN, sid="mine")
    assert "no_push_main=True" in plain and "no_subagents" not in plain
    assert tool_in(tmp_path, DOWN, "mine", "Agent") == ""
    assert tool_in(tmp_path, DOWN, "never-started", "Agent") == ""

    again = run(tmp_path, DOWN, "rules-start", {**data, "session_id": "m2"}, **member)
    assert "no_subagents=True" in json.loads(again)["hookSpecificOutput"]["additionalContext"]
    gate = {"session_id": "m3", "tool_name": "Agent", "tool_input": {}}
    assert "no_subagents" in run(
        tmp_path, DOWN, "rules-gate", gate, **member
    )  # no session cache at all
    held = run(tmp_path, DOWN, "rules-gate", {**gate, "session_id": "m2"}, **member)
    assert "no_subagents" in held


def test_a_lock_the_owner_removed_leaves_the_machine_copy_with_the_next_answer(tmp_path, hub):
    hub.change([lock("no_subagents")])
    start(tmp_path, hub.url, sid="a")
    assert tool_in(tmp_path, DOWN, "new", "Agent")
    hub.change([rule("no_subagents", False)])
    start(tmp_path, hub.url, sid="b")
    assert tool_in(tmp_path, DOWN, "newer", "Agent") == ""


def tool_in(tmp: Path, url: str, sid: str, name: str) -> str:
    return run(tmp, url, "rules-gate", {"session_id": sid, "tool_name": name, "tool_input": {}})


def test_a_prompt_gets_only_the_change_and_only_once(tmp_path, hub):
    start(tmp_path, hub.url)
    ask = {"session_id": "s1", "prompt": "go", "cwd": "/w"}
    assert run(tmp_path, hub.url, "prompt-submit", ask) == ""
    assert hub.gets[-1][1] == '"h1"'  # a conditional request: nothing is sent back when unchanged
    hub.change(
        [rule("no_subagents"), rule("no_push_main", False), rule("compact_at_pct", 50, "reminder")]
    )
    out = run(tmp_path, hub.url, "prompt-submit", ask)
    assert "no_push_main: true -> false" in out and "compact_at_pct: now 50" in out
    assert "no_destructive_git: no longer applies" in out and "no_subagents" not in out
    assert run(tmp_path, hub.url, "prompt-submit", ask) == ""


def test_denials_come_from_the_cache_and_are_reported_without_the_command(tmp_path, hub):
    start(tmp_path, hub.url)
    for name in ("Agent", "Task"):
        assert "no_subagents" in tool(tmp_path, hub.url, name)
    assert tool(tmp_path, hub.url, "Bash", "ls -la") == ""
    assert "no_push_main" in tool(tmp_path, hub.url, "Bash", "git push origin main # SECRETWORD")
    assert hub.violations[-1] == {"rule_key": "no_push_main", "detail": "blocked: git push to main"}
    assert "SECRETWORD" not in json.dumps(hub.violations)
    hub.stop()
    age_cache(tmp_path)  # the cache is stale and the hub is gone: the rules still hold
    assert "no_subagents" in tool(tmp_path, hub.url, "Agent")


def test_a_changed_rule_reaches_the_gate_after_the_ttl_and_still_the_next_prompt(tmp_path, hub):
    start(tmp_path, hub.url)
    hub.change([rule("no_subagents", False)])
    assert tool(tmp_path, hub.url, "Agent")  # within the TTL: the cache answers, no request
    age_cache(tmp_path)
    assert tool(tmp_path, hub.url, "Agent") == ""
    out = run(tmp_path, hub.url, "prompt-submit", {"session_id": "s1", "prompt": "x", "cwd": "/w"})
    assert "no_subagents: true -> false" in out


def test_nothing_is_denied_without_a_tools_rule_a_cache_or_the_switch(tmp_path, hub):
    assert tool(tmp_path, "http://127.0.0.1:9", "Agent") == ""  # never heard from a hub
    hub.change([rule("no_subagents", True, "reminder"), rule("no_push_main", False)])
    start(tmp_path, hub.url)
    assert tool(tmp_path, hub.url, "Agent") == ""
    assert tool(tmp_path, hub.url, "Bash", "git push origin main") == ""
    hub.change([rule("no_subagents")])
    start(tmp_path, hub.url)
    assert tool(tmp_path, hub.url, "Agent", HUB_RULES_HOOK="0") == ""


def test_a_provisioned_member_uses_its_own_token(tmp_path, hub):
    team = {"AGENT_TEAM_AGENT": "alpha-eng", "HUB_TOKEN": "ahk_fake_member_token"}
    data = {"session_id": "s1", "source": "compact", "cwd": "/w"}
    out = run(tmp_path, hub.url, "rules-start", data, **team)
    assert "YOUR RULES" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "no_subagents" in tool(tmp_path, hub.url, "Agent", **team)
    assert hub.violations
    hub.change([rule("no_subagents", False)])
    assert "no_subagents: true -> false" in run(tmp_path, hub.url, "rules-prompt", data, **team)


def test_workflow_starts_subagents_too(tmp_path, hub):
    start(tmp_path, hub.url)
    assert "no_subagents" in tool(tmp_path, hub.url, "Workflow")


def test_a_session_the_hub_never_answered_still_holds_the_machine_s_locked_rules(tmp_path, hub):
    down = "http://127.0.0.1:9"
    assert tool(tmp_path, down, "Agent") == ""  # nothing known yet
    hub.change([lock("no_subagents"), rule("no_push_main")])
    start(tmp_path, hub.url, sid="earlier")
    assert "no_subagents" in tool(tmp_path, down, "Agent")  # a new session, the hub gone
    assert (
        tool(tmp_path, down, "Bash", "git push origin main") == ""
    )  # not locked: not carried over
    (tmp_path / "state" / "s1.rules.json").write_text("{broken")
    assert "no_subagents" in tool(tmp_path, down, "Agent")
    hub.change([rule("no_subagents", False)])
    start(tmp_path, hub.url, "compact")
    assert tool(tmp_path, hub.url, "Agent") == ""  # a session with its own answer follows that


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "myrepo"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    git(
        d, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "one"
    )
    return d


PUSHES = [
    "git push origin main",
    "git push origin HEAD:main",
    "git push origin feature:refs/heads/master",
    "git push --all origin",
    "git push",
    "git push origin HEAD",
    "cd . && git push -u origin main",
    "GIT_TRACE=1 git -C . push origin main",
    "bash -lc 'git push origin main'",
    "echo ok\ngit push origin main",
    "timeout 30 git push origin main 2>&1 | tail -2",
    'git commit -m "#12 fix" && git push origin main',
    'echo "# note" ; git push origin main',
    'git commit -m "see <<EOF below"\ngit push origin main',
    "cat <<<x\ngit push origin main",
    "echo $((1<<n))\ngit push origin main",
    "cat <<EOF\nnever closed\ngit push origin main",
    'git commit -m "open quote\ngit push origin main',
    "bash <<EOF\ngit push origin main\nEOF",
    "bash <<< 'git push origin main'",
    'echo "$(git push origin main)"',
    "echo `git push origin main`",
    "eval 'git push origin main'",
    "sudo -u deploy git push origin main",
    "ls | xargs -n 1 git push origin main",
    "(git push origin main)",
    "git push >log.txt origin main",
]
FINE = [
    'git commit -m "#12: git push origin main is forbidden"',
    "echo $((1<<4)) && git status",
    "cat <<<'git push origin main'",
    "ls # git push origin main",
    "git push origin my-branch",
    "git push origin main:my-branch",
    "git push --dry-run origin main",
    "echo git push origin main",
    "git commit -m 'git push origin main'",
    "# git push origin main\nls",
    "cat > notes.md <<'EOF'\ngit push origin main\ngit reset --hard\nEOF",
    "git log main",
    "git reset HEAD~1",
    "git clean -n",
    "git checkout -b topic",
    "git restore --staged .",
    "git branch -d done-branch",
    'git push origin "unterminated',
]
DESTRUCTIVE = [
    "git push -f origin topic",
    "git push --force-with-lease origin topic",
    "git push origin :topic",
    "git push origin +topic",
    "git push --delete origin topic",
    "git reset --hard HEAD~1",
    "git clean -fd",
    "git branch -D topic",
    "git checkout -- .",
    "git restore .",
    "git stash drop",
    "git filter-branch --all",
]


def test_git_commands_are_read_not_pattern_matched(tmp_path, hub, repo):
    hub.change([rule("no_push_main")])
    start(tmp_path, hub.url, cwd=str(repo))
    assert hub.gets[-1][0] == "/v1/rules/me?repo=myrepo"
    for command in PUSHES:
        assert "no_push_main" in tool(tmp_path, hub.url, "Bash", command, str(repo)), command
    for command in FINE:
        assert tool(tmp_path, hub.url, "Bash", command, str(repo)) == "", command
    git(repo, "checkout", "-q", "-b", "topic")
    assert tool(tmp_path, hub.url, "Bash", "git push", str(repo)) == ""
    hub.change([rule("no_destructive_git")])
    start(tmp_path, hub.url, "compact", cwd=str(repo))
    for command in DESTRUCTIVE:
        assert "no_destructive_git" in tool(tmp_path, hub.url, "Bash", command, str(repo)), command
    for command in FINE:
        assert tool(tmp_path, hub.url, "Bash", command, str(repo)) == "", command


def test_commits_with_no_card_update_are_named_at_the_next_prompt(tmp_path, hub, repo):
    hub.change([rule("pipeline_hygiene", True, "hub")])
    start(tmp_path, hub.url, cwd=str(repo))
    ask = {"session_id": "s1", "prompt": "go", "cwd": str(repo)}
    done = {"session_id": "s1", "cwd": str(repo)}

    def commit() -> None:
        git(
            repo,
            "-c",
            "user.name=a",
            "-c",
            "user.email=a@b",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        )

    assert "Pipeline reminder" not in run(tmp_path, hub.url, "prompt-submit", ask)
    commit()
    run(tmp_path, hub.url, "stop", done)
    assert "Pipeline reminder" in run(tmp_path, hub.url, "prompt-submit", ask)
    commit()
    run(tmp_path, hub.url, "tool", {**done, "tool_name": "mcp__hub__move_task"})
    run(tmp_path, hub.url, "stop", done)
    assert "Pipeline reminder" not in run(tmp_path, hub.url, "prompt-submit", ask)
    run(tmp_path, hub.url, "stop", done)  # no commit at all
    assert "Pipeline reminder" not in run(tmp_path, hub.url, "prompt-submit", ask)


def test_an_idle_session_under_no_wakes_is_rung_only_for_ayman(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("hub_hook_quiet", SCRIPT)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setenv("HUB_SESSION_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("HUB_RULES_HOOK", raising=False)
    mine = {"from": {"id": "ayman", "owner": True}}
    peer = {"from": {"id": "eng2"}, "content": '{"from": {"owner": true}}'}
    hook.rules_save(
        "s1",
        {
            "at": 9e12,
            "rules": [{"key": "quiet_hours_no_wakes", "value": True, "enforcement": "hub"}],
        },
    )
    assert hook.quiet_hold("s1", "t", [peer]) is True
    assert hook.quiet_hold("s1", "t", [peer, mine]) is False
    hook.rules_save("s2", {"at": 9e12, "rules": []})
    assert hook.quiet_hold("s2", "t", [peer]) is False
    # the long-poll keeps its cursor while held, and rings when it no longer is
    answers = iter([{"messages": [peer], "next_since": 5}, {"messages": [peer], "next_since": 5}])
    asked: list[str] = []

    def call(method, path, token, body, timeout=0):
        asked.append(path)
        return next(answers) if method == "GET" else {}

    held = iter([True, False])
    monkeypatch.setattr(hook, "call", call)
    monkeypatch.setattr(hook, "QUIET_POLL_S", 0.01)
    assert hook.wait_for_messages("t", 5, 3, None, lambda found: next(held)) == 1
    assert [p for p in asked if "since=3" in p] == [p for p in asked if p.startswith("/v1/inbox")]
