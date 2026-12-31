"""Tries the scratch pad's question on real Haiku with made-up notes and says how many went where they should (NIGHT-3).

    uv run python -m scripts.scratch_try [--account ~/.claude-b] [--binary ~/.local/bin/claude]
Makes no tasks and touches no database. It costs about a dozen short Haiku sessions of that account."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.scratch.router import ME, ClaudeRouter, Lesson, Place, Question, Who, check

HOME = Path.home()
WHO = (
    Who(
        "team:agent-hub",
        "Agent Hub",
        "Build and maintain Agent Hub: the hub, console, Brain, Jarvis and agent teams.",
    ),
    Who(
        "team:tenure",
        "Tenure Company Brain",
        "Builds the company brain product for Tenure: portal, connectors, releases.",
    ),
    Who(
        "team:ulm", "ULM", "The learning app: phone app, courses, database. Stopped at the moment."
    ),
    Who(
        "agent:jarvis-orch",
        "jarvis-orch",
        "Voice assistant: opens apps, plays music, reads out reminders on the Mac.",
    ),
    Who("agent:librarian", "librarian", "Keeps the Brain's notes tidy: titles, links, duplicates."),
    Who(ME, "You", "what only Ayman can do in person"),
)
PLACES = (
    Place("p-portal", "Customer portal launch", "team:tenure"),
    Place("p-board", "Home redesign", "team:agent-hub"),
)
LESSONS = (Lesson("Write a tweet about the launch: tweet about the new portal", "agent:librarian"),)
# note -> the keys that are right, one per task; "?" = a question to Ayman
CASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("the settings page jumps when I switch tabs, fix that", ("team:agent-hub",)),
    ("portal login button is off center on mobile", ("team:tenure",)),
    ("call the dentist tomorrow", (ME,)),
    ("two notes in the brain about the same meeting, merge them", ("agent:librarian",)),
    (
        "add dark mode to the learning app and also fix the hub search being slow",
        ("team:ulm", "team:agent-hub"),
    ),
    ("ask tenure to send me the release date", ("team:tenure",)),
    ("write a tweet about our new release", ("agent:librarian",)),
    ("the sky was really nice today", ("note",)),
    ("fix the bug", ("?",)),
    ("home redesign: make the project cards bigger", ("team:agent-hub",)),
)


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--account", default=f"{HOME}/.claude-b")
    p.add_argument("--binary", default=f"{HOME}/.local/bin/claude")
    a = p.parse_args()
    good = 0
    for note, right in CASES:
        q = Question(note, WHO, PLACES, LESSONS)
        haiku, began = ClaudeRouter(a.binary, a.account), time.monotonic()
        got = check(await haiku.ask(q), q)
        keys = tuple("note" if not r.task else r.to or "?" for r in got)
        ok = sorted(keys) == sorted(right)
        good += ok
        print(
            f"{'ok ' if ok else 'BAD'} {time.monotonic() - began:4.1f}s {haiku.used} {note!r} -> "
            + "; ".join(f"{k} [{r.title}] {r.why}" for k, r in zip(keys, got, strict=True))
        )
    print(f"{good} of {len(CASES)} right")


if __name__ == "__main__":
    asyncio.run(main())
