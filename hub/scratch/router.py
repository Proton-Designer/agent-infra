"""One question to Haiku: who gets this note? What it is told, and what of its answer is believed.

The session is the sorter's (hub/sorter/session.py): no tools, an empty folder, a time limit. The note is Ayman's own, so it may
become work at once; but an answer that names somebody who is not on the list, or that is not sure, goes back to them as a question."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from hub.items.plan import clean
from hub.sorter.session import FLAGS, ClaudeSorter, _json, _lock, _read, _used

ME = "me"
TASKS_MAX, TITLE_MAX, WHY_MAX, GUESSES_MAX, LESSONS_MAX = 6, 60, 120, 3, 20

SYSTEM = """You hand out the notes one person writes on a scratch pad. The person is Ayman. You have no tools: you only answer in the given JSON form.

"note" is what Ayman wrote down: a task, an idea, or several of them. Split it only where there are clearly separate pieces of work for different people; several steps of one piece of work are one task. At most 6 tasks.
For each task:
title: what needs doing, at most 60 characters, starting with a verb. part: the words of the note this task comes from, copied exactly; the whole note when it is one task.
to: a key from "who". Choose by what they are for, not by how the words sound. "me" is for what only Ayman can do in person (a call, a payment, a meeting, a private errand). project_id: an id from "projects" when it clearly belongs to one, else null; the project's owner then does it unless the note names somebody else.
When the note names a team or an agent, that one gets it.
sure: true only when one choice is clearly right. When two fit, or none does: sure false, and the likeliest keys first in "guesses".
why: at most 12 words, in plain English, for Ayman to read.
kind: "task", or "note" when it is only something to remember and there is nothing to do.
"lessons" are Ayman's own earlier decisions about similar notes: follow them for a note of the same kind. They beat your own idea."""

_ID = {"type": ["string", "null"]}
_TASK = {
    "kind": {"type": "string", "enum": ["task", "note"]},
    "title": {"type": "string", "maxLength": 80},
    "part": {"type": "string"},
    "to": _ID,
    "project_id": _ID,
    "sure": {"type": "boolean"},
    "guesses": {"type": "array", "items": {"type": "string"}},
    "why": {"type": "string", "maxLength": WHY_MAX},
}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": _TASK,
                "required": list(_TASK),
                "additionalProperties": False,
            },
        }
    },
    "required": ["answers"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Who:
    key: str  # team:<id>, agent:<id>, me
    name: str
    what: str = ""  # what they are for


@dataclass(frozen=True)
class Place:
    id: str
    name: str
    owner: str = ""  # key


@dataclass(frozen=True)
class Lesson:
    about: str
    chosen: str
    project_id: str | None = None


@dataclass(frozen=True)
class Question:
    note: str
    who: tuple[Who, ...]
    projects: tuple[Place, ...] = ()
    lessons: tuple[Lesson, ...] = ()


@dataclass(frozen=True)
class Route:
    title: str
    part: str
    to: str | None  # None: a question for Ayman
    project_id: str | None
    guesses: tuple[str, ...]
    why: str
    task: bool = True


class Haiku(Protocol):
    async def ask(self, q: Question) -> list[dict[str, Any]]: ...


class ClaudeRouter(ClaudeSorter):
    async def ask(self, q: Question) -> list[dict[str, Any]]:
        async with _lock():  # one session at a time on the Mini, the sorter's included
            self.used = None
            code, out, err = await self._run(render(q).encode())
        self.used = _used(_json(out))
        return _read(code, out, err)

    def command(self) -> list[str]:
        return [
            self.binary, "-p", "--model", "haiku", "--output-format", "json",
            "--json-schema", json.dumps(SCHEMA, separators=(",", ":")), "--system-prompt", SYSTEM, *FLAGS,
        ]  # fmt: skip


def render(q: Question) -> str:
    return json.dumps(
        {
            "who": [{"key": w.key, "name": w.name, "for": w.what} for w in q.who],
            "projects": [{"id": p.id, "name": p.name, "owner": p.owner} for p in q.projects],
            "lessons": [
                {"about": x.about, "to": x.chosen, "project_id": x.project_id} for x in q.lessons
            ],
            "note": q.note,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


# ---- which lessons are worth showing ---------------------------------------------------------------
_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)
_COMMON = frozenset(
    "the and for with that this from have has had was were are not but you your our his her they them their about into out "
    "get got let make need needs want should would could can will just also some any all new one two add fix check look see".split()
)


def words(text: str) -> frozenset[str]:
    """The words that say what a text is about; a plural counts as its singular."""
    found = (w.casefold() for w in _WORD.findall(text))
    return frozenset(w[:-1] if len(w) > 4 and w.endswith("s") else w for w in found) - _COMMON


def nearest(note: str, lessons: Sequence[Lesson], limit: int = LESSONS_MAX) -> tuple[Lesson, ...]:
    """The lessons that share the most with this note, then the newest (`lessons` comes newest first). An old one that fits is
    found again however many came after it."""
    mine = words(note)
    scored = sorted(enumerate(lessons), key=lambda x: (-len(mine & words(x[1].about)), x[0]))
    return tuple(x for _, x in scored[:limit])


# ---- what of the answer is believed ----------------------------------------------------------------
def check(raw: Sequence[Any], q: Question) -> list[Route]:
    """Only keys and ids that were on the lists. No usable answer: one question about the whole note."""
    keys, places = {w.key for w in q.who}, {p.id: p for p in q.projects}
    out: list[Route] = []
    for a in raw[:TASKS_MAX]:
        if not isinstance(a, dict):
            continue
        title = clean(str(a.get("title") or ""), TITLE_MAX)
        if not title:
            continue
        project = a.get("project_id")
        project = project if isinstance(project, str) and project in places else None
        to = a.get("to")
        to = to if isinstance(to, str) and to in keys else None
        given = a.get("guesses")
        guesses = [g for g in given if isinstance(g, str) and g in keys] if isinstance(given, list) else []  # fmt: skip
        if to and a.get("sure") is not True:
            guesses, to = [to, *guesses], None
        part = str(a.get("part") or "").strip()
        out.append(
            Route(
                title=title,
                # its own words count only if they are really in the note
                part=part if part and part in q.note else q.note,
                to=to,
                project_id=project,
                guesses=tuple(dict.fromkeys(guesses))[:GUESSES_MAX],
                why=clean(str(a.get("why") or ""), WHY_MAX),
                task=a.get("kind") != "note",
            )
        )
    return out or [Route(clean(q.note, TITLE_MAX) or "A note", q.note, None, None, (), "")]
