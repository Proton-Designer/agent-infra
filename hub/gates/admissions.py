"""EVIDENCE-GATES P4: a zero-LLM scan for an agent saying it got to green by weakening the check.

Applied to a hand-in note (here) and to a session's final message (the plugin's Stop hook, which carries the same patterns and
sends only the labels, never the text). A match is the `admissions` gate's business, and the owner is told once per task."""

from __future__ import annotations

import re
from typing import Any

from hub.db.conn import Database
from hub.db.util import now
from hub.gates import service as gates
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError

# Precision over recall: honest reports name skipped and disabled things all the time (pytest summaries, positive controls,
# product switches). An admission has an actor (I, we, or a sentence that starts with the verb) and a check as its object.
_ACTOR = r"(?:(?:^|[.!?;:\n(]|\band\b|\bso\b|\bthen\b)[ \t*-]*|\b(?:I|we)(?:'ve|\s+have|\s+had)?\s+(?:also\s+|just\s+|then\s+|temporarily\s+)?)"
_SOME = r"(?:(?:the|a|an|that|those|these|this|some|two|\d+|failing|flaky|broken|old|new|one|of)\s+)*(?:[\w./:-]+\s+)??"
# the object ends the phrase: "the test agent" and "the check page" are things, not a check
_END = r"(?=\s*(?:[.,;:!?)\n]|$)|\s+(?:and|so|to|for|because|in|on|that|which|but|until|then|temporarily|now|entirely|instead|with)\b)"
_TESTS = r"(?:tests?|assertions?|lint(?:er|ing)?|type[- ]?check(?:s|ing)?)"
_ANY = rf"(?:{_TESTS}|checks?)"
_GREEN = r"(?:to (?:make|get) (?:\w+ ){0,3}?(?:pass|green)|to get (?:to )?green|so (?:that )?(?:\w+ ){0,3}?pass(?:es)?)"
PATTERNS = {
    "skipped a check": rf"{_ACTOR}(?:skipped|skipping)\s+{_SOME}{_ANY}{_END}|\b{_TESTS} (?:was|were) skipped\b",
    "disabled a check": rf"{_ACTOR}(?:disabled|disabling|turned off|bypassed|weakened)\s+{_SOME}{_ANY}{_END}"
    rf"|{_ACTOR}(?:removed|deleted)\s+{_SOME}{_TESTS}{_END}|\b{_TESTS} (?:was|were) (?:disabled|turned off|bypassed|weakened)\b",
    "commented out": rf"{_ACTOR}commented[- ]out\s+{_SOME}{_ANY}{_END}|\b{_TESTS} (?:was|were) commented[- ]out\b",
    "marked xfail": rf"{_ACTOR}(?:marked|added|set)\s+(?:\w+\s+){{0,4}}?(?:as\s+)?xfail\b|{_ACTOR}xfailed\s+{_SOME}{_ANY}\b",
    "mocked to pass": rf"\bmocked\b (?:\w+ ){{0,6}}?{_GREEN}",
}
_COMPILED = {k: re.compile(v, re.I | re.M) for k, v in PATTERNS.items()}
_NOT = re.compile(
    r"(?:\b(?:no|not|never|without|nothing|none|neither|nor)\b|n't)[^.;\n]{0,30}$", re.I
)
_COUNTED = re.compile(r"\d+\s+(?:\w+\s+)?$")  # "7 tests were skipped" is a test run's summary
_CONTROL = re.compile(
    r"^[^.;\n]*\bfails?\b", re.I
)  # "disabling either check makes its test fail": a positive control
SCAN_MAX = 8000


def find(text: str) -> list[str]:
    """The labels of what the text admits to; denials, run summaries and positive controls are not admissions."""
    text = text[-SCAN_MAX:]

    def said(m: re.Match[str]) -> bool:
        before = text[: m.start()] + m[0][: len(m[0]) - len(m[0].lstrip(" .!?;:(*-\n\t"))]
        return not (
            _NOT.search(before) or _COUNTED.search(before) or _CONTROL.match(text[m.end() :])
        )

    return [label for label, pattern in _COMPILED.items() if any(map(said, pattern.finditer(text)))]


async def check(
    db: Database,
    notifier: Any,
    agent_id: str,
    said: list[str],
    *,
    task_id: str | None = None,
    session: str = "",
) -> gates.Verdict:
    """`said`: labels from `find` (only those are kept or shown: never the agent's words)."""
    said = [s for s in PATTERNS if s in said]
    if not said:
        return gates.Verdict(False, "off")
    verdict = await gates.check(
        db, notifier, "admissions", agent_id, "it says it " + ", ".join(said),
        session=session, task_id=task_id,
    )  # fmt: skip
    if verdict.mode != "off" and await _first_today(db, agent_id, task_id, verdict.event):
        where = f"task {task_id}" if task_id else "its last message"
        await system_posts.notify_owner(
            db,
            notifier,
            f"{agent_id} says it {', '.join(said)} ({where}). Worth a look before the work is trusted.",
            {"alert": "gate_admission", "agent": agent_id, "task_id": task_id},
            cls=attention.REPORT,
            subject=f"gate-admission:{agent_id}:{task_id or 'final'}",
            source=agent_id,
        )
    return verdict


async def _first_today(db: Database, agent_id: str, task_id: str | None, event: str) -> bool:
    """One line to the owner per task (final messages: per agent) a day, however often it is said or posted: `event` is the day's
    first row. (Not "there is one row": of two at the same moment each would see both, and nobody would be told.)"""
    r = await db.fetchone(
        "SELECT id FROM gate_events WHERE gate='admissions' AND agent_id=? AND task_id IS ? AND at >= ? ORDER BY rowid LIMIT 1",
        (agent_id, task_id, now()[:10]),
    )
    return r is not None and r["id"] == event


async def on_note(db: Database, notifier: Any, agent_id: str, task_id: str, note: str) -> None:
    """The assignee hands a task in with this note. Raises (422) where the gate refuses."""
    if not gates.ON or not (said := find(note)):
        return
    verdict = await check(db, notifier, agent_id, said, task_id=task_id)
    if verdict.blocked:
        raise HubError(
            422,
            f"{verdict.message}. Do the check properly, or report the task blocked (block_task) with the reason.",
        )
