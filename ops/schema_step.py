"""Can the code before a migration still run on the schema after it? Asked by scripts/prod.sh: the plan of a deploy says it for every
new migration, and a rollback (code goes back, the database does not) says which of them is in the way.

A migration that only adds (a table, a plain index, a column that may be empty or has a default) is fine for older code, which never
names it; so are rows and unique indexes of a table the same file makes, and a
row put in only where there was none. Everything else may not be: a dropped or rebuilt table, a
unique index on an older table, a trigger, changed rows. A file that knows better
says so in a comment of its own line: `-- old code: ok` or `-- old code: breaks (why)`."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

FOLDER = "hub/db/migrations"
_SAID = re.compile(r"^--\s*old code:\s*(ok|breaks)\b\s*(.*)$", re.I | re.M)
_ADDS = re.compile(
    r"CREATE\s+TABLE\b|CREATE\s+INDEX\b|ALTER\s+TABLE\s+\S+\s+ADD\b|INSERT\s+OR\s+IGNORE\b", re.I
)  # a virtual or temporary table, a unique index and a trigger are not in it


_MAKES = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"\[`]?(\w+)", re.I)
_OF = re.compile(
    r"(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|CREATE\s+UNIQUE\s+INDEX\s.*?\bON)\s+[\"\[`]?(\w+)", re.I
)


def _statements(sql: str) -> list[str]:
    # texts and comments in one pass, whichever begins first: a text may hold `--` or `;`, a comment an apostrophe
    bare = re.sub(
        r"('(?:[^']|'')*')|--[^\n]*|/\*.*?\*/", lambda m: "''" if m[1] else " ", sql, flags=re.S
    )
    return [" ".join(s.split()) for s in bare.split(";") if s.strip()]


def in_the_way(sql: str) -> str:
    """Why older code may not run on it; "" when it can."""
    said = _SAID.search(sql)
    if said:
        return "" if said[1].lower() == "ok" else (said[2].strip(" ()") or "the file says so")
    new: set[str] = set()
    for s in _statements(sql):
        if made := _MAKES.match(s):
            new.add(made[1].lower())
        if (of := _OF.match(s)) and of[1].lower() in new:
            continue
        if not _ADDS.match(s):
            return " ".join(s.split()[:3]).lower()
        if re.match(r"ALTER\b", s, re.I) and re.search(r"\bNOT\s+NULL\b", s, re.I) and not re.search(r"\bDEFAULT\b", s, re.I):  # fmt: skip
            return "a new column that must be filled"
    return ""


def between(repo: Path, old: str, new: str) -> list[tuple[str, str]]:
    """(file name, why older code may not run on it) of every migration that `new` has and `old` has not."""

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout  # fmt: skip

    names = git("diff", "--name-only", "--diff-filter=AMR", old, new, "--", FOLDER).split()
    return [
        (Path(n).name, in_the_way(git("show", f"{new}:{n}")))
        for n in sorted(names)
        if n.endswith(".sql")
    ]
