"""W2-12: which notes have frontmatter that does not parse, and a proposed fix for each (`brain lint --broken [--propose]`).

Reads Drive only; the crawl keeps its state in memory, so it runs beside the indexer. What is printed and returned: drive ids,
fixed words and error class names, never a title or a line of a note.

A fix only QUOTES a header value that does not parse on its own; the body is not touched. It goes into the proposal store
(TASK-246) as one `edit_note` of the smallest piece, for Ayman and the single writer. A note that may be private or restricted
gets none, and neither does one whose breakage quoting cannot repair."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import yaml

from brain import proposals, v2
from brain.docs import normalize_export
from brain.indexer import Indexer
from brain.parser import may_hold_restricted
from brain.rebuild_diff import MemoryGraph
from brain.state import IndexerState
from brain.visibility import BROKEN_PREFIX, may_be_hidden

AUTHOR = "brain-lint"
_KEY_VALUE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*:[ \t]+)(.*?)[ \t]*$")


@dataclass
class Broken:
    drive_id: str
    error: str  # the exception class
    indexed: bool


async def find(drive: Any, root_id: str) -> tuple[list[Broken], Indexer]:
    """Every note under the Brain whose frontmatter does not parse, as indexer v2 sees it."""
    graph = MemoryGraph(True)
    state = await IndexerState.open(":memory:")
    try:
        indexer = Indexer(drive, graph, state, root_id, v2=True)
        await indexer.bootstrap()
        found = [
            Broken(f["note"], f["reason"].removeprefix(BROKEN_PREFIX).split(";")[0], f["note"] in graph.notes)
            for f in await state.findings()
            if f["kind"] == "schema" and f["reason"].startswith(BROKEN_PREFIX)
        ]  # fmt: skip
        return sorted(found, key=lambda b: b.drive_id), indexer
    finally:
        await state.close()


def _parses(text: str) -> bool:
    try:
        return isinstance(yaml.load(text, Loader=v2.StrictLoader), dict)  # noqa: S506 - builds text, lists and maps only
    except yaml.YAMLError:
        return False


def quoted_header(text: str) -> tuple[str, str] | None:
    """(old, new) for the smallest change that makes the header parse by quoting values, or None."""
    block = v2.block(text)
    if not block:
        return None
    lines = block.rstrip("\n").split("\n")
    changed: list[int] = []
    out = list(lines)
    for i, line in enumerate(lines[1:-1], start=1):
        m = _KEY_VALUE.match(line)
        if not m or not m[2] or _parses(line):
            continue
        nested = i + 1 < len(lines) - 1 and lines[i + 1][:1] in (" ", "\t")
        if nested or m[2][:1] in "|>":
            return None  # a value that continues on later lines: not ours to guess
        out[i] = m[1] + json.dumps(
            m[2], ensure_ascii=False
        )  # a JSON string is a YAML double-quoted scalar
        changed.append(i)
    if not changed or not _parses("\n".join(out[1:-1])):
        return None
    if len(changed) == 1:
        old, new = lines[changed[0]], out[changed[0]]
    else:
        old, new = "\n".join(lines), "\n".join(out)
    return (old, new) if text.count(old) == 1 else None


async def propose(drive: Any, indexer: Indexer, notes: list[Broken], db: str) -> dict[str, str]:
    """drive id -> what happened ('proposed', or why not). Nothing is written to Drive."""
    waiting = {p["note_id"] for p in proposals.rows(db, "pending", limit=1000)}
    out: dict[str, str] = {}
    for broken in notes:
        note = broken.drive_id
        if note in waiting:
            out[note] = "already waiting"
            continue
        meta = await drive.get_file(note)
        if meta is None or meta.trashed or not meta.parents:
            out[note] = "gone"
            continue
        is_doc = meta.mime_type == "application/vnd.google-apps.document"
        if is_doc:
            data = await drive.export(note, "text/markdown", 1_000_000)
            text = normalize_export(data.decode("utf-8", errors="replace"))
        else:
            raw = await drive.download(note)
            text = raw.decode("utf-8", errors="replace")
        path = (indexer.folder_path(meta.parents[0]) + "/" + meta.name).lstrip("/")
        if may_be_hidden(text) or may_hold_restricted(path) or not broken.indexed:
            out[note] = "fix by hand: may be private or restricted"
            continue
        fix = quoted_header(text.replace("\r\n", "\n"))
        if fix is None or (is_doc and "\n" in fix[0]):
            out[note] = "fix by hand: quoting does not repair it"
            continue
        try:
            proposals.add(
                db, note, meta.modified_time or "", [{"op": "edit_note", "old_text": fix[0], "new_text": fix[1]}], AUTHOR,
                base_parents=list(meta.parents), base_name=meta.name,
            )  # fmt: skip
        except proposals.ProposalError as e:
            out[note] = f"not stored: {e.status}"
            continue
        out[note] = "proposed"
    return out
