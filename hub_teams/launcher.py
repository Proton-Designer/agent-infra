"""The launcher: per-member files and tmux windows for a team (docs/80-agent-teams.md §4.5).

`<home>/.agent-team/bin/`            the forbidden-ops gate, the usage pause gate and the SessionStart hook (copied, so a running team
                                    does not depend on where this repo or the overnight skill lives)
`<home>/.agent-team/members/<id>/`  settings.json (hooks, permission mode, desktop deny), mcp.json (the hub server, token by env
                                    expansion), launch.sh (reads the token from the Keychain INTO THE CLAUDE PROCESS ENV only)

tmux session `team-<slug>`, one window per member (named by role). Each runs claude with the fixed session id (`--session-id` on
first start, `--resume` once a transcript exists), `--setting-sources project,local` (the machine's user settings carry the agent-hub
plugin, which would give every session a different identity: a member must be exactly its team agent), `--strict-mcp-config`, and the
forbidden-ops gate ALWAYS on, whatever the permission mode. Desktop control (cua-driver / macctl) is denied unless the policy allows it.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import stat
import subprocess
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from hub_teams import accounts, dialogs, identity, trust
from hub_teams import secrets as stores
from hub_teams.spec import Member, SpecError, TeamSpec
from hub_teams.tmuxio import SHELLS, Tmux

ASSETS = Path(__file__).parent / "assets"
HOOK_SRC = Path(__file__).parent / "hooks" / "session_start.py"
# RULES.md: members run without the user plugin, so the plugin's rules commands are installed beside their other hooks
RULES_HOOK_SRC = (
    Path(__file__).resolve().parents[1] / "integrations/claude-code/plugin/scripts/hub_hook.py"
)
JOBS_SRC = Path(__file__).parent / "jobs.py"  # installed as bin/agent-job (TASK-214)
DESKTOP_DENY = ["mcp__cua-driver__*", "Bash(macctl:*)", "Bash(cua-driver:*)"]
KEEP_TRANSCRIPT_DAYS = 365  # as in the owner's own user settings
# TASK-248 / RULES.md no_subagents, for a member the rules (or an older hub's team policy) forbid subagents: a bare tool name in permissions.deny (managed members) or --disallowedTools
# (adopted members, who run on their own profile) removes the tool, in every permission mode
# (code.claude.com/docs/en/sub-agents: "deny the Agent tool itself with permissions.deny").
SUBAGENT_DENY = ["Agent", "Workflow"]  # the two tools that start subagents
KEYCHAIN_ITEM = "agent-hub-team"
TEAM_NICE = 10  # RUNAWAY-GUARD D: team work runs below the hub, brain and supervisor (their children inherit it, and a child cannot raise it)
STOP_GRACE_S = 4.0  # per signal (TERM, then KILL) before a process of the team still alive counts as a straggler


class StopIncomplete(RuntimeError):
    """A Stop left something of the team running: the team must not be called stopped."""


class NotChecked(StopIncomplete):
    """`ps` could not say what is still running, so nothing may be called stopped."""


def list_processes() -> list[tuple[int, str]] | None:
    """(pid, command line) of every process on this machine; None when `ps` did not say (it failed, timed out, or printed no process:
    a machine that runs this code has some). None is "not known", never "nothing runs"."""
    try:
        r = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    rows = []
    for line in r.stdout.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit():
            rows.append((int(pid), cmd.strip()))
    return rows or None


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _exe(p: Path) -> None:
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


def install_bin(spec: TeamSpec) -> Path:
    b = spec.team_dir / "bin"
    b.mkdir(parents=True, exist_ok=True)
    for src, name in (
        (ASSETS / "forbidden-ops-gate.sh", "forbidden-ops-gate.sh"),
        (ASSETS / "pause-gate.sh", "pause-gate.sh"),
        (HOOK_SRC, HOOK_SRC.name),
        (RULES_HOOK_SRC, RULES_HOOK_SRC.name),
        (JOBS_SRC, "agent-job"),
        (ASSETS / "hub_card.py", "hub-card"),
        (ASSETS / "team_log.py", "team-log"),
    ):
        dst = b / name
        data = src.read_bytes()
        if not dst.exists() or dst.read_bytes() != data:
            # atomic: a member may be running this hook right now (bash reads a script as it goes), so never truncate it in place;
            # write a temp file beside it and rename over it (a running process keeps the old inode)
            tmp = b / f".{name}.{os.getpid()}.tmp"
            tmp.write_bytes(data)
            _exe(tmp)
            os.replace(tmp, dst)
        _exe(dst)
    return b


GIT_HOOK_NAMES = ("post-merge", "post-commit", "commit-msg")
MARK_OURS = (
    "installed by scripts/install-git-hooks.sh"  # in the hook file; a hook without it is not ours
)


def git_hooks_dir(home: Path) -> Path | None:
    """Where git runs this repository's hooks from (core.hooksPath included), or None when it is no repository."""
    if not (home / ".git").exists():
        return None
    try:
        got = subprocess.run(
            ["git", "-C", str(home), "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
            capture_output=True, text=True, timeout=10, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(got.stdout.strip() or home / ".git" / "hooks")


def hooks_in_working_tree(home: Path) -> bool:
    """A hooks folder inside the working tree but outside .git (core.hooksPath = .husky and the like) holds files the team tracks:
    the hooks would land there as untracked files. Left alone."""
    folder = git_hooks_dir(home)
    if folder is None:
        return False
    try:
        inside = folder.resolve().is_relative_to(home.resolve())
        return inside and not folder.resolve().is_relative_to((home / ".git").resolve())
    except OSError:
        return False


def git_hooks_behind(home: Path) -> list[str]:
    """The pipeline hooks this repository does not have (or has an older copy of). [] when it is no repository or all are current.
    Reads where git runs hooks from (core.hooksPath included); never writes."""
    src = repo_root() / "scripts" / "git-hooks" / "pipeline-refs"
    folder = git_hooks_dir(home)
    if folder is None or not src.is_file():
        return []
    try:
        want = src.read_bytes()
    except OSError:
        return []
    behind = []
    for name in GIT_HOOK_NAMES:
        try:
            if (folder / name).read_bytes() != want:
                behind.append(name)
        except OSError:
            behind.append(name)
    return behind


def install_git_hooks(home: Path) -> list[str]:
    """PIPELINE-TRUTH: the tracked git hooks in the team's repository (a hook that is not ours is left alone). Never fails a launch.
    Idempotent: a repository that is current is not touched. Returns the hooks that were behind."""
    script = repo_root() / "scripts" / "install-git-hooks.sh"
    behind = git_hooks_behind(home)
    if not behind or not script.is_file() or hooks_in_working_tree(home):
        return []
    try:
        subprocess.run(
            ["bash", str(script), str(home)], capture_output=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return behind
    return behind


def member_dir(spec: TeamSpec, m: Member) -> Path:
    return spec.team_dir / "members" / m.agent_id


def desktop_allowed(spec: TeamSpec, m: Member) -> bool:
    return m.agent_id in spec.policies.desktop_roles or m.role_key in spec.policies.desktop_roles


def subagents_denied(spec: TeamSpec, m: Member) -> bool:
    return spec.policies.no_subagents if m.no_subagents is None else m.no_subagents


def account_status_line(spec: TeamSpec, m: Member) -> dict | None:
    """The status line of the member's Claude account, as that account has it. A member loads no user settings, so without this it
    has none and nothing saves the plan figures Claude answers it with. None when the account has none (none is made up)."""
    if spec.observed(m):
        return None
    folder = accounts.team_folder(spec.policies.claude_account) or Path.home() / ".claude"
    try:
        line = json.loads((folder / "settings.json").read_bytes()).get("statusLine")
    except (OSError, ValueError, AttributeError):
        return None
    ok = (
        isinstance(line, dict)
        and line.get("type") == "command"
        and isinstance(line.get("command"), str)
    )
    return line if ok else None


def brain_note_env(m: Member) -> dict[str, str]:
    """BRAIN_CARD_NOTES=1 on the host: a member that holds brain:read is shown the notes when a card starts."""
    if not (m.brain and os.environ.get("BRAIN_CARD_NOTES") == "1"):
        return {}
    return {"BRAIN_CARD_NOTES": "1", "BRAIN_INDEX_NOTE": "1"}


def render_settings(
    spec: TeamSpec, m: Member, dev_channel: bool = False, status_line: dict | None = None
) -> dict:
    b = spec.team_dir / "bin"
    deny = [] if desktop_allowed(spec, m) else list(DESKTOP_DENY)
    if subagents_denied(spec, m):
        deny += SUBAGENT_DENY
    rules = f"python3 {shlex.quote(str(b / 'hub_hook.py'))}"
    # the team's bypass mode was chosen when it was created: recorded as the documented setting (read from --settings), so the
    # one-time acceptance dialog does not appear and nothing answers it off the screen
    bypass = spec.policies.permission_mode == "bypassPermissions"
    return {
        **({"skipDangerousModePermissionPrompt": True} if bypass else {}),
        **({"statusLine": status_line} if status_line else {}),
        "permissions": {"defaultMode": spec.policies.permission_mode, "deny": deny},
        # a member loads no user settings, and Claude Code's default would delete every project's transcripts after 30 days
        "cleanupPeriodDays": KEEP_TRANSCRIPT_DAYS,
        "hooks": {
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"python3 {shlex.quote(str(b / 'session_start.py'))}",
                            "timeout": 10,
                        },
                        {"type": "command", "command": f"{rules} rules-start", "timeout": 10},
                        {"type": "command", "command": f"{rules} member-wake", "timeout": 10},
                    ]
                }
            ],
            # member-*: the peek (counts only, the hub decides): how a member without the channel hears that messages wait.
            # With the channel on, messages are pushed: no Stop hook of ours beside it (it nudged three times), prompt peek stays
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {"type": "command", "command": f"{rules} rules-prompt", "timeout": 5},
                        {"type": "command", "command": f"{rules} member-prompt", "timeout": 5},
                    ]
                }
            ],
            "Stop": []
            if dev_channel
            else [
                {
                    "hooks": [
                        {"type": "command", "command": f"{rules} member-stop", "timeout": 5},
                        {  # exec: the doorbell watches its parent, which must be Claude and not a shell between
                            "type": "command",
                            "command": f"exec {rules} member-doorbell",
                            "asyncRewake": True,
                            "timeout": 1860,
                        },
                    ]
                }
            ],
            # SIGNED-OUT-HOLD: a turn that died on the login: the hub keeps the wakes (output is ignored by Claude Code)
            "StopFailure": [
                {
                    "matcher": "authentication_failed",
                    "hooks": [
                        {"type": "command", "command": f"{rules} member-login-failed", "timeout": 5}
                    ],
                }
            ],
            # EVIDENCE-GATES P2: what the member ran and changed, for the hub's ledger (prints nothing)
            **{
                event: [
                    {
                        "matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit|Read|mcp__hub__.*|mcp__plugin_agent-hub_hub__.*",
                        "hooks": [
                            {"type": "command", "command": f"{rules} member-evidence", "timeout": 5}
                        ],
                    }
                ]
                for event in ("PostToolUse", "PostToolUseFailure")
            },
            "PreToolUse": [
                {
                    "matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"bash {shlex.quote(str(b / 'forbidden-ops-gate.sh'))}",
                            "timeout": 10,
                        }
                    ],
                },
                {
                    "matcher": "Agent|Task|Workflow|Bash",
                    "hooks": [{"type": "command", "command": f"{rules} rules-gate", "timeout": 5}],
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"env OVERNIGHT_PAUSE_FILE={shlex.quote(str(spec.team_dir / 'PAUSE'))} bash {shlex.quote(str(b / 'pause-gate.sh'))}",
                            "timeout": 10,
                        }
                    ]
                },
            ],
        },
        "env": {
            "AGENT_TEAM_DIR": str(spec.team_dir),
            "AGENT_TEAM_AGENT": m.agent_id,
            **brain_note_env(m),
        },
    }


# How a session starts hub_channel (`sh -c CHANNEL_START hub-channel --directory <repo> python -m hub_channel`): the checkout's
# own .venv, which `exec` makes the helper itself, so no `uv` stays above it holding the lock of uv's cache for as long as the
# session lives. `-P`: nothing in the session's folder is imported. Where that .venv cannot import the helper (none yet, broken,
# or being synced by a deploy), `uv run` as before. The plugin's manifest holds the same line (a test keeps them equal).
CHANNEL_START = (
    'p="$2/.venv/bin/python"; if [ -x "$p" ] && PYTHONPATH="$2" "$p" -P -c "import hub_channel.__main__" 2>/dev/null; '
    'then exec env PYTHONPATH="$2" "$p" -P -m hub_channel; fi; exec uv run "$@"'
)


def render_mcp(hub_url: str, hub_repo: Path, dev_channel: bool = False, brain: str = "") -> dict:
    """The member's hub MCP server. Push is on only with the channel flag: a proxy that long-polls for a Claude that is not listening
    would count as presence, and the hub would not wake the member.

    `brain`: the local Brain server's address, for a member that holds brain:read; it signs in with the same hub token."""
    got = {
        "mcpServers": {
            "hub": {
                "command": "sh",
                "args": [
                    "-c",
                    CHANNEL_START,
                    "hub-channel",
                    "--directory",
                    str(hub_repo),
                    "python",
                    "-m",
                    "hub_channel",
                ],
                "env": {
                    "HUB_URL": hub_url,
                    "HUB_CHANNEL_PUSH": "1" if dev_channel else "0",
                    "HUB_TOKEN": "${HUB_TOKEN}",
                },
            }
        }
    }
    if brain:
        got["mcpServers"]["brain"] = {
            "type": "http",
            "url": brain,
            "headers": {"Authorization": "Bearer ${HUB_TOKEN}"},
        }
    return got


def brain_address(hub_url: str) -> str:
    """The Brain server a member on this machine can reach; "" for a host whose hub is elsewhere (the server listens locally only)."""
    if urlsplit(hub_url).hostname not in ("127.0.0.1", "localhost"):
        return ""
    return (os.environ.get("BRAIN_URL") or "http://127.0.0.1:8710").rstrip("/") + "/mcp"


def brain_state(md: Path, answers: Callable[[str], bool]) -> str:
    """Can this member read the Brain it may read? "ok", "missing" (its config has no Brain server) or "silent" (no answer)."""
    try:
        url = json.loads((md / "mcp.json").read_text())["mcpServers"]["brain"]["url"]
    except (OSError, ValueError, KeyError, TypeError):
        return "missing"
    return "ok" if answers(url.removesuffix("/mcp") + "/healthz") else "silent"


def brain_answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as r:  # noqa: S310 (a local http address the hub's own files name)
            return r.status == 200
    except (OSError, ValueError):
        return False


def token_command(spec: TeamSpec, m: Member, token_cmd: str = "") -> str:
    """The shell that prints this member's hub token. token_cmd: tests and scratch proofs only ("{agent}" = the member's id)."""
    q = shlex.quote
    if not token_cmd and not stores.on_mac():  # no Keychain: the agent's own private file
        return stores.file_command(m.agent_id) + " 2>/dev/null"
    cmd = (
        token_cmd.replace("{agent}", q(m.agent_id))
        or f"security find-generic-password -s {q(KEYCHAIN_ITEM)} -a {q(m.agent_id)} -w"
    ) + " 2>/dev/null"
    if (
        m.existing and not token_cmd
    ):  # an adopted identity that predates the team (the build lead): its own Keychain item, read in place, never copied
        cmd += f" || security find-generic-password -s {q('agent-hub-' + m.agent_id)} -a {q(spec.host)} -w 2>/dev/null"
    return cmd


# Claude Code asks "resume from summary?" for an old, large session (age >= 70 min and >= 100k tokens by default): unattended nobody
# answers, so the thresholds are put out of reach. dialogs.py answers it too, should a version ignore these.
NO_RESUME_PROMPT = "export CLAUDE_CODE_RESUME_THRESHOLD_MINUTES=100000000 CLAUDE_CODE_RESUME_TOKEN_THRESHOLD=2000000000"
# a parent Claude session's variables must not reach a member (the tmux server may have been started from one)
PARENT_VARS = (
    "CLAUDECODE CLAUDE_CODE_SESSION_ID CLAUDE_PID CLAUDE_CODE_MESSAGING_SOCKET CLAUDE_CODE_MESSAGING_TOKEN "
    "CLAUDE_CODE_CHILD_SESSION CLAUDE_CODE_ENTRYPOINT"
)


def adopted_flags(spec: TeamSpec, m: Member) -> list[str]:
    """An adopted member keeps the profile it had: the flags last seen on its command line, else its model and the team's permission
    mode."""
    seen = identity.safe_flags(identity.read_record(member_dir(spec, m)).get("flags"))
    if "--model" not in seen:
        seen = ["--model", m.model, *seen]
    if "--dangerously-skip-permissions" not in seen and "--permission-mode" not in seen:
        mode = spec.policies.permission_mode
        seen += (
            ["--dangerously-skip-permissions"]
            if mode == "bypassPermissions"
            else ["--permission-mode", mode]
        )
    return seen


def autocompact_export(spec: TeamSpec, m: Member, want: int, rule_at: int = 0) -> str:
    """NATIVE-FIRST: Claude Code's own auto-compaction as the net under the team's managed one, for a session it missed. `want` is
    the hub's HUB_TEAM_AUTOCOMPACT_PCT (0 = off). Never below the managed threshold + 5, and nothing where compaction is off. The
    percentage is of the window less about 20k, so it means the same on every model."""
    p = spec.policies
    rule, at = (
        (p.compaction_lead, p.compaction_lead_pct)
        if m.is_lead
        else (p.compaction_members, p.compaction_members_pct)
    )
    if rule == "off":
        return ""
    # COMPACT-ENFORCE: an adopted member always has the net, just above its own `compact_at_pct` (cap 90)
    if spec.observed(m) and rule_at > 0:
        return f"export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={min(rule_at + 5, 90)}\n"
    if want <= 0:
        return ""
    if rule == "pct":
        want = max(want, at + 5)
    return f"export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={min(want, 90)}\n"


def plugin_channel_block(hub_repo: Path) -> str:
    """Shell that sets CHAN to the plugin channel flag, unless TEAM_PLUGIN_CHANNEL=0 or the managed settings file does not allow it
    (then nothing changes: the doorbell and hooks stay). The member's own `hub` server keeps the tools; the plugin's copy only
    pushes (hub_channel/standdown.py tools_elsewhere)."""
    # "/." on purpose: Claude Code drops a plugin server whose command and arguments equal one from --mcp-config, and the member's own
    # `hub` entry is the same line with `--directory <repo>`. Same directory, another string, so both start (seen live, 2.1.358).
    repo = shlex.quote(f"{hub_repo}/.")
    check = shlex.quote(str(hub_repo / "scripts" / "managed_channel_ok.py"))
    return f"""CHAN=()
if [ "${{TEAM_PLUGIN_CHANNEL:-1}}" = 1 ] && python3 -B {check} >/dev/null 2>&1; then
  CHAN=(--channels plugin:agent-hub@agent-infra); export HUB_CHANNEL_PUSH=1 HUB_REPO={repo}
fi
"""


def remote_control_block(spec: TeamSpec, m: Member) -> str:
    """Shell that sets RC to `--remote-control "<team> <member>"` when the member has it on: its own setting, else every
    team's lead (LEAD-REMOTE-CONTROL: Ayman reaches each lead from the Claude app) and nobody else.
    TEAM_REMOTE_CONTROL=1 or 0 overrides it for one launch."""
    on = m.remote_control
    if on is None:
        on = m.is_lead
    name = shlex.quote(f"{spec.slug} {m.agent_id}")
    return f"""RC=()
if [ "${{TEAM_REMOTE_CONTROL:-{int(on)}}}" = 1 ]; then RC=(--remote-control {name}); fi
"""


def account_block(spec: TeamSpec, m: Member) -> str:
    """TEAM-ACCOUNT: which Claude account the member runs on. An adopted team's own member keeps the profile it had."""
    if spec.observed(m):
        return ""
    folder = accounts.team_folder(spec.policies.claude_account)
    if folder is None:
        return "unset CLAUDE_CONFIG_DIR\n"  # the tmux server's shell may have carried another account in
    return f"export CLAUDE_CONFIG_DIR={shlex.quote(str(folder))}\n"


ADOPTED_SETTINGS = "settings-adopted.json"


def adopted_settings(spec: TeamSpec, m: Member | None = None) -> dict:
    """What an adopted member loads on top of its own profile (Claude Code ADDS the hooks of --settings to those it has): the team's
    text at every start and compaction, and nothing else. No permissions, model, deny list or status line: those stay its own. No
    Stop or wake hook either: the agent-hub plugin in its profile rings it and shows what waits."""
    start = shlex.quote(str(spec.team_dir / "bin" / HOOK_SRC.name))
    hook = {"type": "command", "command": f"python3 {start} --adopted", "timeout": 10}
    env = (
        brain_note_env(m) if m else {}
    )  # its plugin's hook reads it; nothing else of its own changes
    return {"hooks": {"SessionStart": [{"hooks": [hook]}]}, **({"env": env} if env else {})}


def render_launch_sh(
    spec: TeamSpec,
    m: Member,
    hub_url: str,
    claude: str = "claude",
    token_cmd: str = "",
    resume_only: bool = False,
    dev_channel: bool = False,
    autocompact_pct: int = 0,
    rule_at: int = 0,
    hub_repo: Path | None = None,
) -> str:
    md = member_dir(spec, m)
    channel = ""
    effort = f"--effort {shlex.quote(m.effort)} " if m.effort else ""
    q = shlex.quote
    get_token = token_command(spec, m, token_cmd)
    fresh = (
        f'if [ -n "${{TEAM_NEW_SESSION:-}}" ]; then SESS=(--session-id "$SID" --name {q(m.window if spec.observed(m) else m.agent_id)}); else echo "no transcript for session $SID: not starting a blank one in its place"; sleep 30; exit 4; fi'
        if resume_only
        else f'SESS=(--session-id "$SID" --name {q(m.agent_id)})'
    )
    mcp = f"--mcp-config {q(str(md / 'mcp.json'))}"
    # only on the hub's HUB_TEAM_DEV_CHANNEL: Claude Code answers this flag with a full-screen security confirmation on every launch
    if dev_channel:
        mcp += " --dangerously-load-development-channels server:hub"
    if spec.observed(m):
        # TASK-204: its OWN profile (user settings, skills, hooks, plugins, MCP servers) plus its identity; nothing restricted
        flags = " ".join(q(f) for f in adopted_flags(spec, m))
        flags += f" --settings {q(str(md / ADOPTED_SETTINGS))}"  # the flags seen never carry one (identity.flags_of)
        if subagents_denied(
            spec, m
        ):  # the one restriction an adopted member takes (its profile is otherwise its own)
            flags += " --disallowedTools " + " ".join(q(t) for t in SUBAGENT_DENY)
        run = f'exec nice -n {TEAM_NICE} {q(claude)} "${{SESS[@]}}" {flags} \\\n  {mcp}'
        # CHANNELS-FOR-TEAM: hub messages arrive in the chat through the plugin's channel, not typed into the pane
        if not dev_channel and "--channels" not in flags:
            channel = plugin_channel_block(hub_repo or repo_root())
            run += ' ${CHAN[@]+"${CHAN[@]}"}'
    else:
        run = (
            f'exec nice -n {TEAM_NICE} {q(claude)} --model {q(m.model)} {effort}"${{SESS[@]}}" --permission-mode {q(spec.policies.permission_mode)} \\\n'
            f"  --setting-sources project,local --settings {q(str(md / 'settings.json'))} \\\n"
            f"  --strict-mcp-config {mcp}"
        )
    kept = "# The hub token is read from the Keychain into the claude process env only: never a file, never a command line."
    missing = f"no token in Keychain item {KEYCHAIN_ITEM}"
    if not stores.on_mac():
        kept = "# The hub token is read from its private file into the claude process env only: never a command line."
        missing = "no private token file for it (0600, in a 0700 folder of this user)"
    remote = remote_control_block(spec, m)
    if "--remote-control" in run:  # the team's own claude flags already ask for it
        remote = ""
    else:
        run += ' ${RC[@]+"${RC[@]}"}'
    return f"""#!/usr/bin/env bash
# Generated by hub_teams for {m.agent_id} (team {spec.slug}). Do not edit: it is rewritten on every launch.
{kept}
set -uo pipefail
cd {q(str(spec.home_dir))} || {{ echo "no team home {spec.home_dir}"; sleep 30; exit 2; }}
HUB_TOKEN="$({get_token} || true)"
[ -n "$HUB_TOKEN" ] || {{ echo "{m.agent_id}: {missing}"; sleep 30; exit 3; }}
unset {PARENT_VARS}
{NO_RESUME_PROMPT}
{account_block(spec, m)}{autocompact_export(spec, m, autocompact_pct, rule_at)}export HUB_TOKEN HUB_URL={q(hub_url)} AGENT_TEAM_DIR={q(str(spec.team_dir))} AGENT_TEAM_AGENT={q(m.agent_id)}
export PATH={q(str(spec.team_dir / "bin"))}:"$PATH"
SID="${{TEAM_SESSION_ID:-{m.session_id}}}"
if ls "${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}"/projects/*/"$SID".jsonl >/dev/null 2>&1; then SESS=(--resume "$SID"); else {fresh}; fi
unset TEAM_SESSION_ID TEAM_NEW_SESSION  # for this start only: whatever the member starts itself (a team, a tmux server) is not this session
{channel}{remote}{run}
"""


def write_member_files(
    spec: TeamSpec,
    m: Member,
    hub_url: str,
    hub_repo: Path | None = None,
    claude: str = "claude",
    token_cmd: str = "",
    resume_only: bool = False,
    dev_channel: bool = False,
    autocompact_pct: int = 0,
    rule_at: int = 0,
) -> Path:
    md = member_dir(spec, m)
    md.mkdir(parents=True, exist_ok=True)
    settings = render_settings(spec, m, dev_channel, account_status_line(spec, m))
    (md / "settings.json").write_text(json.dumps(settings, indent=1) + "\n")
    if spec.observed(m):
        (md / ADOPTED_SETTINGS).write_text(json.dumps(adopted_settings(spec, m), indent=1) + "\n")
    (md / "mcp.json").write_text(
        json.dumps(
            render_mcp(
                hub_url,
                hub_repo or repo_root(),
                dev_channel,
                brain_address(hub_url) if m.brain else "",
            ),
            indent=1,
        )
        + "\n"
    )
    sh = md / "launch.sh"
    sh.write_text(
        render_launch_sh(
            spec,
            m,
            hub_url,
            claude,
            token_cmd,
            resume_only,
            dev_channel,
            autocompact_pct,
            rule_at,
            hub_repo,
        )
    )
    _exe(sh)
    return sh


class AdoptedTeam(RuntimeError):
    """An adopted team's windows belong to someone else: launching, restarting or killing them is refused here, whatever called."""


def _never_adopted(spec: TeamSpec) -> None:
    if spec.adopted:
        raise AdoptedTeam(
            f"{spec.slug} is adopted: its tmux windows are never launched or stopped as a team by the host (restore_member only)"
        )


@dataclass
class LaunchResult:
    started: list[str]
    already_up: list[str]
    failed: list[str]


class TeamLauncher:
    def __init__(
        self,
        tmux: Tmux,
        hub_url: str,
        hub_repo: Path | None = None,
        claude: str = "claude",
        settle_timeout: float = 90.0,
        sleep=None,
        token_cmd: str = "",
    ):
        self.t, self.hub_url, self.hub_repo, self.claude = tmux, hub_url, hub_repo, claude
        self.settle_timeout = settle_timeout
        self.token_cmd = token_cmd
        self.show: Callable[[TeamSpec], None] | None = None  # opens a terminal window on this Mac
        self.dev_channel = False  # the hub's HUB_TEAM_DEV_CHANNEL, as it last told this host
        self.autocompact_pct = 0  # the hub's HUB_TEAM_AUTOCOMPACT_PCT, likewise
        self.compact_at: dict[
            str, int
        ] = {}  # agent -> its `compact_at_pct`, as the hub last told this host
        self.pipeline_truth = (
            False  # the hub's HUB_PIPELINE_TRUTH: only then are git hooks installed
        )
        self._sleep = sleep
        self.procs: Callable[[], list[tuple[int, str]] | None] = list_processes
        self.kill: Callable[[int, int], None] = os.kill
        self.clock: Callable[[], float] = time.monotonic

    def _sleep_for(self, s: float) -> None:
        (self._sleep or time.sleep)(s)

    def member_alive(self, spec: TeamSpec, m: Member) -> bool:
        """The window exists AND its foreground process is not a bare shell (claude exited and tmux kept the pane)."""
        s = spec.tmux_session
        if not self.t.has_session(s) or m.window not in self.t.windows(s):
            return False
        return self.t.pane_command(s, m.window) not in SHELLS

    def write_files(self, spec: TeamSpec, m: Member) -> Path:
        return write_member_files(
            spec,
            m,
            self.hub_url,
            self.hub_repo,
            self.claude,
            self.token_cmd,
            resume_only=spec.observed(m),
            dev_channel=self.dev_channel,
            autocompact_pct=self.autocompact_pct,
            rule_at=self.compact_at.get(m.agent_id, 0),
        )

    def register_wake(self, spec: TeamSpec, m: Member, session_id: str) -> bool:
        """TEAM-WAKE-FROM-START, healing: run the member's own `member-wake` hook for a RUNNING member (nothing is typed, nothing
        restarted). Its token is read by that one shell into its env only."""
        pane = self.t.pane_id(spec.tmux_session, m.window)
        hook = spec.team_dir / "bin" / "hub_hook.py"
        if not pane or not session_id or not hook.is_file():
            return False
        q = shlex.quote
        script = (
            f'HUB_TOKEN="$({token_command(spec, m, self.token_cmd)} || true)"; [ -n "$HUB_TOKEN" ] || exit 3; '
            f"export HUB_TOKEN; exec python3 {q(str(hook))} member-wake"
        )
        server = self.t.server(self.t.label(spec.tmux_session))
        env = {
            **os.environ,
            "TMUX_PANE": pane,
            # as inside the pane: the hook records which server it is in
            "TMUX": f"{server[1]},{server[0]},0" if server else "",
            "HUB_URL": self.hub_url,
            "AGENT_TEAM_AGENT": m.agent_id,
            "AGENT_TEAM_DIR": str(spec.team_dir),
        }
        try:
            r = subprocess.run(
                ["bash", "-c", script],
                input=json.dumps({"session_id": session_id, "cwd": str(spec.home_dir)}),
                text=True,
                capture_output=True,
                timeout=25,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0

    def token_available(self, spec: TeamSpec, m: Member) -> bool:
        """Would launch.sh get a token? Asked before a LIVE member is replaced. The value stays inside that one shell: only the exit
        status comes back."""
        script = f'[ -n "$({token_command(spec, m, self.token_cmd)} || true)" ]'
        try:
            r = subprocess.run(["bash", "-c", script], capture_output=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0

    def start_member(self, spec: TeamSpec, m: Member) -> bool:
        if spec.observed(m):
            _never_adopted(spec)
        return self._open_window(spec, m)

    def restore_member(self, spec: TeamSpec, m: Member, session_id: str) -> bool:
        """TASK-204, the ONE way an adopted member is (re)started: resume `session_id` (never a blank session) under its existing hub
        identity. The supervisor calls this only for a window that is missing or dead, or idle without its identity."""
        install_bin(spec)
        return self._open_window(spec, replace(m, session_id=session_id))

    def _open_window(self, spec: TeamSpec, m: Member) -> bool:
        sh = self.write_files(spec, m)
        if self.pipeline_truth:
            install_git_hooks(Path(spec.home_dir))
        # in config, so no trust prompt needs answering. Busy = nothing is killed or started now; the supervisor tries again
        folder = None if spec.observed(m) else accounts.team_folder(spec.policies.claude_account)
        if trust.ensure_trusted(spec.home_dir, trust.config_path(folder)) is None:
            return False
        cmd = f"bash {shlex.quote(str(sh))}"
        s = spec.tmux_session
        if self.t.has_session(s) and m.window in self.t.windows(s):
            self.t.kill_window(s, m.window)  # replaced; killing the last window ends the session
        if self.t.has_session(s):
            return self.t.new_window(s, m.window, str(spec.home_dir), cmd)
        return self.t.new_session(s, m.window, str(spec.home_dir), cmd)

    def settle_member(
        self, spec: TeamSpec, m: Member, on_dialog: Callable[[str], None] | None = None
    ) -> bool:
        kw = {"sleep": self._sleep} if self._sleep else {}
        return dialogs.settle(
            lambda: self.t.pane(spec.tmux_session, m.window, 40),
            lambda k: self.t.key(spec.tmux_session, m.window, k),
            timeout=self.settle_timeout,
            on_dialog=on_dialog,
            gone=lambda: not self.member_alive(spec, m),
            **kw,
        )

    def launch(
        self,
        spec: TeamSpec,
        members: list[Member] | None = None,
        on_member: Callable[[Member, str], None] | None = None,
    ) -> LaunchResult:
        """Start every (or the given) member that is not already running. Idempotent: a running member is left alone."""
        if members is None or any(spec.observed(m) for m in members):
            _never_adopted(spec)
        if why := accounts.not_ready(spec.policies.claude_account):
            raise SpecError(why)
        install_bin(spec)
        res = LaunchResult([], [], [])
        for m in members if members is not None else list(spec.members):
            if self.member_alive(spec, m):
                res.already_up.append(m.agent_id)
                continue
            if not self.start_member(spec, m):
                res.failed.append(m.agent_id)
                if on_member:
                    on_member(m, "failed to create tmux window")
                continue
            ok = self.settle_member(spec, m)
            (res.started if ok else res.failed).append(m.agent_id)
            if on_member:
                on_member(
                    m, "up" if ok else "started but the prompt never showed (dialog or login?)"
                )
        return res

    def show_team(self, spec: TeamSpec) -> None:
        if self.show is not None and not spec.adopted:
            self.show(spec)

    def stragglers(
        self, spec: TeamSpec, members: list[Member] | None = None
    ) -> list[tuple[int, str]]:
        """Processes of this team (or of the given members) still alive on this machine: any whose command line names a member's
        session id (claude) or runs its launch.sh by its exact path. A process that merely names a file in a member folder (an
        editor, rsync, git) is NOT the team's. (pid, command), the supervisor's own process never among them. Raises NotChecked when
        `ps` does not say, twice."""
        keys = [
            k
            for m in (members if members is not None else spec.members)
            for k in (m.session_id, str(member_dir(spec, m) / "launch.sh"))
            if k
        ]
        me = os.getpid()
        rows = self.procs()
        if rows is None:
            rows = self.procs()  # once more: a loaded machine can time one `ps` out
        if rows is None:
            raise NotChecked(
                f"{spec.slug}: could not check what is still running (`ps` failed twice), so nothing is called stopped"
            )
        return [(pid, cmd) for pid, cmd in rows if pid != me and any(k in cmd for k in keys)]

    def _end_processes(self, spec: TeamSpec, members: list[Member] | None) -> list[tuple[int, str]]:
        """TERM then KILL by pid whatever of the team (or the given members) is still running; what remains after the grace."""
        left = self.stragglers(spec, members)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not left:
                break
            for pid, _ in left:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    self.kill(pid, sig)
            end = self.clock() + STOP_GRACE_S
            while left and self.clock() < end:
                self._sleep_for(0.2)
                left = self.stragglers(spec, members)
        return left

    def stop(self, spec: TeamSpec) -> None:
        """TEAMS-STOP-RESUME: close the terminals, then CHECK. The tmux session is killed; any process of the team that is still
        there (a claude that ignored the hang-up, a launch.sh) is found by its session id and killed by pid; if one still remains
        this raises StopIncomplete, so a Stop that did not stop is never reported as stopped."""
        _never_adopted(spec)
        self.t.kill_session(spec.tmux_session)
        left = self._end_processes(spec, None)
        if left or self.t.has_session(spec.tmux_session):
            pids = ", ".join(str(pid) for pid, _ in left)
            raise StopIncomplete(
                f"{spec.slug}: {'processes ' + pids + ' are' if left else 'the tmux session is'} still running after the stop"
            )

    def stop_member(self, spec: TeamSpec, m: Member) -> None:
        """TEAMS-MEMBER-STOP: close ONE member's window and end its processes, the others untouched; checked by process like stop()."""
        _never_adopted(spec)
        s = spec.tmux_session
        if self.t.has_session(s) and m.window in self.t.windows(s):
            self.t.kill_window(s, m.window)
        left = self._end_processes(spec, [m])
        if left or (self.t.has_session(s) and m.window in self.t.windows(s)):
            pids = ", ".join(str(pid) for pid, _ in left)
            raise StopIncomplete(
                f"{m.agent_id}: {'processes ' + pids + ' are' if left else 'the window is'} still running after the stop"
            )


def transcript_for(session_id: str, projects_dir: Path | None = None) -> Path | None:
    """Fixed session ids make the transcript findable: `~/.claude/projects/<any project dir>/<session id>.jsonl`, or the same in
    another account's folder (~/.claude-b). The newest one, when a team changed accounts."""
    if projects_dir:
        bases = [projects_dir]
    else:
        main = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
        bases = [main / "projects", *Path.home().glob(".claude-*/projects")]
    hits = sorted(
        (p for b in bases for p in b.glob(f"*/{session_id}.jsonl")), key=lambda p: p.stat().st_mtime
    )
    return hits[-1] if hits else None
