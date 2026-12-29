"""COMMS-LEFTOVERS: the Agent Hub plugin brings its own `hub` server. A session that was ALSO started with one (a team member's
`--mcp-config`) then carries every hub tool twice. The plugin's copy stands down (no tools, no push, one line) ONLY when the
Claude that started it was itself handed an enabled hub server for the same hub and identity. When in doubt it stays: a session
must never be left without hub tools.

Only one thing is believed: the `--mcp-config` files on the command line of the NEAREST Claude above us (never one further out,
whose servers are not ours, and nothing inherited through the environment). User, local and project configuration is not read:
whether those are enabled, and which one of a name wins, cannot be told from here. HUB_CHANNEL_PLUGIN_TOOLS=always keeps the
plugin's tools. Nothing read here is logged or shown."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_URL = "http://127.0.0.1:8700"
ON = ("1", "true", "yes")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
Parents = Callable[[int], tuple[int, str]]  # pid -> (its parent, its command line)


def _expand(value: Any, env: Mapping[str, str]) -> str:
    return _VAR.sub(lambda m: env.get(m[1]) or m[2] or "", str(value))


def _same_url(a: str, b: str) -> bool:
    def key(url: str) -> tuple[str, str, int | None, str]:
        u = urlsplit(url.rstrip("/").removesuffix("/mcp"))
        host = (u.hostname or "").lower()
        return u.scheme, "127.0.0.1" if host in ("localhost", "::1") else host, u.port, u.path

    try:
        return key(a) == key(b)
    except ValueError:
        return False


def covers(server: Any, env: Mapping[str, str]) -> bool:
    """Would this configured server give the session everything ours would: the same hub, the same identity, push if we push?
    Only a hub_channel counts (an HTTP entry reports no context use), and only one that can start."""
    if not isinstance(server, dict) or server.get("disabled") or not server.get("command"):
        return False
    args = [str(a) for a in server.get("args") or []]
    if "hub_channel" not in args:
        return False
    for at, arg in enumerate(args):  # a checkout that is gone starts nothing
        flag, joined, path = arg.partition("=")
        if flag not in ("--directory", "--project"):
            continue
        if not joined:
            path = args[at + 1] if at + 1 < len(args) else ""
        if not path or not (Path(_expand(path, env)) / "hub_channel" / "__main__.py").is_file():
            return False
    theirs = {k: _expand(v, env) for k, v in (server.get("env") or {}).items()}
    merged = {**env, **theirs}  # what that process would see
    if not _same_url(merged.get("HUB_URL") or DEFAULT_URL, env.get("HUB_URL") or DEFAULT_URL):
        return False
    if any(
        (merged.get(k) or "") != (env.get(k) or "")
        for k in ("HUB_TOKEN", "HUB_TOKEN_FILE", "HUB_SESSION_DIR")
    ):
        return False
    return env.get("HUB_CHANNEL_PUSH", "") not in ON or merged.get("HUB_CHANNEL_PUSH", "") in ON


def _ps(pid: int) -> tuple[int, str]:
    out = subprocess.run(
        ["ps", "-ww", "-o", "ppid=,command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=3,
    ).stdout.strip()
    parent, _, command = out.partition(" ")
    return (int(parent), command.strip()) if parent.isdigit() else (0, "")


def config_files(command: str) -> list[Path]:
    """The files after --mcp-config on a command line as `ps` shows it (unquoted, so a path with spaces is rebuilt word by word)."""
    found: list[Path] = []
    for part in re.split(r"\s--mcp-config(?:\s+|=)", command)[1:]:
        words = re.split(r"\s--\S", part, maxsplit=1)[0].split(" ")
        start = 0
        for end in range(1, len(words) + 1):
            candidate = Path(" ".join(words[start:end]))
            if candidate.is_absolute() and candidate.is_file():
                found.append(candidate)
                start = end
    return found


def _is_claude(command: str) -> bool:
    words = command.split()
    first = words[0] if words else ""
    # a false yes only ends the walk earlier, and the plugin keeps its tools: loose matching is the safe side
    return (
        Path(first).name == "claude"
        or "/claude/versions/" in first
        or any(sdk in command for sdk in ("claude-code/cli", "claude-agent-sdk/cli"))
    )


def _launch_files(pid: int, parents: Parents) -> list[Path]:
    """What the NEAREST Claude above us was given with --mcp-config (we are started by `uv`, which it started)."""
    for _ in range(6):
        if pid <= 1:
            break
        pid_up, command = parents(pid)
        if _is_claude(command):
            # --strict-mcp-config loads no plugin servers at all: nothing to decide
            return [] if "--strict-mcp-config" in command else config_files(command)
        pid = pid_up
    return []


def _read(path: Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _switched_off(env: Mapping[str, str]) -> set[str]:
    """Every server name switched off anywhere in ~/.claude.json: which project's list applies to us is not something to guess."""
    mine = _read(
        Path(env.get("CLAUDE_CONFIG_DIR") or env.get("HOME") or Path.home()) / ".claude.json"
    )
    off: set[str] = set()
    for entry in [mine, *(mine.get("projects") or {}).values()]:
        if isinstance(entry, dict):
            for key in ("disabledMcpServers", "disabledMcpjsonServers"):
                off |= {str(x) for x in entry.get(key) or []}
    return off


def other_server(
    env: Mapping[str, str] | None = None, pid: int | None = None, parents: Parents = _ps
) -> str:
    """Where the session already has a server that covers ours, or "" (always "" unless we are the plugin's copy)."""
    env = os.environ if env is None else env
    if env.get("HUB_CHANNEL_PLUGIN") != "1" or env.get("HUB_CHANNEL_PLUGIN_TOOLS") == "always":
        return ""
    try:
        servers: dict[
            str, Any
        ] = {}  # by name: a later file's entry of the same name is the one Claude runs
        for path in _launch_files(os.getppid() if pid is None else pid, parents):
            servers.update(_read(path).get("mcpServers") or {})
        off = _switched_off(env)
        if any(name not in off and covers(server, env) for name, server in servers.items()):
            return "--mcp-config"
    except Exception:  # noqa: BLE001 - not knowing means we stay
        return ""
    return ""


def tools_elsewhere(
    env: Mapping[str, str] | None = None, pid: int | None = None, parents: Parents = _ps
) -> str:
    """CHANNELS-FOR-TEAM: the session's own hub server covers every tool but does not push, and we were asked to push: our tools
    stand down and only the channel stays (one set of tools, one pusher). "" otherwise, also when `other_server` covers both."""
    env = os.environ if env is None else env
    if env.get("HUB_CHANNEL_PUSH", "") not in ON or other_server(env, pid, parents):
        return ""
    return other_server({**env, "HUB_CHANNEL_PUSH": ""}, pid, parents)


PUSH_ONLY = (
    "This session already has the Agent Hub tools from {where} (the same hub and identity): use that server for every hub call. "
    "The plugin's copy offers no tools; it only delivers incoming messages."
)

STOOD_DOWN = (
    "This session already has the Agent Hub tools from {where} (the same hub and identity): use that server. "
    "The plugin's copy offers no tools."
)
