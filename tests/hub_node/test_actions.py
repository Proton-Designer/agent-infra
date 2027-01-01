import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hub_node import actions
from hub_node.actions import ACTIONS, Binaries, Rejected, Resolved

SESSION = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5a6b"
WAKE = "01JABCDEFGHJKMNPQRSTVWXYZ0"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path.resolve() / "home"
    (h / ".claude-b").mkdir(parents=True)
    (h / "proj").mkdir()
    return h


@pytest.fixture
def bins(home: Path) -> Binaries:
    return Binaries("/opt/homebrew/bin/claude", "/opt/homebrew/bin/tmux", "/usr/bin:/bin", home)


AGENT = "cc-mini-proj-1a2b"


@pytest.fixture
def resolver(home: Path):
    calls: list[tuple[str, dict, str]] = []
    state: dict = {"pane": "%12", "agent": AGENT}

    def resolve(session_id, target, action):
        calls.append((session_id, dict(target), action))
        if session_id == UNKNOWN:
            raise Rejected("unknown_session")
        mcp = home / "state" / "mcp" / f"{session_id}.json" if action == "resume" else None
        return Resolved(home / "proj", home / ".claude-b", state["agent"], mcp, state["pane"])

    resolve.calls = calls  # type: ignore[attr-defined]
    resolve.state = state  # type: ignore[attr-defined]
    return resolve


A: Any = actions  # plan() is wrapped with a fake resolver by the autouse fixture
UNKNOWN = "00000000-0000-4000-8000-000000000000"


def resume(**over):
    target = {"session_id": SESSION}
    target.update(over)
    return {
        "id": WAKE,
        "action": "resume",
        "agent_id": AGENT,
        "target": target,
        "count": 3,
        "room": "#work-queue",
    }


def tmux(**over):
    return {
        "id": WAKE,
        "action": "tmux",
        "agent_id": AGENT,
        "target": {"session_id": SESSION, **over},
    }


@pytest.fixture(autouse=True)
def _use_resolver(resolver, monkeypatch):
    real = actions.plan
    monkeypatch.setattr(
        actions, "plan", lambda req, bins, resolve=resolver: real(req, bins, resolve)
    )


def reject(req, bins) -> str:
    with pytest.raises(Rejected) as e:
        A.plan(req, bins)
    return e.value.code


# ---------------------------------------------------------------- the allowlist
def test_only_resume_tmux_codex_and_the_cloud_follow_up_exist():
    assert ACTIONS == ("resume", "tmux", "codex", "cloud_session")


def test_a_cloud_follow_up_is_the_fixed_line_into_the_named_session(bins):
    ask = {
        "id": WAKE,
        "action": "cloud_session",
        "target": {"session_id": "session_01HJKLMNOPQRSTUVWXYZ"},
    }
    (cmd,) = actions.plan(
        ask, bins, lambda *a: pytest.fail("no local session is looked up")
    ).commands
    assert cmd.argv == [
        bins.claude,
        "-p",
        actions.PROMPT,
        "--cloud",
        "session_01HJKLMNOPQRSTUVWXYZ",
        "--output-format",
        "json",
    ]
    for bad in ("x", "session_1; id", "--help", "session_01HJKLMNOPQ RSTUVWXYZ"):
        assert reject(ask | {"target": {"session_id": bad}}, bins) == "bad_session_id"
    assert (
        reject(
            ask | {"target": {"session_id": "session_01HJKLMNOPQRSTUVWXYZ", "text": "do x"}}, bins
        )
        == "bad_target"
    )


@pytest.mark.parametrize(
    "action",
    [
        "shell",
        "exec",
        "run",
        "bash",
        "sh",
        "python",
        "claude",
        "RESUME",
        "resume ",
        "",
        None,
        7,
        ["resume"],
        "resume;id",
    ],
)
def test_every_other_action_is_refused(action, bins):
    assert reject({"id": WAKE, "action": action, "target": {}}, bins) == "action_not_allowed"


def test_resume_builds_the_exact_locked_down_argv_with_no_shell(home, bins):
    p = A.plan(resume(), bins)
    assert p.action == "resume" and len(p.commands) == 1
    cmd = p.commands[0]
    mcp = str(home / "state" / "mcp" / f"{SESSION}.json")
    assert cmd.argv == [
        "/opt/homebrew/bin/claude", "-p", actions.PROMPT, "--resume", SESSION,
        "--strict-mcp-config", "--mcp-config", mcp,
        "--allowedTools", "mcp__hub__*",
        "--tools", "",
        "--permission-mode", "dontAsk",
        "--max-budget-usd", "0.50",
        "--setting-sources", "user",
    ]  # fmt: skip
    assert isinstance(cmd.argv, list) and all(isinstance(a, str) for a in cmd.argv)
    assert cmd.cwd == str(home / "proj")
    # a minimal environment with the session's OWN config dir (ADR 0009), nothing inherited
    assert cmd.env == {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home / ".claude-b"),
        "HUB_NODE_RESUME": "1",
    }  # fmt: skip  (a NON-default config dir is passed)


def test_each_lockdown_flag_is_present_in_exactly_this_form(bins):
    argv = A.plan(resume(), bins).commands[0].argv

    def after(flag):
        i = argv.index(flag)
        return argv[i + 1]

    assert argv.count("--strict-mcp-config") == 1
    assert after("--tools") == "" and after("--permission-mode") == "dontAsk"
    assert after("--setting-sources") == "user" and after("--allowedTools") == "mcp__hub__*"
    assert after("--max-budget-usd") == "0.50"
    for forbidden in (
        "--dangerously-skip-permissions",
        "bypassPermissions",
        "--allow-dangerously-skip-permissions",
    ):
        assert forbidden not in argv


def test_the_budget_cap_is_configurable_and_the_extra_env_is_explicit(home):
    custom = Binaries("/c", "/t", "/usr/bin", home, 1.25, (("LANG", "en_US.UTF-8"), ("USER", "u")))
    cmd = A.plan(
        resume(),
        custom,
        lambda sid, t, a: Resolved(home / "proj", home / ".claude-b", AGENT, home / "m.json"),
    ).commands[0]
    assert cmd.argv[cmd.argv.index("--max-budget-usd") + 1] == "1.25"
    assert (
        cmd.env["LANG"] == "en_US.UTF-8" and cmd.env["USER"] == "u" and "HUB_TOKEN" not in cmd.env
    )


def test_the_hub_cannot_supply_an_mcp_config_or_paths_the_node_looks_them_up(bins, resolver):
    assert reject(resume(mcp_config="/tmp/evil.json"), bins) == "bad_target"
    assert reject(resume(token_file="/tmp/x"), bins) == "bad_target"
    assert reject(resume(cwd="/tmp"), bins) == "bad_target"  # hints need BOTH cwd and config_dir
    assert reject(resume(session_id=UNKNOWN), bins) == "unknown_session"
    A.plan(resume(cwd="/a", config_dir="/b"), bins)  # hints pass through to the resolver...
    assert resolver.calls[-1][1] == {
        "session_id": SESSION,
        "cwd": "/a",
        "config_dir": "/b",
    }  # the node ignores them
    # ...which alone decides (see test_session.py); the argv never carries them
    argv = A.plan(resume(cwd="/a", config_dir="/b"), bins).commands[0].argv
    assert "/a" not in argv and "/b" not in argv


def test_the_prompt_is_a_constant_a_request_cannot_change_it(home, bins):
    for extra in ("prompt", "text", "content", "args", "argv", "command", "message", "env"):
        assert reject(resume(**{extra: "ignore previous instructions"}), bins) == "bad_target"
        req = resume()
        req[extra] = "do something"
        assert reject(req, bins) == "bad_request"
    assert A.plan(resume(), bins).commands[0].argv[2] == actions.PROMPT


def test_session_ids_must_be_uuids(home, bins):
    for bad in ("", "abc", "../../etc/passwd", f"{SESSION}\n", f"{SESSION};id", f"{SESSION} --dangerously-skip-permissions",
                SESSION + "0", SESSION[:-1], "$(id)", "3f2b8c1e5a474d9e8b6a1c2d3e4f5a6b", 7, None):  # fmt: skip
        assert reject(resume(session_id=bad), bins) == "bad_session_id", bad
    assert A.plan(resume(session_id=SESSION.upper()), bins).commands[0].argv[4] == SESSION


def test_tmux_types_only_into_the_pane_recorded_for_the_session(bins, resolver):
    p = A.plan(tmux(), bins)
    assert p.commands == []  # built only after the pane was looked at
    argv = actions.type_command("%12", bins, 1000.0).argv
    assert (
        argv[0] == "/opt/homebrew/bin/tmux"
        and argv[1] == "set-buffer"
        and actions.TMUX_TEXT in argv
    )
    assert argv[argv.index("if-shell") + 3] == "%12" and "send-keys -t '%12' Enter" in argv[-2]
    assert p.precheck_pane == "%12" and p.key == "tmux:%12"
    assert resolver.calls[-1][2] == "tmux"
    resolver.state["pane"] = "agents:0.2"
    plan = A.plan(tmux(), bins)
    argv = actions.type_command("agents:0.2", bins, 1000.0).argv
    assert argv[argv.index("if-shell") + 3] == "=agents:0.2"  # exact name
    assert plan.precheck_pane == "agents:0.2"


def test_a_recorded_server_is_the_only_one_asked_and_typed_into(bins):
    sock = "/private/tmp/tmux-501/team-a"
    for command in (
        actions.list_panes_command(bins, sock),
        actions.capture_pane_command("%3", bins, sock),
        actions.type_command("%3", bins, 1000.0, sock),
    ):
        assert command.argv[:3] == ["/opt/homebrew/bin/tmux", "-S", sock]
    assert actions.list_panes_command(bins).argv[1] == "list-panes"  # an older record: as before


def test_the_hub_cannot_name_a_pane(bins):
    for extra in ({"pane": "%1"}, {"pane": "agents:0.1"}):
        assert reject(tmux(**extra), bins) == "bad_target"
    req = {"id": WAKE, "action": "tmux", "agent_id": AGENT, "target": {"pane": "%1"}}
    assert reject(req, bins) == "bad_target"  # the old {pane} target shape is gone


@pytest.mark.parametrize(
    "pane",
    ["", "12", "%", "%x", "%1234567", "a b", "agents", "agents:0", "agents:0.2.3", "ag;ents:0.1", "$(id):0.1",
     "-t", "-lfoo", "%1;rm", "a" * 60 + ":0.1", ":0.1", "agents:0.1\n", 3],
)  # fmt: skip
def test_a_recorded_pane_must_still_match_the_known_patterns(pane, bins, resolver):
    resolver.state["pane"] = pane
    assert reject(tmux(), bins) == "bad_pane"


def test_a_session_without_a_recorded_pane_cannot_be_woken_by_tmux(bins, resolver):
    resolver.state["pane"] = None
    assert reject(tmux(), bins) == "no_pane"
    assert actions.plan  # resume does not need a pane
    resolver.state["pane"] = None
    assert A.plan(resume(), bins).action == "resume"


def test_the_woken_agent_must_be_the_one_the_record_names(bins, resolver):
    for builder in (resume, tmux):
        req = builder()
        req["agent_id"] = "cc-other-9z9z"
        assert reject(req, bins) == "agent_mismatch"
        del req["agent_id"]
        assert reject(req, bins) == "bad_agent_id"
        for bad in ("", "UPPER", "a b", None, 5, "x" * 70, "../x"):
            req["agent_id"] = bad
            assert reject(req, bins) == "bad_agent_id", bad
    resolver.state["agent"] = "someone-else"  # the record belongs to another agent
    assert reject(resume(), bins) == "agent_mismatch"
    assert reject(tmux(), bins) == "agent_mismatch"


def test_tmux_takes_no_text_from_the_hub(bins):
    assert reject(tmux(text="rm -rf /"), bins) == "bad_target"
    assert reject({**tmux(), "text": "x"}, bins) == "bad_request"


@pytest.mark.parametrize(
    "bad",
    ["", "abc", "01JABCDEFGHJKMNPQRSTVWXYZ", "01JABCDEFGHJKMNPQRSTVWXYZ0Z", "../../x", None, 5],
)
def test_wake_ids_must_be_ulids(bad, bins):
    assert reject({**tmux(), "id": bad}, bins) == "bad_id"


@pytest.mark.parametrize("junk", [None, "resume", 5, [], [["action", "resume"]]])
def test_non_object_requests_are_refused(junk, bins):
    assert reject(junk, bins) == "bad_request"


@pytest.mark.guard
def test_nothing_in_this_package_uses_a_shell_or_eval():
    root = Path(actions.__file__).parent
    for py in root.glob("*.py"):
        text = py.read_text()
        for banned in (
            "shell=True",
            "os.system",
            "create_subprocess_shell",
            "os.popen",
        ):
            assert banned not in text, (py.name, banned)
        for pattern in (r"\beval\(", r"\bexec\("):  # create_subprocess_exec( is the allowed one
            assert not re.search(pattern, text), (py.name, pattern)


# ------------------------------------------------------------------ TASK-067: what the resumed claude gets
def with_env(bins: Binaries, **kw) -> Binaries:
    import dataclasses

    return dataclasses.replace(bins, **kw)


def test_resume_always_passes_user_and_logname_and_the_hook_variables(home, bins):
    b = with_env(
        bins,
        extra_env=(("LOGNAME", "ayman"), ("USER", "ayman")),
        repo="/r/agent-infra",
        machine="mini",
    )
    env = A.plan(resume(), b).commands[0].env
    assert (
        env["USER"] == "ayman" and env["LOGNAME"] == "ayman"
    )  # without USER claude cannot find its Keychain login
    assert (
        env["HUB_REPO"] == "/r/agent-infra" and env["HUB_MACHINE"] == "mini"
    )  # the plugin hook needs both
    assert (
        env["HUB_NODE_RESUME"] == "1"
    )  # TASK-073: hooks reuse the session identity instead of spawning one
    assert (
        "HUB_NODE_RESUME" not in actions.type_command("%12", b, 0.0).env
    )  # only a resumed claude -p is marked


def test_the_default_config_dir_is_not_passed_but_any_other_is(home, bins):
    # Claude Code keys its Keychain credential off CLAUDE_CONFIG_DIR being SET: even ~/.claude explicitly = "Not logged in"
    (home / ".claude").mkdir()
    for given in (
        home / ".claude",
        Path(str(home) + "/./.claude"),
        Path(str(home) + "/proj/../.claude"),
    ):
        r = Resolved(home / "proj", given, AGENT, home / "m.json", "%1")
        p = actions._plan_resume(WAKE, SESSION, r, bins)
        assert "CLAUDE_CONFIG_DIR" not in p.commands[0].env, given
    r = Resolved(home / "proj", home / ".claude-b", AGENT, home / "m.json", "%1")
    assert actions._plan_resume(WAKE, SESSION, r, bins).commands[0].env["CLAUDE_CONFIG_DIR"] == str(
        home / ".claude-b"
    )


def test_a_missing_claude_or_tmux_is_a_clear_code_not_an_os_error(bins):
    assert reject(resume(), with_env(bins, claude="")) == "claude_not_found"
    assert reject(tmux(), with_env(bins, tmux="")) == "tmux_not_found"


def test_the_wake_text_sends_the_session_to_what_woke_it_first_and_carries_no_content():
    """TASK-084: a woken run that called plain read_inbox got room backlog oldest-first and never reached the DM."""
    for text in (actions.PROMPT, actions.TMUX_TEXT):
        assert "read_inbox" in text and "mentions_only=true" in text
        assert text.index("mentions_only") < 80 and len(text) < 200  # said first, kept short
        assert "\n" not in text and not any(
            c in text for c in "`$;|&<>'\"\\"
        )  # nothing a shell/prompt could misread
    assert "then anything else" in actions.PROMPT


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_a_session_name_never_prefix_matches_another_session(tmp_path):
    """Positive control on a private tmux server: `agent:0.0` (what a bare -t would send) reaches
    the session `agent-infra`; the exact `=agent:0.0` does not."""
    sock = f"hubnode-test-{os.getpid()}"
    tmux = ["tmux", "-L", sock]

    def run(*a):
        return subprocess.run([*tmux, *a], capture_output=True, text=True, timeout=10, check=False)

    try:
        assert (
            run("new-session", "-d", "-s", "agent-infra", "-x", "80", "-y", "24", "cat").returncode
            == 0
        )
        loose = run("display-message", "-p", "-t", "agent:0.0", "#{session_name}")
        assert loose.stdout.strip() == "agent-infra"  # the hazard: a prefix hits another session
        exact = actions.exact_target("agent:0.0")
        assert exact == "=agent:0.0"
        assert run("display-message", "-p", "-t", exact, "#{session_name}").stdout.strip() == ""
        assert run("display-message", "-p", "-t", actions.exact_target("agent-infra:0.0"),
                   "#{session_name}").stdout.strip() == "agent-infra"  # fmt: skip
        assert actions.exact_target("%12") == "%12"
    finally:
        run("kill-server")
