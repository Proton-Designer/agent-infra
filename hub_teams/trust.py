"""Folder trust for a team's OWN home directory, written into Claude Code's config before a member is launched (TASK-204 review), so
that no code ever has to say yes to a prompt it read off the screen. The key is `projects[<real path>].hasTrustDialogAccepted`
(Claude Code 2.1.332). Only that one directory; never the user's home or anything above it; an unreadable config is left alone."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path


def config_path() -> Path | None:
    explicit = os.environ.get("TEAM_CLAUDE_CONFIG")
    if explicit:
        return Path(explicit)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None  # a test run never writes the real config
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


def ensure_trusted(home_dir: Path, config: Path | None = None) -> bool:
    """True when the key was written now."""
    config = config or config_path()
    real = Path(os.path.realpath(home_dir))
    user = Path(os.path.realpath(Path.home()))
    if config is None or not real.is_dir() or real == user or real in user.parents:
        return False
    try:
        data = json.loads(config.read_text())
        mode = stat.S_IMODE(config.stat().st_mode)
    except FileNotFoundError:
        data, mode = {}, 0o600
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not isinstance(data.setdefault("projects", {}), dict):
        return False
    project = data["projects"].setdefault(str(real), {})
    if not isinstance(project, dict) or project.get("hasTrustDialogAccepted") is True:
        return False
    project["hasTrustDialogAccepted"] = True
    fd, tmp = tempfile.mkstemp(prefix=".claude.json.", dir=config.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.chmod(tmp, mode)
        os.replace(tmp, config)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        return False
    return True
