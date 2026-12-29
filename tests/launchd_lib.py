"""Call one function of integrations/launchd/lib.sh, the way the installers and prod.sh do."""

from __future__ import annotations

import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "integrations" / "launchd" / "lib.sh"


def call(
    name: str, *args: object, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail; . "{LIB}"; {name} "$@"', "bash", *map(str, args)],
        capture_output=True, text=True, timeout=60, env=env,
    )  # fmt: skip


def plist_is_valid(path: Path) -> bool:
    """`plutil -lint` on macOS; elsewhere Python reads it."""
    return call("plist_lint", path).returncode == 0
