#!/usr/bin/env python3
"""TEAM-HOOKS dry run: which team repositories would get the pipeline git hooks at the next supervisor start. Reads a COPY of the hub
database for the teams' folders and looks at each repository's hooks; writes nothing anywhere.

python scripts/team_hooks_dry_run.py /path/to/copy-of-hub.db
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub_teams import launcher


def main(path: str) -> int:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    teams = con.execute("SELECT id, home_dir, status FROM teams ORDER BY id").fetchall()
    for slug, home, status in teams:
        home = Path(home or "")
        if not (home / ".git").exists():
            print(f"{slug:24} {home}  not a git repository: nothing to install")
            continue
        behind = launcher.git_hooks_behind(home)
        if not behind:
            print(f"{slug:24} {home}  current")
            continue
        found = subprocess.run(
            ["git", "-C", str(home), "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()  # fmt: skip
        theirs = [
            n
            for n in behind
            if (Path(found) / n).exists()
            and launcher.MARK_OURS not in (Path(found) / n).read_text(errors="replace")[:4000]
        ]
        note = f"; NOT OURS, left alone: {theirs}" if theirs else ""
        print(f"{slug:24} {home}  WOULD INSTALL {behind}{note}  (team {status})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
