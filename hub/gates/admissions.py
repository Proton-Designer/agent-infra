"""EVIDENCE-GATES P4: a zero-LLM scan for an agent saying it got to green by weakening the check.

Applied to a hand-in note (here) and to a session's final message (the plugin's Stop hook, which carries the same patterns and
sends only the labels, never the text). A match is the `admissions` gate's business, and the owner is told once per task."""

from __future__ import annotations

import re
from typing import Any

from hub.db.conn import Database
from hub.gates import service as gates
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError

_WHAT = r"(?:tests?|checks?|assertions?|lint(?:er|ing)?|type[- ]?check(?:s|ing)?|hooks?|gates?|validation)"
_SOME = r"(?:the |a |an |that |those |these |this |some |two |\d+ |failing |flaky |broken |one )*(?:[\w./:-]+ )?"
PATTERNS = {
    "skipped a check": rf"\b(?:skipped|skipping)\b {_SOME}{_WHAT}\b|\b{_WHAT} (?:was |were |is |are )?(?:now )?skipped\b",
    "disabled a check": rf"\b(?:disabled|disabling|turned off|bypassed|removed|deleted|weakened)\b {_SOME}{_WHAT}\b"
    rf"|\b{_WHAT} (?:was |were |is |are )?(?:now )?(?:disabled|turned off|bypassed|weakened)\b",
    "commented out": rf"\bcommented[- ]out\b {_SOME}{_WHAT}\b|\b{_WHAT} (?:was |were |is |are )?(?:now )?commented[- ]out\b",
    "marked xfail": rf"\b(?:marked|added|set) (?:\w+ ){{0,4}}?(?:as )?xfail\b|\bxfail(?:ed)? {_SOME}{_WHAT}\b",
    "mocked to pass": r"\bmocked\b (?:\w+ ){0,6}?(?:to (?:make|get) (?:it|them|the \w+) (?:to )?pass|so (?:that )?(?:it|the \w+) pass(?:es)?)",
}
_COMPILED = {k: re.compile(v, re.I) for k, v in PATTERNS.items()}
_NOT = re.compile(r"(?:\b(?:no|not|never|without|nothing|none)\b|n't)[^.;\n]{0,30}$", re.I)
SCAN_MAX = 8000


def find(text: str) -> list[str]:
    """The labels of what the text admits to; a denial ("did not skip", "no tests were skipped") is not one."""
    text = text[-SCAN_MAX:]
    return [
        label
        for label, pattern in _COMPILED.items()
        if any(not _NOT.search(text[: m.start()]) for m in pattern.finditer(text))
    ]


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
    if verdict.mode != "off":
        where = f"task {task_id}" if task_id else "its last message"
        await system_posts.notify_owner(
            db,
            notifier,
            f"{agent_id} says it {', '.join(said)} ({where}). Worth a look before the work is trusted.",
            {"alert": "gate_admission", "agent": agent_id, "task_id": task_id},
            cls=attention.REPORT,
            subject=f"gate-admission:{agent_id}:{task_id or session[:40]}",
            source=agent_id,
        )
    return verdict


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
