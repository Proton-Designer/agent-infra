#!/usr/bin/env python3
"""Does the sorter get better by what it learned? The same made-up messages to the real Haiku twice: as before item 11 (the newest
20 corrections, nothing else) and as now (the corrections that fit, the sender's history). Nothing is stored; no real message.

    PYTHONPATH=. uv run python scripts/sorter_learn_try.py [--account ~/.claude-b]"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import namedtuple
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.sorter import check
from hub.sorter.likeness import words
from hub.sorter.ports import Batch, Conversation
from hub.sorter.session import ClaudeSorter

D = namedtuple("D", "id path description")
DOMAINS = (
    D("school", "School", "courses, exams, professors"),
    D("work", "Work", "the job at the university lab"),
    D("biz", "Business", "clients and suppliers of the company"),
    D("home", "Personal", "family, home, travel, health"),
)


@dataclass(frozen=True)
class M:
    sender: str
    title: str
    text: str
    source_id: str = "mail"
    outside_id: str = "m"
    thread_id: str = "t"
    at: datetime = datetime(2027, 1, 5, 15, tzinfo=UTC)
    outgoing: bool = False
    unreadable: bool = False


# (message, right answer, what was learned about its kind, where the sender went before)
# Each is one only Ayman's own decision can settle: without it another answer is just as good.
CASES = (
    (M("Rosa Lind", "Thursday", "Can you bring the blue folder on Thursday?"), "biz", ("Rosa asks to bring papers to a meeting", "biz", None), [("task", "biz", 6, 4)]),
    (M("Facilities", "Parking permit", "Your parking permit runs out on 1 February. Renew it online."), "home", ("A parking permit has to be renewed", "home", None), [("task", "home", 2, 2)]),
    (M("Marek", "Slides", "I need your slides by Friday noon."), "school", ("Marek wants presentation slides", "school", None), [("task", "school", 5, 3)]),
    (M("Build Bot", "Nightly run finished", "Nightly run 311 finished. 2 warnings. No action needed."), "skip", ("An automatic report of a nightly run", None, "skip"), [("skip", None, 9, 1)]),
    (M("Tool Shop", "Your weekly offer", "20 percent off all drills until Sunday."), "keep", ("Weekly offer of the tool shop on drills", None, "keep"), []),
    (M("Kit", "Camera", "The camera is back from repair, you can pick it up."), "work", ("Equipment comes back from repair", "work", None), [("task", "work", 3, 2)]),
    (M("Nadia", "Lunch with the sponsor", "Lunch with the sponsor moves to 1 pm on Monday, please confirm."), "school", ("The sponsor of the student club, lunch and dates", "school", None), [("task", "school", 4, 4)]),
    (M("Oskar", "Keys", "Please return the spare keys this week."), "biz", ("Spare keys of the office have to be returned", "biz", None), [("task", "biz", 2, 1)]),
)  # fmt: skip
OTHERS = tuple(
    {"about": a, "domain_id": d, "project_id": None}
    for a, d in (
        ("A delivery comes tomorrow", "home"), ("The dentist confirms a date", "home"), ("A quote for new chairs", "biz"),
        ("Homework for the second week", "school"), ("The lab orders gloves", "work"), ("A cousin plans a visit", "home"),
        ("An exam room changed", "school"), ("A supplier raises prices", "biz"), ("The badge office asks for a photo", "work"),
        ("A bill for electricity", "home"), ("A client wants a call", "biz"), ("Group project meets", "school"),
        ("Safety training is due", "work"), ("A flight is delayed", "home"), ("Contract for signature", "biz"),
        ("Reading list for spring", "school"), ("Freezer alarm test", "work"), ("The gym changes its hours", "home"),
        ("A logo draft for review", "biz"), ("Office hours are cancelled", "school"), ("Time sheet is missing", "work"),
        ("Neighbour borrows a ladder", "home"),
    )
)  # fmt: skip


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--account", default=str(Path.home() / ".claude-b"))
    p.add_argument("--binary", default=str(Path.home() / ".local/bin/claude"))
    a = p.parse_args()
    lessons = tuple(
        {"about": x[0], "domain_id": x[1], "project_id": None} | ({"verdict": x[2]} if x[2] else {})
        for _, _, x, _ in CASES
    )
    score = {"before": 0, "now": 0}
    for m, right, _, went in CASES:
        every = OTHERS + lessons  # newest first: 22 others came after what fits
        mine = words(f"{m.title} {m.text}")
        fit = sorted(every, key=lambda x: -len(mine & words(x["about"])))[:20]
        keys = ("verdict", "domain_id", "times", "confirmed")
        for how, corrections, sender in (
            ("before", OTHERS[:20], ()),
            ("now", tuple(fit), tuple(dict(zip(keys, w, strict=True)) for w in went)),
        ):
            conv = Conversation(key="c1", messages=(m,), source_id="mail", where="Mail", sender_before=sender)  # fmt: skip
            batch = Batch(conversations=(conv,), domains=DOMAINS, corrections=tuple(corrections))
            s = check.check(await ClaudeSorter(a.binary, a.account).sort(batch), batch)["c1"]
            got = "skip" if s.verdict == "skip" else s.domain_id or "?"
            ok = got != "skip" if right == "keep" else got == right
            score[how] += ok
            print(f"{'ok ' if ok else 'BAD'} {how:6} {m.sender}: {got} (right: {right}) {s.why}")
    print(f"before {score['before']} of {len(CASES)}, now {score['now']} of {len(CASES)}")


if __name__ == "__main__":
    asyncio.run(main())
