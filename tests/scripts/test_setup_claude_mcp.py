"""scripts/setup-claude-mcp.sh from ANOTHER working directory, in a temp account config dir with a fake claude: it installs
the permission allow list (with the system python3, which has none of the repo's packages), registers what is missing, and a
second run leaves the settings as they are."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_runs_from_another_directory_and_installs_the_allow_list_once(tmp_path: Path):
    bin_, cfg, log = tmp_path / "bin", tmp_path / "cfg", tmp_path / "claude.log"
    bin_.mkdir()
    claude = bin_ / "claude"
    claude.write_text('#!/bin/sh\necho "$*" >> "$LOG"\n[ "$1 $2" = "mcp get" ] && exit 1\nexit 0\n')
    claude.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "CLAUDE_CONFIG_DIR": str(cfg),  # never the real account's settings
        "PATH": f"{bin_}:/usr/bin:/bin",
        "LOG": str(log),
    }

    def run() -> subprocess.CompletedProcess[str]:
        script = str(ROOT / "scripts" / "setup-claude-mcp.sh")
        return subprocess.run(
            ["bash", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120
        )

    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    settings = (cfg / "settings.json").read_text()
    assert "mcp__hub__send" in json.loads(settings)["permissions"]["allow"]
    assert "mcp add --transport http --scope local cloudflare-api" in log.read_text()
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    assert (cfg / "settings.json").read_text() == settings
