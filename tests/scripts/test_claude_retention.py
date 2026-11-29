"""scripts/claude-retention.sh: transcripts kept a year, in a temp config dir only."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "claude-retention.sh"


def run(config: Path, *args: str) -> str:
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(config)}
    done = subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def read(config: Path) -> dict[str, object]:
    return json.loads((config / "settings.json").read_text())


def test_sets_a_year_once_and_keeps_the_rest(tmp_path: Path):
    config = tmp_path / "cfg"
    assert "would set" in run(config, "--dry-run") and not config.exists()
    run(config)
    assert read(config) == {"cleanupPeriodDays": 365}
    (config / "settings.json").write_text('{"model": "x", "cleanupPeriodDays": 30}')
    (config / "settings.json").chmod(0o600)
    run(config)
    assert read(config) == {"model": "x", "cleanupPeriodDays": 365}
    assert (config / "settings.json").stat().st_mode & 0o777 == 0o600
    assert run(config).startswith("ok")


def test_a_longer_value_and_a_broken_file_are_left_alone(tmp_path: Path):
    f = tmp_path / "settings.json"
    for body in ('{"cleanupPeriodDays": 9000}', "{not json", "[1]"):
        f.write_text(body)
        run(tmp_path)
        assert f.read_text() == body
