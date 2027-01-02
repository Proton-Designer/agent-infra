#!/usr/bin/env python3
"""Did a change do what its card asked, and only that? Compares a diff with the card, in two ways:

1. by rule: files outside the card's `may_touch`, and tests that were deleted or skipped;
2. by another model than the one that wrote it: what is changed, removed or left out without being asked or said.

The hub does this by itself for every card in review (hub/teams/scope.py); this is for doing it by hand.
It only tells. It changes nothing, blocks nothing and sends nothing; the lead reads it before shipping.

    PYTHONPATH=. uv run python scripts/scope_check.py --card ID --sha SHA [--base main] [--model opus|sonnet] [--rules-only]

Exit 0: nothing found. 1: something to look at. 2: it could not be checked."""

from __future__ import annotations

import argparse
import asyncio
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.sorter.session import SorterDown
from hub.teams.scope import DIFF_MAX, Reader, allowed, believed, by_rule


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout  # fmt: skip


def _card(card: str) -> tuple[str, str]:
    """Its text, with the spec file it names, and who it was given to."""
    from hubkit import HUB_URL, Brain

    m = Brain(url=HUB_URL).call("get_message", {"message_id": card})["message"]
    text = str(m["content"])
    for spec in re.findall(r"^Spec: (/\S+)", text, re.M)[:1]:
        if Path(spec).is_file():
            text += "\n\n" + Path(spec).read_text()
    return text, next(iter(m.get("mentions") or []), "")


def _task(a: argparse.Namespace) -> tuple[str, str]:
    return (Path(a.task_file).read_text(), "") if a.task_file else _card(a.card or "")


async def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    p.add_argument("--card")
    p.add_argument("--task-file", help="the task's text, instead of reading the card")
    p.add_argument("--sha", required=True)
    p.add_argument("--base", default="main")
    p.add_argument("--repo", default=".")
    p.add_argument("--model", choices=("opus", "sonnet"), help="default: not the writer's")
    p.add_argument("--account", default=str(Path.home() / ".claude-b"))
    p.add_argument("--binary", default=str(Path.home() / ".local/bin/claude"))
    p.add_argument("--rules-only", action="store_true")
    a = p.parse_args(argv)
    try:
        task, who = _task(a)
        span = f"{_git(a.repo, 'merge-base', a.base, a.sha).strip()}..{a.sha}"
        diff = _git(a.repo, "diff", "--no-color", span)
        names = [ln.split("\t") for ln in _git(a.repo, "diff", "--name-status", span).splitlines()]
        commits = _git(a.repo, "log", "--format=%s%n%b", span)
    except Exception as e:  # noqa: BLE001
        print(f"could not be checked: {type(e).__name__}: {str(e)[:200]}")
        return 2
    found = by_rule(task, [(n[0][0], n[-1]) for n in names], diff)
    if not allowed(task):
        print("note: the card has no usable may_touch line, so no file was judged by it")
    if not a.rules_only:
        model = a.model or ("sonnet" if "lead" in who else "opus")
        shown = diff[:DIFF_MAX]
        if len(diff) > DIFF_MAX:
            print(f"note: only the first {DIFF_MAX:,} of {len(diff):,} characters of the diff were read")  # fmt: skip
        reader = Reader(a.binary, a.account, model)
        try:
            raw = await reader.read({"task": task[:20_000], "commits": commits[:8_000], "diff": shown})  # fmt: skip
        except SorterDown as e:
            print(f"the second model did not answer ({e.kind}); only the rules were checked")
            return 2
        found += believed(raw, diff)
        print(f"read by {model}, tokens in and out: {reader.used}")
    for f in found:
        print(f"- {f.kind}: {f.file}: {f.what}" + (f"\n    {f.line}" if f.line else ""))
    print(f"{len(found)} to look at" if found else "nothing found")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
