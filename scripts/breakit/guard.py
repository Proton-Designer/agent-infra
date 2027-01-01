"""What the drill's copy may use, as an allow list: its own root folder, ports of its own range, launchd labels of its own prefix,
processes it started itself. Anything else is refused before it is touched, so a wrong setting stops the drill instead of reaching
the live system."""

from __future__ import annotations

import socket
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

PORTS = range(18700, 18800)
LIVE_PORTS = frozenset({7474, 7687, 8700, 8710, 8711, 11434})
LABEL_PREFIX = "com.agent-infra-drill."
# where the live system (and the people's own work) lives, under the real home; the copy's root may be none of these, hold none
# of them and lie in none of them
LIVE_FOLDERS = (
    "Library/Application Support/agent-infra", "Library/Logs/agent-infra", "Library/LaunchAgents", ".local/state/agent-teams",
    ".local/state/agent-jobs", ".config/agent-infra", ".claude", "dev",
)  # fmt: skip
# settings that may name a folder or a file: each must lie in the copy's root
PATH_KEYS = ("HOME", "TMPDIR", "TMUX_TMPDIR", "TEAMS_STATE_DIR", "AGENT_JOBS_DIR", "AGENT_INFRA_DATA", "AGENT_INFRA_LOGS",
             "AGENT_INFRA_AGENTS", "AGENTS_DIR", "CLAUDE_CONFIG_DIR")  # fmt: skip
PATH_ENDINGS = ("_PATH", "_FILE", "_DIR")  # of HUB_, BRAIN_, TEAM_ settings
OWN_PREFIXES = ("HUB_", "BRAIN_", "NEO4J_", "TEAM_", "TEAMS_", "WATCHDOG_", "AGENT_")


URL_SCHEMES = ("http://", "https://", "ws://", "wss://", "bolt://", "neo4j://")


class Refused(RuntimeError):
    """The drill would have reached something that is not its own."""


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def root(path: Path, home: Path) -> Path:
    """The copy's root folder, resolved, if it may be one."""
    real = path.resolve()
    home = home.resolve()
    if _within(home, real):
        raise Refused(f"the drill's folder may not hold the home folder: {real}")
    for name in LIVE_FOLDERS:
        live = (home / name).resolve()
        if _within(real, live) or _within(live, real):
            raise Refused(f"the drill's folder may not be, hold or lie in {live}: {real}")
    return real


def inside(path: str | Path, folder: Path) -> Path:
    """`path` as it really is, refused unless it lies in the copy's root (a link that leaves it counts as outside)."""
    real = Path(path).resolve()
    if not _within(real, folder.resolve()):
        raise Refused(f"not in the drill's folder: {path}")
    return real


def port(number: int, free: bool = False) -> int:
    if number in LIVE_PORTS or number not in PORTS:
        raise Refused(f"port {number} is not one of the drill's ({PORTS.start}-{PORTS.stop - 1})")
    if free and listening(number):
        raise Refused(f"port {number} is in use: something else is running there")
    return number


def listening(number: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", number)) == 0


def label(name: str) -> str:
    if not name.startswith(LABEL_PREFIX) or len(name) == len(LABEL_PREFIX) or "/" in name:
        raise Refused(f"launchd label {name!r} is not one of the drill's ({LABEL_PREFIX}*)")
    return name


def url(value: str) -> str:
    """Only this machine, only a drill port."""
    got = urlsplit(value)
    if got.hostname != "127.0.0.1" or got.port is None:
        raise Refused(f"a drill setting points outside the copy: {value}")
    port(got.port)
    return value


def env(settings: Mapping[str, str], folder: Path) -> dict[str, str]:
    """The environment a process of the copy is started with, checked setting by setting."""
    out = dict(settings)
    for key, value in out.items():
        if not value:
            continue
        own = key.startswith(OWN_PREFIXES)
        if key in PATH_KEYS or (own and key.endswith(PATH_ENDINGS)):
            inside(value, folder)
        elif key.endswith("_PORT") and own:
            port(int(value))
        elif value.startswith(URL_SCHEMES):
            url(value)
    for needed in (
        "HOME",
        "TMPDIR",
        "TMUX_TMPDIR",
    ):  # without these a process falls back to the live ones
        if not out.get(needed):
            raise Refused(f"the copy's environment has no {needed}")
    if not Path(
        out["TMUX_TMPDIR"]
    ).is_dir():  # tmux then uses /tmp, where the live server's socket is, and says nothing
        raise Refused(f"TMUX_TMPDIR is not a folder: {out['TMUX_TMPDIR']}")
    if "TMUX" in out:
        raise Refused("TMUX is set: tmux would talk to the server this drill runs in")
    return out
