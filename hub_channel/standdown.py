"""COMMS-LEFTOVERS: the Agent Hub plugin brings its own `hub` server. A session that was ALSO started with one (a team member's
`--mcp-config`, a user-scope entry) then carries every hub tool twice and is told the same rules twice. The plugin's copy stands
down (no tools, no push, one line) when, and only when, the other one is the same hub with the same identity and does everything
this one would. When in doubt it stays: a session must never be left without hub tools.

Looked at: the files given to Claude with `--mcp-config` (read from its command line), the user-scope servers of ~/.claude.json,
and, when CLAUDE_PROJECT_DIR is set, that project's local servers and its approved .mcp.json ones. HUB_CHANNEL_PLUGIN_TOOLS=always
keeps the plugin's tools. Nothing read here is logged or shown: only which kind of place was found."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping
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
    """Does this configured server give the session everything ours would: the same hub, the same identity, push if we push?"""
    if not isinstance(server, dict):
        return False
    mine = env.get("HUB_URL") or DEFAULT_URL
    pushing = env.get("HUB_CHANNEL_PUSH", "") in ON
    args = [str(a) for a in server.get("args") or []]
    if "hub_channel" in args or any(a.endswith("hub_channel") for a in args):
        theirs = {k: _expand(v, env) for k, v in (server.get("env") or {}).items()}
        merged = {**env, **theirs}  # what that process would see
        if not _same_url(merged.get("HUB_URL") or DEFAULT_URL, mine):
            return False
        if any(
            (merged.get(k) or "") != (env.get(k) or "")
            for k in ("HUB_TOKEN", "HUB_TOKEN_FILE", "HUB_SESSION_DIR")
        ):
            return False
        return not pushing or merged.get("HUB_CHANNEL_PUSH", "") in ON
    url = server.get("url")  # the hub's HTTP endpoint named directly: it never pushes
    if not url or pushing or not env.get("HUB_TOKEN"):
        return False
    auth = _expand((server.get("headers") or {}).get("Authorization", ""), env)
    return _same_url(_expand(url, env), mine) and auth == f"Bearer {env['HUB_TOKEN']}"


def _ps(pid: int) -> tuple[int, str]:
    out = subprocess.run(
        ["ps", "-o", "ppid=,command=", "-p", str(pid)], capture_output=True, text=True, timeout=3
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


def _launch_files(pid: int, parents: Parents) -> list[Path]:
    """From the nearest ancestor that was given --mcp-config (we are started by `uv`, which Claude started)."""
    for _ in range(6):
        if pid <= 1:
            break
        pid_up, command = parents(pid)
        if "--strict-mcp-config" in command:
            return []  # then Claude loads no plugin servers anyway: nothing to decide
        if files := config_files(command):
            return files
        pid = pid_up
    return []


def _read(path: Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _configured(env: Mapping[str, str], pid: int, parents: Parents) -> Iterator[tuple[str, Any]]:
    for path in _launch_files(pid, parents):
        for server in (_read(path).get("mcpServers") or {}).values():
            yield "--mcp-config", server
    home = Path(env.get("CLAUDE_CONFIG_DIR") or env.get("HOME") or Path.home())
    mine = _read(home / ".claude.json")
    for server in (mine.get("mcpServers") or {}).values():
        yield "your user configuration", server
    project = env.get("CLAUDE_PROJECT_DIR")
    if not project:
        return
    entry = (mine.get("projects") or {}).get(project) or {}
    for server in (entry.get("mcpServers") or {}).values():
        yield "this project's local configuration", server
    approved = set(entry.get("enabledMcpjsonServers") or [])
    for name, server in (_read(Path(project) / ".mcp.json").get("mcpServers") or {}).items():
        if name in approved or entry.get("enableAllProjectMcpServers") is True:
            yield "this project's .mcp.json", server


def other_server(
    env: Mapping[str, str] | None = None, pid: int | None = None, parents: Parents = _ps
) -> str:
    """Where the session already has a server that covers ours, or "" (always "" unless we are the plugin's copy)."""
    env = os.environ if env is None else env
    if env.get("HUB_CHANNEL_PLUGIN") != "1" or env.get("HUB_CHANNEL_PLUGIN_TOOLS") == "always":
        return ""
    try:
        for where, server in _configured(env, os.getppid() if pid is None else pid, parents):
            if covers(server, env):
                return where
    except Exception:  # noqa: BLE001 - not knowing means we stay
        return ""
    return ""


STOOD_DOWN = (
    "This session already has the Agent Hub tools from {where} (the same hub and identity): use that server. "
    "The plugin's copy offers no tools."
)
