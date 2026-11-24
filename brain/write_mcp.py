"""brain_write: a small stdio MCP server that lets the librarian EDIT Brain notes in place (TASK-160, Ayman 2026-11-24).

Why: the claude.ai Drive connector can only modify files Claude created, so notes created elsewhere read canEdit=false. This server
uses the Drive service account (shared on the Atlas folder as WRITER) with scope `drive`. That credential object is separate from the
indexer's and brain-mcp's, which stay exactly drive.readonly (brain/auth.py is untouched).

Run: `uv run python -m brain.write_mcp` (stdio). Tools: note_info, update_note, rename_note, move_note. Hard limits:
- every call: the file (and for a move both parents) must have the Atlas folder as an ancestor, and must not be trashed;
- NO create, trash, delete, permission or sharing tools exist (the service account has no storage quota; new notes stay on the connector);
- update_note refuses when the file changed since `expected_modified_time` (no lost edits);
- every write appends one JSON line to ~/Library/Logs/agent-infra/brain-write.log (BRAIN_WRITE_LOG overrides)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
ATLAS_ID = "1g7thiA4_L57wihCfJalOiy2d9MY1WArz"  # the Brain folder (Atlas); BRAIN_WRITE_ROOT_ID overrides (tests, a moved brain)
KEY_FILE = "~/.config/agent-infra/google-service-account.json"
LOG_FILE = "~/Library/Logs/agent-infra/brain-write.log"
DOC_MIME = "application/vnd.google-apps.document"
FOLDER_MIME = "application/vnd.google-apps.folder"
MD_MIMES = frozenset({"text/markdown", "text/plain", "text/x-markdown"})
TEXT_CAP = 60_000  # note_info returns at most this many characters of the note
WRITE_CAP = 1_000_000  # update_note refuses a body larger than this
MAX_DEPTH = 25
_ID = re.compile(r"^[A-Za-z0-9_\-]{10,80}$")
_TS = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z$")
INFO_FIELDS = "id,name,mimeType,parents,modifiedTime,trashed,capabilities(canEdit,canRename,canMoveItemWithinDrive),size"


_FRONT = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)


def doc_markdown(markdown: str) -> str:
    """For a Google Doc: a `---` frontmatter fence would be imported as a horizontal rule plus a heading, and the indexer would lose
    the header keys. Write each `key: value` line as its own paragraph instead (the shape brain/docs.py normalize_export reads back)."""
    m = _FRONT.match(markdown)
    if not m:
        return markdown
    lines = [ln for ln in m.group(1).split("\n") if ln.strip()]
    if not lines or any(not re.match(r"^[A-Za-z_][A-Za-z0-9_-]*\s*:", ln) for ln in lines):
        return markdown  # not a plain key: value header (indented lists etc.): leave it alone
    return "\n\n".join(lines) + "\n\n" + markdown[m.end() :].lstrip("\n")


class WriteRefused(Exception):
    """A guard said no (the message is safe to show the librarian)."""


class WriteDrive(Protocol):
    """The slice of Drive this server uses. Real: GoogleWriteDrive; tests: a fake."""

    def get(self, file_id: str) -> dict[str, Any]: ...
    def read_text(self, file_id: str, mime: str, cap: int) -> str: ...
    def update_content(self, file_id: str, markdown: str, mime: str) -> dict[str, Any]: ...
    def rename(self, file_id: str, name: str) -> dict[str, Any]: ...
    def move(self, file_id: str, add_parent: str, remove_parent: str) -> dict[str, Any]: ...


class GoogleWriteDrive:
    """Blocking google-api-python-client calls (the MCP tools run them in a thread, one at a time)."""

    def __init__(self, service: Any) -> None:
        self._svc = service

    @classmethod
    def from_key_file(cls, path: str = KEY_FILE) -> GoogleWriteDrive:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        from brain.auth import read_private_file

        text = read_private_file(Path(path).expanduser())
        if not text:
            raise WriteRefused("no service account key file")
        info = json.loads(text)
        if info.get("type") != "service_account":
            raise WriteRefused("the key file is not a service account key")
        creds = service_account.Credentials.from_service_account_info(info, scopes=[DRIVE_SCOPE])
        return cls(build("drive", "v3", credentials=creds, cache_discovery=False))

    def get(self, file_id: str) -> dict[str, Any]:
        return (
            self._svc.files()
            .get(fileId=file_id, fields=INFO_FIELDS, supportsAllDrives=True)
            .execute()
        )

    def read_text(self, file_id: str, mime: str, cap: int) -> str:
        if mime == DOC_MIME:
            data = self._svc.files().export(fileId=file_id, mimeType="text/markdown").execute()
        else:
            data = self._svc.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
        data = data if isinstance(data, bytes) else str(data).encode()
        return data[: cap * 4].decode("utf-8", "replace")

    def update_content(self, file_id: str, markdown: str, mime: str) -> dict[str, Any]:
        from googleapiclient.http import MediaIoBaseUpload

        # For a Google Doc the media type text/markdown is IMPORTED into the existing Doc (it stays a Doc); for a .md file it is stored.
        media = MediaIoBaseUpload(
            io.BytesIO(markdown.encode("utf-8")), mimetype="text/markdown", resumable=False
        )
        return (
            self._svc.files()
            .update(fileId=file_id, media_body=media, fields=INFO_FIELDS, supportsAllDrives=True)
            .execute()
        )

    def rename(self, file_id: str, name: str) -> dict[str, Any]:
        return (
            self._svc.files()
            .update(fileId=file_id, body={"name": name}, fields=INFO_FIELDS, supportsAllDrives=True)
            .execute()
        )

    def move(self, file_id: str, add_parent: str, remove_parent: str) -> dict[str, Any]:
        return (
            self._svc.files()
            .update(
                fileId=file_id,
                addParents=add_parent,
                removeParents=remove_parent,
                fields=INFO_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )


class Writer:
    """The guards and the audit log around a WriteDrive. All methods are blocking (callers use a thread)."""

    def __init__(
        self,
        drive: WriteDrive,
        root_id: str = ATLAS_ID,
        log_path: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.drive, self.root = drive, root_id
        self.log_path = Path(
            os.path.expanduser(log_path or os.environ.get("BRAIN_WRITE_LOG") or LOG_FILE)
        )
        self.clock = clock

    # ---- guards ----------------------------------------------------------------------------------------------
    def _check_id(self, v: str, what: str = "file_id") -> str:
        if not isinstance(v, str) or not _ID.match(v):
            raise WriteRefused(f"{what} is not a Drive id")
        return v

    def in_atlas(self, file_id: str) -> bool:
        """True when Atlas is an ancestor of (or is) `file_id`. Walks parents upward; a loop, a missing parent or no route = False."""
        seen: set[str] = set()
        frontier = [file_id]
        for _ in range(MAX_DEPTH):
            nxt: list[str] = []
            for fid in frontier:
                if fid == self.root:
                    return True
                if fid in seen:
                    continue
                seen.add(fid)
                try:
                    meta = self.drive.get(fid)
                except Exception:
                    continue  # unreadable ancestor: not a route to Atlas
                nxt += list(meta.get("parents") or [])
            if not nxt:
                return False
            frontier = nxt
        return False

    def _guarded(self, file_id: str) -> dict[str, Any]:
        self._check_id(file_id)
        try:
            meta = self.drive.get(file_id)
        except Exception as e:
            raise WriteRefused(f"cannot read that file ({type(e).__name__})") from None
        if meta.get("trashed"):
            raise WriteRefused("that file is in the trash")
        if meta.get("mimeType") == FOLDER_MIME:
            raise WriteRefused("folders are not notes")
        if not self.in_atlas(file_id):
            raise WriteRefused("that file is not inside the Atlas folder")
        return meta

    def _log(
        self, tool: str, meta: dict[str, Any], old: str | None, new: str | None, **extra: Any
    ) -> None:
        line = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
            "tool": tool,
            "file_id": meta.get("id"),
            "title": meta.get("name"),
            "old_modified": old,
            "new_modified": new,
            **extra,
        }
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    # ---- tools -----------------------------------------------------------------------------------------------
    def note_info(self, file_id: str) -> dict[str, Any]:
        meta = self._guarded(file_id)
        mime = meta.get("mimeType", "")
        text = ""
        if mime == DOC_MIME or mime in MD_MIMES:
            text = self.drive.read_text(file_id, mime, TEXT_CAP)
        return {
            "id": meta["id"],
            "title": meta.get("name"),
            "mimeType": mime,
            "kind": "google_doc"
            if mime == DOC_MIME
            else "markdown_file"
            if mime in MD_MIMES
            else "other",
            "parents": meta.get("parents") or [],
            "modifiedTime": meta.get("modifiedTime"),
            "capabilities": meta.get("capabilities") or {},
            "text": text[:TEXT_CAP],
            "text_truncated": len(text) > TEXT_CAP,
        }

    def update_note(
        self, file_id: str, markdown: str, expected_modified_time: str
    ) -> dict[str, Any]:
        meta = self._guarded(file_id)
        if not isinstance(markdown, str) or not markdown.strip():
            raise WriteRefused("markdown is empty: refusing to blank a note")
        if len(markdown.encode("utf-8")) > WRITE_CAP:
            raise WriteRefused(f"markdown is larger than {WRITE_CAP} bytes")
        if not _TS.match(expected_modified_time or ""):
            raise WriteRefused("expected_modified_time must be the modifiedTime from note_info")
        mime = meta.get("mimeType", "")
        if mime != DOC_MIME and mime not in MD_MIMES:
            raise WriteRefused(
                f"cannot rewrite a {mime or 'file of unknown type'}: only Google Docs and markdown/text files"
            )
        if not (meta.get("capabilities") or {}).get("canEdit", False):
            raise WriteRefused("the service account cannot edit this file (canEdit=false)")
        if meta.get("modifiedTime") != expected_modified_time:
            raise WriteRefused(
                f"the note changed since you read it (modifiedTime is now {meta.get('modifiedTime')}): read it again"
            )
        body = doc_markdown(markdown) if mime == DOC_MIME else markdown
        new = self.drive.update_content(file_id, body, mime)
        self._log(
            "update_note",
            meta,
            meta.get("modifiedTime"),
            new.get("modifiedTime"),
            bytes=len(markdown.encode("utf-8")),
        )
        return {
            "id": file_id,
            "title": new.get("name"),
            "mimeType": new.get("mimeType"),
            "modifiedTime": new.get("modifiedTime"),
        }

    def rename_note(self, file_id: str, new_title: str) -> dict[str, Any]:
        meta = self._guarded(file_id)
        title = " ".join((new_title or "").split())
        if not title or len(title) > 200 or any(c in title for c in "/\\\x00"):
            raise WriteRefused("new_title must be 1-200 characters without slashes")
        if not (meta.get("capabilities") or {}).get("canRename", False):
            raise WriteRefused("the service account cannot rename this file (canRename=false)")
        new = self.drive.rename(file_id, title)
        self._log(
            "rename_note",
            meta,
            meta.get("modifiedTime"),
            new.get("modifiedTime"),
            old_title=meta.get("name"),
            new_title=title,
        )
        return {"id": file_id, "title": new.get("name"), "modifiedTime": new.get("modifiedTime")}

    def move_note(self, file_id: str, new_parent_id: str) -> dict[str, Any]:
        meta = self._guarded(file_id)
        self._check_id(new_parent_id, "new_parent_id")
        try:
            dest = self.drive.get(new_parent_id)
        except Exception:
            raise WriteRefused("cannot read the destination folder") from None
        if dest.get("mimeType") != FOLDER_MIME or dest.get("trashed"):
            raise WriteRefused("the destination is not a live folder")
        if not self.in_atlas(new_parent_id):
            raise WriteRefused("the destination is not inside the Atlas folder")
        parents = list(meta.get("parents") or [])
        if len(parents) != 1:
            raise WriteRefused("the note must have exactly one parent folder to be moved")
        if parents[0] == new_parent_id:
            raise WriteRefused("the note is already in that folder")
        if not (meta.get("capabilities") or {}).get("canMoveItemWithinDrive", False):
            raise WriteRefused(
                "the service account cannot move this file (canMoveItemWithinDrive=false)"
            )
        new = self.drive.move(file_id, new_parent_id, parents[0])
        self._log(
            "move_note",
            meta,
            meta.get("modifiedTime"),
            new.get("modifiedTime"),
            from_parent=parents[0],
            to_parent=new_parent_id,
        )
        return {
            "id": file_id,
            "title": new.get("name"),
            "parents": new.get("parents") or [],
            "modifiedTime": new.get("modifiedTime"),
        }


def build_server(writer: Writer):
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("brain_write")

    async def run(fn: Callable[..., dict[str, Any]], *a: Any) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(fn, *a)
        except WriteRefused as e:
            return {"error": "refused", "message": str(e)}
        except (
            Exception
        ) as e:  # a Drive failure: say what kind, never a stack trace or a credential
            status = getattr(getattr(e, "resp", None), "status", "")
            return {"error": "drive_error", "message": f"{type(e).__name__} {status}".strip()}

    @mcp.tool()
    async def note_info(file_id: str) -> dict[str, Any]:
        """Read one Brain note by Drive file id: title, mimeType, parents, modifiedTime, what this service account may do
        (capabilities) and the note text (Google Docs as markdown; capped at 60,000 characters). Only files inside the Atlas folder.
        Call this before update_note: pass its modifiedTime back as expected_modified_time."""
        return await run(writer.note_info, file_id)

    @mcp.tool()
    async def update_note(
        file_id: str, markdown: str, expected_modified_time: str
    ) -> dict[str, Any]:
        """Replace the whole content of an existing Brain note IN PLACE (a Google Doc stays a Doc; a .md file stays a .md file).
        `markdown` is the complete new body including the frontmatter header (for a Google Doc the `---` fence is written as one
        `key: value` paragraph per line, the shape the indexer reads from Docs). Refused if the note changed since
        `expected_modified_time` (take it from note_info), if the body is empty or over 1 MB, or if the file is outside Atlas.
        Cannot create notes. Returns the new modifiedTime."""
        return await run(writer.update_note, file_id, markdown, expected_modified_time)

    @mcp.tool()
    async def rename_note(file_id: str, new_title: str) -> dict[str, Any]:
        """Rename an existing Brain note (1-200 characters, no slashes). Only files inside the Atlas folder."""
        return await run(writer.rename_note, file_id, new_title)

    @mcp.tool()
    async def move_note(file_id: str, new_parent_id: str) -> dict[str, Any]:
        """Move an existing Brain note to another folder. Both the note's current folder and new_parent_id must be inside Atlas."""
        return await run(writer.move_note, file_id, new_parent_id)

    return mcp


def main() -> None:
    root = os.environ.get("BRAIN_WRITE_ROOT_ID") or ATLAS_ID
    build_server(
        Writer(
            GoogleWriteDrive.from_key_file(os.environ.get("BRAIN_WRITE_KEY_FILE") or KEY_FILE),
            root_id=root,
        )
    ).run()


if __name__ == "__main__":
    main()
