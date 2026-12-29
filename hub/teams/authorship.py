"""Whose change is it? A commit id says who committed, not who wrote: the same change committed again (cherry-picked onto a card,
rebased, squashed with others, split up, touched up a little) carries another id and another agent's name. `leads_work` finds what the
team's lead made first in what a merge brings, so that shipping it is not taken for a review (hub.teams.reviews.shipped).

What is compared: the whole change (git's patch-id), and any RUN lines in a row that a commit adds. Who was first is told by both clocks,
git's commit time and when the hub heard of it; when they disagree the change counts as the lead's, and the card then needs a spoken
verdict, nothing worse. Not seen: code that was never in a commit the hub was told of, and fewer lines than RUN taken over with a change
in them."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections import deque
from typing import NamedTuple

from hub.db.conn import Database

RUN = 5  # lines in a row, each with something in it, that two people do not write alike by chance
WORDS = 3  # a line with fewer letters and digits than this (a bracket) is passed over
TIMEOUT_S = 30  # one git call over all commits together
MAX_COMMITS = (
    2000  # the newest of one side; what is on main already is left out before git shows it
)
HEAD = re.compile(r"commit ([0-9a-f]{40}) (\d+)$")


class Made(NamedTuple):
    by: str | None  # None: the hub was never told
    heard: str  # when the hub was told ("" = never)
    at: int  # git's commit time (0 = the commit is not here any more)
    patches: frozenset[str]
    runs: frozenset[int]


def _out(repo: str, args: list[str], given: bytes = b"") -> bytes | None:
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", "-C", repo, *args],
            input=given, capture_output=True, timeout=TIMEOUT_S, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _runs(shown: str) -> dict[str, tuple[int, set[int]]]:
    """{commit: (its commit time, a mark for each RUN added lines in a row)}. Blank space and empty lines do not count."""
    out: dict[str, tuple[int, set[int]]] = {}
    marks: set[int] = set()
    last: deque[str] = deque(maxlen=RUN)
    for line in shown.split("\n"):
        if m := HEAD.match(line):
            marks = set()
            out[m[1]] = (int(m[2]), marks)
            last.clear()
        elif line.startswith("+") and not line.startswith("+++ "):
            text = "".join(line[1:].split())
            if sum(c.isalnum() for c in text) < WORDS:
                continue
            last.append(text)
            if len(last) == RUN:
                marks.add(hash(tuple(last)))
        else:
            last.clear()
    return out


def _look(repo: str, shas: list[str], but: str) -> dict[str, tuple[int, set[int], set[str]]] | None:
    """{commit: (commit time, runs, patch-ids)} of those of `shas` that are here and not reachable from `but`; None = git did not say."""
    if not shas:
        return {}
    kinds = _out(repo, ["cat-file", "--batch-check"], "\n".join(shas).encode() + b"\n")
    old = _out(repo, ["rev-list", but])
    if kinds is None or old is None:
        return None
    here = {x.split(" ")[0] for x in kinds.decode().split("\n") if " commit " in x}
    here -= set(old.decode().split())
    if not here:
        return {}
    shown = _out(
        repo,
        ["log", "--no-walk=unsorted", "--stdin", "-p", "--no-merges", "--no-ext-diff", "--no-textconv", "--no-renames",
         "--no-color", "--format=commit %H %ct"],
        "\n".join(sorted(here)).encode() + b"\n",
    )  # fmt: skip
    ids = _out(repo, ["patch-id", "--stable"], shown) if shown else b""
    if shown is None or ids is None:
        return None
    out = {
        sha: (at, runs, set()) for sha, (at, runs) in _runs(shown.decode(errors="replace")).items()
    }
    for line in ids.decode().split("\n"):
        patch, _, sha = line.partition(" ")
        if sha in out:
            out[sha][2].add(patch)
    return out


async def _known(
    db: Database, repo: str, but: str, brought: list[str], whose: str, me: str
) -> dict[str, Made] | None:
    """The commits of `brought`, and those the hub was told `me` (whose "=") or others ("!=") made, for whatever card or none."""
    told = {
        r["sha"]: r
        for r in await db.fetchall(
            "SELECT a.sha, a.agent_id, a.at, k.patch_id FROM commit_agents a LEFT JOIN card_commits k ON k.sha=a.sha"
            " WHERE a.sha IN (SELECT value FROM json_each(?)) OR a.sha IN"
            f" (SELECT sha FROM commit_agents WHERE agent_id {whose} ? ORDER BY at DESC LIMIT {MAX_COMMITS})",  # noqa: S608 (fixed text)
            (json.dumps(brought), me),
        )
    }
    seen = await asyncio.to_thread(_look, repo, list(dict.fromkeys([*brought, *told])), but)
    if seen is None:
        return None
    out = {}
    for sha in {*brought, *told}:
        r = told.get(sha)
        at, runs, patches = seen.get(sha, (0, set(), set()))
        if r and r["patch_id"]:  # told with it: also when the commit itself is gone
            patches = patches | {r["patch_id"]}
        out[sha] = Made(
            r["agent_id"] if r else None, r["at"] if r else "", at, frozenset(patches), frozenset(runs)
        )  # fmt: skip
    return out


def _before(a: Made, b: Made) -> bool:
    return a.heard < b.heard and a.at <= b.at


def _taken(known: dict[str, Made], brought: list[str], me: str) -> tuple[str, str]:
    """(the first commit of `brought` that carries the lead's own work, or that nobody told of, and which of the two: "lead", "nobody")."""
    others = [m for m in known.values() if m.by not in (None, me)]
    patches: set[str] = set()
    runs: set[int] = set()
    first: set[str] = set()
    for sha, own in known.items():
        if own.by != me:
            continue
        earlier = [o for o in others if _before(o, own)]
        if own.patches and any(o.patches & own.patches for o in earlier):
            continue  # somebody else's change, committed again by the lead
        first.add(sha)
        patches |= own.patches
        runs |= own.runs.difference(*(o.runs for o in earlier))
    for sha in brought:
        c = known[sha]
        if sha in first or c.patches & patches or c.runs & runs:
            return sha, "lead"
        if c.by is None and not any(c.patches & o.patches for o in others):
            return sha, "nobody"
    return "", ""


async def leads_work(
    db: Database, repo: str, base: str, brought: list[str], me: str
) -> tuple[str, str]:
    """As `_taken`, for the plain commits `brought` on top of `base`; ("", "git") when git does not say."""
    card = await _known(db, repo, base, brought, "=", me)
    if card is None:
        return "", "git"
    found = _taken(card, brought, me)
    if not found[0]:
        return found
    # perhaps the lead had it from somebody else, whose commit was for another card or none
    all_ = await _known(db, repo, base, brought, "!=", me)
    return ("", "git") if all_ is None else _taken({**all_, **card}, brought, me)
