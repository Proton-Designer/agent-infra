"""Drive access for the indexer: a small async protocol, the real client, and an in-memory fake.

Scope is `drive.readonly` and nothing broader (CLAUDE.md). The real client wraps the blocking
google-api-python-client in threads; tests use `FakeDrive` and never touch Google.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from brain.model import FOLDER_MIME, DriveFile

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
DOWNLOAD_CAP = 2_000_000  # a whole-file download never reads more than this (notes are <= 1 MB)
FILE_FIELDS = (
    "id,name,mimeType,parents,md5Checksum,size,modifiedTime,createdTime,webViewLink,trashed,"
    "lastModifyingUser(displayName,me)"
)
_RATE_REASONS = frozenset(
    {"userRateLimitExceeded", "rateLimitExceeded", "sharingRateLimitExceeded"}
)
_ID = re.compile(r"^[A-Za-z0-9_\-]+$")


class DriveError(Exception):
    """A Drive API failure. `retryable` follows Google's guidance (429, 5xx, rate-limit 403)."""

    def __init__(
        self, status: int, reason: str = "", message: str = "", retry_after: float | None = None
    ) -> None:
        super().__init__(f"drive {status} {reason}: {message}".strip())
        self.status, self.reason, self.retry_after = status, reason, retry_after

    @property
    def retryable(self) -> bool:
        return self.status in (429, 500, 502, 503, 504) or (
            self.status == 403 and self.reason in _RATE_REASONS
        )


class AuthExpired(DriveError):
    """The refresh token is invalid, revoked or expired: re-run `brain auth` (never retried)."""

    def __init__(self, message: str = "") -> None:
        super().__init__(401, "authExpired", message or "Google refused the saved credentials")


class InvalidPageToken(DriveError):
    """changes.list rejected the saved token: the indexer falls back to a full rebuild."""


@dataclass
class Change:
    file_id: str
    removed: bool
    file: DriveFile | None = None  # absent when removed


@dataclass
class ChangesPage:
    changes: list[Change]
    next_page_token: str | None = None
    new_start_page_token: str | None = None  # set on the last page only


class DriveClient(Protocol):
    async def get_start_page_token(self) -> str: ...

    async def list_children(self, folder_id: str) -> list[DriveFile]:
        """Non-trashed direct children (files and folders)."""
        ...

    async def get_file(self, file_id: str) -> DriveFile | None:
        """None if the file does not exist or is not visible."""
        ...

    async def list_changes(self, page_token: str) -> ChangesPage: ...

    async def download(self, file_id: str, max_bytes: int | None = None) -> bytes:
        """Raw bytes of a non-native file (`alt=media`), or just its first `max_bytes`. Never
        cached by the caller."""
        ...

    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        """A Google-native file exported as `mime_type` (files.export). Raises DriveError(413) if the
        export is larger than `max_bytes`, DriveError(400/403) if the format is not offered. Never
        cached by the caller."""
        ...


# --------------------------------------------------------------------------------------------
# real client
# --------------------------------------------------------------------------------------------
def to_drive_file(raw: dict[str, Any]) -> DriveFile:
    size = raw.get("size")
    return DriveFile(
        drive_id=raw["id"],
        name=raw.get("name", ""),
        mime_type=raw.get("mimeType", ""),
        parents=list(raw.get("parents") or []),
        md5=raw.get("md5Checksum"),
        size=int(size) if size is not None else None,
        modified_time=raw.get("modifiedTime"),
        created_time=raw.get("createdTime"),
        web_url=raw.get("webViewLink"),
        trashed=bool(raw.get("trashed", False)),
        last_modifying_user=(raw.get("lastModifyingUser") or {}).get("displayName"),
        mine=bool((raw.get("lastModifyingUser") or {}).get("me", False)),
    )


def convert_http_error(e: Any, *, token_call: bool = False) -> DriveError:
    """googleapiclient HttpError -> DriveError (reason from the JSON error body)."""
    status = int(getattr(e.resp, "status", 0) or 0)
    reason, message = "", ""
    try:
        body = json.loads(e.content.decode() if isinstance(e.content, bytes) else e.content)
        err = body.get("error", {})
        message = str(err.get("message", ""))
        errors = err.get("errors") or []
        reason = str(errors[0].get("reason", "")) if errors else str(err.get("status", ""))
    except (ValueError, AttributeError, TypeError, IndexError):
        pass
    retry_after = None
    try:
        retry_after = float(e.resp.get("retry-after"))
    except (TypeError, ValueError, AttributeError):
        pass
    if token_call and status in (400, 410):
        return InvalidPageToken(status, reason, message, retry_after)
    return DriveError(status, reason, message, retry_after)


class GoogleDrive:
    """DriveClient over a google-api-python-client `drive` v3 service (injectable for tests)."""

    def __init__(self, service: Any, own_sign_in: bool = False) -> None:
        """`own_sign_in`: the sign-in is the Brain's own (the service account), so Drive's "me" is the Brain's writer. With a
        person's sign-in "me" is that person, whose edits are exactly what must call a pass."""
        self._svc = service
        self._own = own_sign_in
        self._lock = asyncio.Lock()  # httplib2 is not thread-safe: one call at a time

    @classmethod
    def from_credentials(cls, credentials: Any, own_sign_in: bool = False) -> GoogleDrive:
        from googleapiclient.discovery import build

        service = build("drive", "v3", credentials=credentials, cache_discovery=False)
        return cls(service, own_sign_in)

    def _file(self, raw: dict[str, Any]) -> DriveFile:
        got = to_drive_file(raw)
        if not self._own:
            got.mine = False
        return got

    async def _run(self, fn: Callable[[], Any], *, token_call: bool = False) -> Any:
        from google.auth.exceptions import RefreshError
        from googleapiclient.errors import HttpError

        async with self._lock:
            try:
                return await asyncio.to_thread(fn)
            except HttpError as e:
                raise convert_http_error(e, token_call=token_call) from e
            except RefreshError as e:
                raise AuthExpired(str(e)[:200]) from e

    async def get_start_page_token(self) -> str:
        res = await self._run(
            lambda: self._svc.changes().getStartPageToken(supportsAllDrives=True).execute()
        )
        return str(res["startPageToken"])

    async def list_children(self, folder_id: str) -> list[DriveFile]:
        if not _ID.match(folder_id):
            raise ValueError(f"bad folder id: {folder_id!r}")
        out: list[DriveFile] = []
        page: str | None = None
        while True:
            res = await self._run(
                lambda page=page: (
                    self._svc.files()
                    .list(
                        q=f"'{folder_id}' in parents and trashed=false",
                        fields=f"nextPageToken, files({FILE_FIELDS})",
                        pageSize=1000,
                        pageToken=page,
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    )
                    .execute()
                )
            )
            out.extend(self._file(f) for f in res.get("files", []))
            page = res.get("nextPageToken")
            if not page:
                return out

    async def get_file(self, file_id: str) -> DriveFile | None:
        try:
            raw = await self._run(
                lambda: (
                    self._svc.files()
                    .get(fileId=file_id, fields=FILE_FIELDS, supportsAllDrives=True)
                    .execute()
                )
            )
        except DriveError as e:
            if e.status == 404:
                return None
            raise
        return self._file(raw)

    async def list_changes(self, page_token: str) -> ChangesPage:
        res = await self._run(
            lambda: (
                self._svc.changes()
                .list(
                    pageToken=page_token,
                    pageSize=1000,
                    includeRemoved=True,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                    fields=(
                        "nextPageToken,newStartPageToken,"
                        f"changes(fileId,removed,file({FILE_FIELDS}))"
                    ),
                )
                .execute()
            ),
            token_call=True,
        )
        changes = [
            Change(
                c["fileId"],
                bool(c.get("removed")),
                self._file(c["file"]) if c.get("file") else None,
            )
            for c in res.get("changes", [])
        ]
        return ChangesPage(changes, res.get("nextPageToken"), res.get("newStartPageToken"))

    async def download(self, file_id: str, max_bytes: int | None = None) -> bytes:
        # Always a ranged request, so a mislabelled multi-GB file can never be read whole.
        last = (max_bytes - 1) if max_bytes else DOWNLOAD_CAP

        def fetch() -> Any:
            req = self._svc.files().get_media(fileId=file_id)
            req.headers["Range"] = f"bytes=0-{last}"
            return req.execute()

        data = bytes(await self._run(fetch))
        if max_bytes is None and len(data) > DOWNLOAD_CAP:
            raise DriveError(413, "fileTooLarge", f"file is larger than {DOWNLOAD_CAP} bytes")
        return data

    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        import io

        from googleapiclient.http import MediaIoBaseDownload

        def fetch() -> bytes:
            req = self._svc.files().export_media(fileId=file_id, mimeType=mime_type)
            buf = io.BytesIO()
            dl = MediaIoBaseDownload(buf, req, chunksize=256 * 1024)
            done = False
            while not done:
                _status, done = dl.next_chunk()
                if buf.tell() > max_bytes:  # stop reading: never hold an unbounded export
                    raise DriveError(
                        413, "exportTooLarge", f"export is larger than {max_bytes} bytes"
                    )
            return buf.getvalue()

        return bytes(await self._run(fetch))


# --------------------------------------------------------------------------------------------
# in-memory fake
# --------------------------------------------------------------------------------------------
@dataclass
class _Node:
    file: DriveFile
    content: bytes = b""
    seq: int = 0  # sequence of the last change to this file
    removed: bool = False
    plain: bytes | None = None  # Docs: the text/plain export
    markdown_export: bool = True  # Docs: whether text/markdown is offered


@dataclass
class _Fault:
    op: str
    status: int
    reason: str
    times: int
    retry_after: float | None = None


class FakeDrive:
    """A Drive in memory: folder tree, md5, a changes feed with opaque page tokens, and fault
    injection. Mutators are synchronous test helpers; DriveClient methods are async."""

    MY_DRIVE = "0MyDrive"

    def __init__(self, page_size: int = 1000) -> None:
        self.page_size = page_size
        self._nodes: dict[str, _Node] = {}
        self._seq = 0
        self._n = 0
        self._floor = 0  # tokens below this are invalid
        self._faults: list[_Fault] = []
        self.calls: dict[str, int] = {}
        self.download_ranges: list[int | None] = []
        self.exports: list[tuple[str, str]] = []  # (file_id, mime) of every export call
        self.on_list_children: Callable[[str], None] | None = None
        self._nodes[self.MY_DRIVE] = _Node(
            DriveFile(self.MY_DRIVE, "My Drive", FOLDER_MIME, parents=[])
        )

    # ---- test helpers --------------------------------------------------------------------
    def _tick(self) -> int:
        self._seq += 1
        return self._seq

    def _ts(self) -> str:
        self._n += 1
        return f"2026-11-21T10:{self._n // 60:02d}:{self._n % 60:02d}.000Z"

    def _new_id(self) -> str:
        return f"id{len(self._nodes):04d}"

    def _add(self, f: DriveFile, content: bytes = b"") -> str:
        f.modified_time = f.created_time = self._ts()
        f.web_url = f"https://drive.google.com/file/d/{f.drive_id}/view"
        f.last_modifying_user = "Fake User"
        self._nodes[f.drive_id] = _Node(f, content, self._tick())
        return f.drive_id

    def add_folder(self, name: str, parent: str | None = None) -> str:
        fid = self._new_id()
        return self._add(DriveFile(fid, name, FOLDER_MIME, parents=[parent or self.MY_DRIVE]))

    def add_file(
        self, name: str, content: str | bytes, parent: str | None = None, mime: str | None = None
    ) -> str:
        data = content.encode() if isinstance(content, str) else content
        fid = self._new_id()
        f = DriveFile(
            fid,
            name,
            mime or "text/markdown",
            parents=[parent or self.MY_DRIVE],
            md5=hashlib.md5(data).hexdigest(),
            size=len(data),
        )
        return self._add(f, data)

    def add_native(self, name: str, parent: str | None = None, mime: str | None = None) -> str:
        """A Google Doc/Sheet: no md5, no downloadable bytes."""
        fid = self._new_id()
        return self._add(
            DriveFile(
                fid,
                name,
                mime or "application/vnd.google-apps.document",
                parents=[parent or self.MY_DRIVE],
            )
        )

    def add_doc(
        self,
        name: str,
        markdown: str,
        parent: str | None = None,
        *,
        plain: str | None = None,
        markdown_export: bool = True,
    ) -> str:
        """A Google Doc: no md5, no size, no downloadable bytes; exportable as text/markdown (when
        `markdown_export`) and text/plain (`plain`, defaulting to the markdown)."""
        fid = self.add_native(name, parent)
        node = self._nodes[fid]
        node.content = markdown.encode()
        node.plain = (plain if plain is not None else markdown).encode()
        node.markdown_export = markdown_export
        return fid

    def edit(self, file_id: str, content: str | bytes) -> None:
        node = self._nodes[file_id]
        data = content.encode() if isinstance(content, str) else content
        if node.file.is_google_native:  # a Doc: no md5/size, only modifiedTime moves
            node.content = data
            if node.plain is not None:
                node.plain = data
            node.file.modified_time, node.seq = self._ts(), self._tick()
            return
        node.content, node.file.md5, node.file.size = data, hashlib.md5(data).hexdigest(), len(data)
        node.file.modified_time, node.seq = self._ts(), self._tick()

    def touch(self, file_id: str) -> None:
        """Metadata-only change (modifiedTime moves, md5 does not)."""
        node = self._nodes[file_id]
        node.file.modified_time, node.seq = self._ts(), self._tick()

    def rename(self, file_id: str, name: str) -> None:
        node = self._nodes[file_id]
        node.file.name, node.seq = name, self._tick()

    def move(self, file_id: str, new_parent: str) -> None:
        node = self._nodes[file_id]
        node.file.parents, node.seq = [new_parent], self._tick()

    def trash(self, file_id: str) -> None:
        node = self._nodes[file_id]
        node.file.trashed, node.seq = True, self._tick()

    def remove(self, file_id: str) -> None:
        node = self._nodes[file_id]
        node.removed, node.seq = True, self._tick()

    def fail_next(
        self,
        op: str,
        status: int,
        reason: str = "",
        times: int = 1,
        retry_after: float | None = None,
    ) -> None:
        """The next `times` calls of `op` (get_start_page_token|list_children|get_file|
        list_changes|download) raise a DriveError."""
        self._faults.append(_Fault(op, status, reason, times, retry_after))

    def invalidate_tokens(self) -> None:
        """Make every token issued so far unusable (Drive occasionally expires them)."""
        self._seq += 1
        self._floor = self._seq

    # ---- DriveClient ---------------------------------------------------------------------
    def _enter(self, op: str) -> None:
        self.calls[op] = self.calls.get(op, 0) + 1
        for fault in self._faults:
            if fault.op == op and fault.times > 0:
                fault.times -= 1
                raise DriveError(fault.status, fault.reason, "injected", fault.retry_after)

    def _snapshot(self, node: _Node) -> DriveFile:
        return DriveFile(**{**node.file.__dict__, "parents": list(node.file.parents)})

    async def get_start_page_token(self) -> str:
        self._enter("get_start_page_token")
        return str(self._seq)

    async def list_children(self, folder_id: str) -> list[DriveFile]:
        self._enter("list_children")
        if self.on_list_children:
            self.on_list_children(folder_id)
        return [
            self._snapshot(n)
            for n in self._nodes.values()
            if folder_id in n.file.parents and not n.file.trashed and not n.removed
        ]

    async def get_file(self, file_id: str) -> DriveFile | None:
        self._enter("get_file")
        node = self._nodes.get(file_id)
        return None if node is None or node.removed else self._snapshot(node)

    async def list_changes(self, page_token: str) -> ChangesPage:
        self._enter("list_changes")
        try:
            after, offset = (int(x) for x in (page_token.split(":") + ["0"])[:2])
        except ValueError:
            raise InvalidPageToken(400, "invalid", "bad page token") from None
        if after > self._seq or after < self._floor:
            raise InvalidPageToken(400, "invalid", "token from the future")
        pending = sorted(
            (n for n in self._nodes.values() if n.seq > after and n.file.drive_id != self.MY_DRIVE),
            key=lambda n: n.seq,
        )
        page = pending[offset : offset + self.page_size]
        changes = [
            Change(n.file.drive_id, True)
            if n.removed
            else Change(n.file.drive_id, False, self._snapshot(n))
            for n in page
        ]
        if offset + self.page_size < len(pending):
            return ChangesPage(changes, next_page_token=f"{after}:{offset + self.page_size}")
        return ChangesPage(changes, new_start_page_token=str(self._seq))

    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        self._enter("export")
        self.exports.append((file_id, mime_type))
        node = self._nodes.get(file_id)
        if node is None or node.removed:
            raise DriveError(404, "notFound", "no such file")
        if node.file.mime_type != "application/vnd.google-apps.document":
            raise DriveError(403, "exportNotSupported", "only Docs are exported here")
        if mime_type == "text/markdown":
            if not node.markdown_export:
                raise DriveError(400, "invalid", "export format not supported")
            data = node.content
        elif mime_type == "text/plain":
            data = node.plain if node.plain is not None else node.content
        else:
            raise DriveError(400, "invalid", "export format not supported")
        if len(data) > max_bytes:
            raise DriveError(413, "exportTooLarge", "export is too large")
        return data

    async def download(self, file_id: str, max_bytes: int | None = None) -> bytes:
        self._enter("download")
        self.download_ranges.append(max_bytes)
        node = self._nodes.get(file_id)
        if node is None or node.removed:
            raise DriveError(404, "notFound", "no such file")
        if node.file.is_google_native or node.file.is_folder:
            raise DriveError(403, "fileNotDownloadable", "native Google files need export")
        if max_bytes is None and len(node.content) > DOWNLOAD_CAP:
            raise DriveError(413, "fileTooLarge", "file is too large")
        return node.content[:max_bytes] if max_bytes else node.content
