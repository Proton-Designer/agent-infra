"""A tiny in-memory Google Docs: the same index model as the real API (UTF-16 indices, one index per structural marker), enough for
documents.get and the batchUpdate requests brain_write uses. Used by test_write_docs.py and test_write_mcp.py."""

from __future__ import annotations

import copy
from typing import Any


class FakeRevisionError(Exception):
    class resp:  # noqa: N801 - shaped like googleapiclient's HttpError
        status = 400

    def __init__(self) -> None:
        super().__init__("Invalid requestedRevisionId: the document revision has changed")


def u16(ch: str) -> int:
    return 2 if ord(ch) > 0xFFFF else 1


class FakeDocs:
    """slots[i] is one index each: ('c', char, style, pstyle) | ('m', kind) with kind in sectionBreak, T(table start), R, C, E(table end).
    pstyle is only meaningful on a paragraph's newline."""

    def __init__(self) -> None:
        self.slots: list[tuple] = [("m", "sectionBreak")]
        self.rev = 1
        self.requests: list[list[dict[str, Any]]] = []
        self.before_write = (
            None  # a hook run inside batch_update before applying (to simulate a concurrent edit)
        )

    # ---- building
    def para(
        self, runs: list[tuple[str, dict | None]] | str, pstyle: str = "NORMAL_TEXT"
    ) -> FakeDocs:
        runs = [(runs, None)] if isinstance(runs, str) else runs
        for text, style in runs:
            for ch in text:
                self.slots.append(("c", ch, tuple(sorted((style or {}).items())), pstyle))
        self.slots.append(("c", "\n", (), pstyle))
        return self

    def table(self, rows: list[list[str]]) -> FakeDocs:
        self.slots.append(("m", "T"))
        for row in rows:
            self.slots.append(("m", "R"))
            for cell in row:
                self.slots.append(("m", "C"))
                self.para(cell)
        self.slots.append(("m", "E"))
        return self

    # ---- documents.get
    def get(self, doc_id: str) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        stack: list[dict[str, Any]] = []  # open table / row / cell dicts
        i = 0
        idx = 0

        def add(el: dict[str, Any]) -> None:
            tgt = stack[-1]["content"] if stack and stack[-1]["kind"] == "cell" else content
            tgt.append(el)

        while i < len(self.slots):
            s = self.slots[i]
            if s[0] == "m":
                kind = s[1]
                if kind == "sectionBreak":
                    content.append({"startIndex": idx, "endIndex": idx + 1, "sectionBreak": {}})
                elif kind == "T":
                    stack.append({"kind": "table", "start": idx, "rows": []})
                elif kind == "R":
                    while stack and stack[-1]["kind"] in ("cell", "row"):
                        self._close(stack, idx)
                    stack.append({"kind": "row", "start": idx, "cells": []})
                elif kind == "C":
                    while stack and stack[-1]["kind"] == "cell":
                        self._close(stack, idx)
                    stack.append({"kind": "cell", "start": idx, "content": []})
                elif kind == "E":
                    while stack and stack[-1]["kind"] in ("cell", "row"):
                        self._close(stack, idx)
                    t = stack.pop()
                    add(
                        {
                            "startIndex": t["start"],
                            "endIndex": idx + 1,
                            "table": {"tableRows": t["rows"]},
                        }
                    )
                idx += 1
                i += 1
                continue
            # a paragraph: slots up to and including the newline
            start, runs, ps = idx, [], s[3]
            cur: tuple[tuple, list[str], int] | None = None
            while True:
                _, ch, style, pstyle = self.slots[i]
                if cur is None or cur[0] != style:
                    if cur:
                        runs.append(cur)
                    cur = (style, [], idx)
                cur[1].append(ch)
                idx += u16(ch)
                i += 1
                if ch == "\n":
                    ps = pstyle
                    break
            runs.append(cur)
            elements = []
            for style, chars, st in runs:
                text = "".join(chars)
                elements.append(
                    {
                        "startIndex": st,
                        "endIndex": st + sum(u16(c) for c in text),
                        "textRun": {"content": text, "textStyle": dict(style)},
                    }
                )
            add(
                {
                    "startIndex": start,
                    "endIndex": idx,
                    "paragraph": {"elements": elements, "paragraphStyle": {"namedStyleType": ps}},
                }
            )
        while stack:
            self._close(stack, idx)
        return {"documentId": doc_id, "revisionId": f"r{self.rev}", "body": {"content": content}}

    @staticmethod
    def _close(stack: list[dict[str, Any]], idx: int) -> None:
        top = stack.pop()
        if top["kind"] == "cell":
            stack[-1]["cells"].append(
                {"startIndex": top["start"], "endIndex": idx, "content": top["content"]}
            )
        elif top["kind"] == "row":
            stack[-1]["rows"].append(
                {"startIndex": top["start"], "endIndex": idx, "tableCells": top["cells"]}
            )

    # ---- batchUpdate
    def _slot_at(self, index: int) -> int:
        """The slot number holding document index `index` (astral chars occupy two indices but one slot)."""
        idx = 0
        for n, s in enumerate(self.slots):
            if idx == index:
                return n
            idx += 1 if s[0] == "m" else u16(s[1])
            if idx > index:
                raise ValueError("index inside a surrogate pair")
        if idx == index:
            return len(self.slots)
        raise ValueError(f"index {index} out of range")

    def batch_update(
        self, doc_id: str, requests: list[dict[str, Any]], revision_id: str | None
    ) -> dict[str, Any]:
        if self.before_write:
            self.before_write(self)
        if revision_id is not None and revision_id != f"r{self.rev}":
            raise FakeRevisionError()
        self.requests.append(copy.deepcopy(requests))
        for r in requests:
            if "insertText" in r:
                n = self._slot_at(r["insertText"]["location"]["index"])
                prev = self.slots[n - 1] if n > 0 else None
                style = prev[2] if prev and prev[0] == "c" else ()
                # a split paragraph keeps the style of the paragraph that holds the cursor: that of the next newline
                nl = next((s for s in self.slots[n:] if s[0] == "c" and s[1] == "\n"), None)
                ps = nl[3] if nl else "NORMAL_TEXT"
                new = [("c", ch, style if ch != "\n" else (), ps) for ch in r["insertText"]["text"]]
                self.slots[n:n] = new
            elif "deleteContentRange" in r:
                rg = r["deleteContentRange"]["range"]
                a, b = self._slot_at(rg["startIndex"]), self._slot_at(rg["endIndex"])
                if any(s[0] == "m" for s in self.slots[a:b]) or b >= len(self.slots):
                    raise ValueError("cannot delete structure or the final newline")
                del self.slots[a:b]
            elif "updateParagraphStyle" in r:
                u = r["updateParagraphStyle"]
                a, b = (
                    self._slot_at(u["range"]["startIndex"]),
                    self._slot_at(u["range"]["endIndex"]),
                )
                for n in range(a, b):
                    s = self.slots[n]
                    if s[0] == "c" and s[1] == "\n":
                        self.slots[n] = (*s[:3], u["paragraphStyle"]["namedStyleType"])
            else:
                raise ValueError(f"unsupported request {list(r)}")
        self.rev += 1
        return {"replies": [{} for _ in requests]}

    # ---- helpers for assertions
    def text(self) -> str:
        return "".join(s[1] for s in self.slots if s[0] == "c")

    def paragraphs(self) -> list[tuple[str, str]]:
        out, cur = [], []
        for s in self.slots:
            if s[0] == "c":
                if s[1] == "\n":
                    out.append(("".join(cur), s[3]))
                    cur = []
                else:
                    cur.append(s[1])
        return out

    def styled(self, needle: str) -> tuple:
        """The style tuple of the first occurrence of `needle` (every char must share it)."""
        t = [s for s in self.slots if s[0] == "c"]
        txt = "".join(s[1] for s in t)
        i = txt.index(needle)
        styles = {t[k][2] for k in range(i, i + len(needle))}
        assert len(styles) == 1, styles
        return styles.pop()
