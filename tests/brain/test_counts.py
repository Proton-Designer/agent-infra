"""`brain counts` / `brain wipe` (the restore drill's yardsticks): CLI behaviour with a fake graph; the Cypher is
read-only and parameter-free."""

from __future__ import annotations

import json
import re

from typer.testing import CliRunner

from brain import cli
from brain import cypher as q


class FakeGraph:
    def __init__(self) -> None:
        self.cleared = 0
        self.closed = 0

    async def counts(self):
        return {"notes": 3, "links": 5, "embedded": 2, "suggested": 1}

    async def clear_all(self):
        self.cleared += 1

    async def close(self):
        self.closed += 1


def patch(monkeypatch):
    g = FakeGraph()
    monkeypatch.setattr(cli, "load_graph", lambda settings: g)
    return g


def test_counts_prints_json_and_closes(monkeypatch):
    g = patch(monkeypatch)
    r = CliRunner().invoke(cli.app, ["counts"])
    assert r.exit_code == 0 and json.loads(r.stdout) == {
        "notes": 3, "links": 5, "embedded": 2, "suggested": 1,
    }  # fmt: skip
    assert g.closed == 1 and g.cleared == 0


def test_wipe_refuses_without_yes(monkeypatch):
    g = patch(monkeypatch)
    r = CliRunner().invoke(cli.app, ["wipe"])
    assert r.exit_code == 1 and g.cleared == 0
    r = CliRunner().invoke(cli.app, ["wipe", "--yes"])
    assert r.exit_code == 0 and g.cleared == 1 and g.closed == 1


def test_counts_cypher_is_read_only_and_literal():
    assert not re.search(r"\b(CREATE|MERGE|DELETE|SET|REMOVE|DROP|CALL\s+db\.)", q.COUNTS, re.I)
    assert "$" not in q.COUNTS  # no parameters, no user text
