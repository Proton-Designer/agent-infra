"""C7: a rollback puts the code back and leaves the database. A new database step that older code may not run on says so itself,
in a line of its own, before it can be released: `-- old code: breaks (why)`, or `-- old code: ok` where the check is wrong."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ops.schema_step import FOLDER, in_the_way

SINCE = 93  # the steps before this rule are as they are
MARKED = re.compile(r"^--\s*old code:\s*(ok|breaks)\b", re.I | re.M)


def unmarked(sql: str) -> str:
    """Why this step needs a line of its own and has none; "" when it is fine."""
    return "" if MARKED.search(sql) else in_the_way(sql)


@pytest.mark.guard
def test_a_new_step_older_code_may_not_run_on_says_so_itself():
    folder = Path(__file__).resolve().parents[1] / FOLDER
    new = [p for p in sorted(folder.glob("*.sql")) if int(p.name.split("_")[0]) > SINCE]
    assert {p.name: why for p in new if (why := unmarked(p.read_text()))} == {}


def test_the_rule_itself():
    assert unmarked("CREATE TABLE a (x TEXT);") == ""
    assert unmarked("ALTER TABLE messages RENAME COLUMN body TO text;")
    assert unmarked("-- old code: breaks (renamed)\nALTER TABLE a RENAME COLUMN x TO y;") == ""
