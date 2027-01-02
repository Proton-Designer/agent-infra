"""Tests of one supervisor check use `bare_supervisor`: a field `__init__` gains is then theirs too, and no full check goes red for it."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.fakes import bare_supervisor

pytestmark = pytest.mark.guard


def test_the_helper_sets_every_field_of_init():
    tree = ast.parse("class _:\n" + inspect.getsource(TeamSupervisor.__init__))
    fields = {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and isinstance(n.ctx, ast.Store)
        and isinstance(n.value, ast.Name)
        and n.value.id == "self"
    }
    assert "_brain_said" in fields and fields - set(vars(bare_supervisor())) == set()


def test_no_test_builds_a_supervisor_past_init():
    past = re.compile(r"__new__\(\s*(\w+\.)?TeamSupervisor\b")
    tests = Path(__file__).parent.parent
    assert [
        str(p.relative_to(tests)) for p in sorted(tests.rglob("*.py")) if past.search(p.read_text())
    ] == []
