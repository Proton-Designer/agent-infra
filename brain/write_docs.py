"""brain_write for Google Docs, in place through the Docs API (TASK-169).

Why: editing a Doc by re-importing its whole markdown rewrites every paragraph (headings, rules, bold and tables can change; TASK-167 found
a Doc whose rules had become bogus headings). The Docs API edits by index: a replace is one `insertText` + one `deleteContentRange` on the exact
characters, so nothing outside them is touched.

Everything here is pure except GoogleDocsApi. Indices are the Docs API's: UTF-16 code units, `startIndex` inclusive, `endIndex` exclusive.
`flatten` turns a documents.get response into plain text plus, for every character, its document index, so a text match can be turned
into an exact range (and refused when it would cross a table cell or other structure)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

DOCS_SCOPE = "https://www.googleapis.com/auth/documents"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
OBJECT = (
    "￼"  # stands for a non-text element (inline image, page break...) inside the flattened text
)
HEADER_KEYS = frozenset(
    {
        "type", "tags", "aliases", "summary", "status", "owner", "created", "domain",
        "visibility", "relations", "title", "superseded_by", "abstract", "topics", "abstract_by", "abstract_body",
    }
)  # fmt: skip
_KEYLINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:")


class DocsRefused(Exception):
    """The edit cannot be done safely (the message is safe to show the librarian)."""


class DocsApi(Protocol):
    def get(self, doc_id: str) -> dict[str, Any]: ...
    def batch_update(
        self, doc_id: str, requests: list[dict[str, Any]], revision_id: str | None
    ) -> dict[str, Any]: ...


class GoogleDocsApi:
    """Blocking google-api-python-client calls (the MCP tools run them in a thread)."""

    def __init__(self, service: Any) -> None:
        self._svc = service

    @classmethod
    def from_key_file(
        cls, path: str = "~/.config/agent-infra/google-service-account.json"
    ) -> GoogleDocsApi:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        from brain.auth import read_private_file

        text = read_private_file(Path(path).expanduser())
        if not text:
            raise DocsRefused("no service account key file")
        info = json.loads(text)
        if info.get("type") != "service_account":
            raise DocsRefused("the key file is not a service account key")
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=[DOCS_SCOPE, DRIVE_SCOPE]
        )
        return cls(build("docs", "v1", credentials=creds, cache_discovery=False))

    def get(self, doc_id: str) -> dict[str, Any]:
        return self._svc.documents().get(documentId=doc_id).execute()

    def batch_update(
        self, doc_id: str, requests: list[dict[str, Any]], revision_id: str | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"requests": requests}
        if revision_id:  # the API refuses the whole batch if the Doc changed since we read it
            body["writeControl"] = {"requiredRevisionId": revision_id}
        return self._svc.documents().batchUpdate(documentId=doc_id, body=body).execute()


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


@dataclass
class Para:
    start: int
    end: int  # exclusive, includes the paragraph's trailing newline
    text: str  # without the trailing newline


@dataclass
class Flat:
    text: str = ""
    idx: list[int] = field(default_factory=list)  # document index of every character of `text`
    lens: list[int] = field(default_factory=list)  # its length in UTF-16 units
    paras: list[Para] = field(default_factory=list)  # top-level paragraphs only (not table cells)
    end: int = 1  # endIndex of the body: the last newline (end - 1) can never be deleted


def flatten(doc: dict[str, Any]) -> Flat:
    f = Flat()
    chars: list[str] = []
    content = (doc.get("body") or {}).get("content") or []
    if content:
        f.end = int(content[-1].get("endIndex", 1))

    def walk(items: list[dict[str, Any]], top: bool) -> None:
        for el in items:
            if "paragraph" in el:
                txt: list[str] = []
                for pe in el["paragraph"].get("elements", []):
                    s = int(pe.get("startIndex", 0))
                    run = (pe.get("textRun") or {}).get("content")
                    if run is not None:
                        for ch in run:
                            n = 2 if ord(ch) > 0xFFFF else 1
                            chars.append(ch)
                            f.idx.append(s)
                            f.lens.append(n)
                            txt.append(ch)
                            s += n
                    else:  # an inline object, page break, footnote reference...
                        chars.append(OBJECT)
                        f.idx.append(s)
                        f.lens.append(max(1, int(pe.get("endIndex", s + 1)) - s))
                        txt.append(OBJECT)
                if top:
                    full = "".join(txt)
                    f.paras.append(
                        Para(
                            int(el["startIndex"]),
                            int(el["endIndex"]),
                            full[:-1] if full.endswith("\n") else full,
                        )
                    )
            elif "table" in el:
                for row in el["table"].get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        walk(cell.get("content", []), False)

    walk(content, True)
    f.text = "".join(chars)
    return f


def find_unique(flat: Flat, old: str) -> tuple[int, int]:
    """The document range (start, end) of the one place `old` occurs, or a refusal."""
    n = flat.text.count(old)
    if n == 0:
        raise DocsRefused(
            "old_text was not found in the document text (it must match exactly, including spaces and line breaks; "
            "formatting marks such as ** or # are not part of the text)"
        )
    if n > 1:
        raise DocsRefused(
            f"old_text appears {n} times: include more surrounding text so it matches exactly once"
        )
    i = flat.text.index(old)
    j = i + len(old)
    for k in range(
        i, j - 1
    ):  # contiguous document indices: no table cell, row or other structure inside the match
        if flat.idx[k + 1] != flat.idx[k] + flat.lens[k]:
            raise DocsRefused(
                "old_text spans a table cell or other structure: edit each cell or paragraph with its own call"
            )
    start, end = flat.idx[i], flat.idx[j - 1] + flat.lens[j - 1]
    if OBJECT in old:
        raise DocsRefused("old_text contains a non-text element (image, page break...)")
    return start, end


def plan_edit(flat: Flat, old: str, new: str) -> list[dict[str, Any]]:
    """Replace `old` by `new`: insert the new text right AFTER the old (so it takes the old text's character style), then delete the old.
    Both requests only touch indices at or after `start`; nothing before or after the range moves relative to its neighbours."""
    start, end = find_unique(flat, old)
    if end >= flat.end:
        raise DocsRefused(
            "the final newline of a document cannot be replaced: leave it out of old_text"
        )
    reqs: list[dict[str, Any]] = []
    if new:
        reqs.append({"insertText": {"location": {"index": end}, "text": new}})
    reqs.append({"deleteContentRange": {"range": {"startIndex": start, "endIndex": end}}})
    return reqs


def _header(flat: Flat) -> tuple[list[tuple[str, Para]], Para | None]:
    """The leading `key: value` paragraphs (blank paragraphs between them allowed) and the last of them. A run counts as a header only if
    it holds a known header key (like brain/docs.normalize_export), so a body that merely starts with `Date: ...` is not mistaken for one."""
    run: list[tuple[str, Para]] = []
    for p in flat.paras:
        if not p.text.strip():
            continue
        m = _KEYLINE.match(p.text)
        if not m:
            break
        run.append((m.group(1), p))
    if not any(k in HEADER_KEYS for k, _ in run):
        return [], None
    return run, run[-1][1]


def plan_frontmatter(flat: Flat, lines: dict[str, str | None]) -> list[dict[str, Any]]:
    """`lines` maps a key to its whole new `key: value` line, or None to remove the key. Only the header paragraphs are touched."""
    run, last = _header(flat)
    have = {k: p for k, p in reversed(run)}  # the first occurrence wins
    groups: list[tuple[int, int, list[dict[str, Any]]]] = []  # (position, tiebreak, requests)
    adds: list[str] = []
    for key, line in lines.items():
        p = have.get(key)
        if p is None:
            if line is not None:
                adds.append(line)
            continue
        if line is None:  # remove the paragraph (and a blank spacer paragraph after it)
            end = p.end
            nxt = next((q for q in flat.paras if q.start == p.end), None)
            if nxt is not None and not nxt.text.strip() and nxt.end < flat.end:
                end = nxt.end
            if end >= flat.end:  # the document's last paragraph: leave its newline
                end = flat.end - 1
            if end > p.start:
                groups.append(
                    (
                        p.start,
                        1,
                        [
                            {
                                "deleteContentRange": {
                                    "range": {"startIndex": p.start, "endIndex": end}
                                }
                            }
                        ],
                    )
                )
        elif line != p.text:
            reqs: list[dict[str, Any]] = []
            if p.end - 1 > p.start:
                reqs.append(
                    {
                        "deleteContentRange": {
                            "range": {"startIndex": p.start, "endIndex": p.end - 1}
                        }
                    }
                )
            reqs.append({"insertText": {"location": {"index": p.start}, "text": line}})
            groups.append((p.start, 1, reqs))
    if adds:
        gone = {k for k, v in lines.items() if v is None}
        anchor = next(
            (q for k, q in reversed(run) if k not in gone), None
        )  # the last header line that survives
        if anchor is not None:  # a new paragraph after it: it takes that paragraph's style
            text = "".join("\n" + a for a in adds)
            groups.append(
                (
                    anchor.end - 1,
                    0,
                    [{"insertText": {"location": {"index": anchor.end - 1}, "text": text}}],
                )
            )
        elif run:  # every header line is being removed: the new ones go where the first one was, after its deletion
            text = "".join(a + "\n" for a in adds)
            at = run[0][1].start
            groups.append((at, 2, [{"insertText": {"location": {"index": at}, "text": text}}]))
        else:  # no header yet: new paragraphs at the very top, forced to normal text (the first paragraph may be a title)
            text = "".join(a + "\n" for a in adds)
            groups.append(
                (
                    1,
                    0,
                    [
                        {"insertText": {"location": {"index": 1}, "text": text}},
                        {
                            "updateParagraphStyle": {
                                "range": {"startIndex": 1, "endIndex": 1 + u16(text)},
                                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                                "fields": "namedStyleType",
                            }
                        },
                    ],
                )
            )
    if not groups:
        raise DocsRefused("the header already has exactly these values: nothing to change")
    groups.sort(key=lambda g: (-g[0], g[1]))  # bottom-up, so earlier indices stay valid
    return [r for _, _, rs in groups for r in rs]
