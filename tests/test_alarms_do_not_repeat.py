"""Lesson from review (three times): a state that comes and goes must not be news every time. One table of the functions that
decide whether to tell the owner: each gets 24 looks, 5 minutes apart. "bad, good, bad, good" says at most one thing; "stays
bad" says exactly one. A new decider goes into the table (or into EXEMPT, with why it cannot repeat itself)."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub_teams import signins

pytestmark = pytest.mark.guard

ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
LOOKS = 24
EVERY = timedelta(minutes=5)


def claude_sign_in(states: Iterable[bool]) -> int:
    """How many messages the host sends about one account that was signed in, then reads as `states` (True: signed in)."""
    ends = START + timedelta(days=30)
    entry: dict = {}
    said = 0
    for n, fine in enumerate((True, *states)):
        what, entry = signins.due(entry, signins.Status(fine, ends if fine else None), START + n * EVERY)
        said += what is not None
    return said


# name in the code -> the drive of it
TABLE = {"hub_teams/signins.py:due": claude_sign_in}
# the scan below finds these too; none of them sends anything that a flapping state could repeat
EXEMPT = {
    "hub/claude_signin.py:due": "says what a page shows; it sends nothing",
    "hub/facts/digest.py:due": "a clock slot, sent once per slot",
    "hub/teams/common.py:due": "reads a card's due date",
    "hub/console/home_next_view.py:due": "draws a due date",
}
NAMES = {"due", "should_tell", "should_say", "should_alert", "should_ring"}


@pytest.mark.parametrize("name", TABLE)
def test_comes_and_goes_says_at_most_one_thing(name):
    assert TABLE[name](n % 2 == 1 for n in range(LOOKS)) <= 1


@pytest.mark.parametrize("name", TABLE)
def test_stays_bad_says_exactly_one_thing(name):
    assert TABLE[name](False for _ in range(LOOKS)) == 1


def test_every_decider_is_in_the_table():
    """By name only (`def due`, `def should_tell`, ...): a sender written under another name is not found by this."""
    found = set()
    for top in ("hub", "hub_teams", "hub_node", "brain"):
        for path in (ROOT / top).rglob("*.py"):
            for node in ast.parse(path.read_text()).body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in NAMES:
                    found.add(f"{path.relative_to(ROOT).as_posix()}:{node.name}")
    assert found - set(TABLE) - set(EXEMPT) == set()
