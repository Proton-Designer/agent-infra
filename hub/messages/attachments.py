"""Message attachments (TASK-165). Bytes on disk (ULID file names, never the client's), metadata in `attachments`.

An upload is pending until a send claims it in the message's transaction. Everything that reads a message gets
`attachments: [{id,name,mime,size,image}]` through `attach` (called by reactions.attach, the one hook all read paths share).
The file name and mime are peer content: sanitised here, escaped by every renderer. Only png/jpeg/gif/webp with matching magic
bytes are images (served inline); everything else downloads as an attachment and is never rendered.

HEIC/HEIF (iPhone photos): browsers other than Safari cannot draw them, so on upload the hub makes a JPEG preview next to the
original with macOS `sips` (`<id>.preview.jpg`; the original is kept untouched for download and for agents). The envelope then
says `preview: true` and the console shows `?preview=1` inline. Where `sips` is missing or the file is not a decodable HEIC, the
upload is stored as a plain file (mime application/octet-stream, download only): no preview is promised that cannot be made.

What a READER can do with a file is decided here once (`form_of`, `opens`), from its bytes and never from the type its sender's
computer guessed: get_attachment answers with it, and `who_cannot_open` tells the sender at send time who is left out."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import logging
import os
import re
import shutil
import socket
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from starlette.datastructures import UploadFile

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.limits import Limits
from hub.rooms import perms
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

log = logging.getLogger("hub.messages.attachments")
MAX_FILE = 25 * 1024 * 1024
MAX_PER_MESSAGE = 5
MAX_PENDING = 20  # per uploader
PENDING_TTL_S = 3600
FRAMING = 64 * 1024  # multipart overhead allowed on top of the file cap
_MIME = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,60}/[a-z0-9][a-z0-9.+-]{0,100}$")
_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}


HEIC_MIMES = ("image/heic", "image/heif")
_HEIC_BRANDS = {
    b"heic": "image/heic", b"heix": "image/heic", b"hevc": "image/heic", b"hevx": "image/heic",
    b"heim": "image/heic", b"heis": "image/heic", b"mif1": "image/heif", b"msf1": "image/heif",
    b"heif": "image/heif",
}  # fmt: skip
PREVIEW_PX = 1600


def heic_mime(head: bytes) -> str | None:
    """image/heic or image/heif when the ISO-BMFF `ftyp` box names a HEIF brand (magic bytes, never the declared type)."""
    return _HEIC_BRANDS.get(head[8:12]) if head[4:8] == b"ftyp" else None


def preview_path(path: Path) -> Path:
    return path.with_name(path.name + ".preview.jpg")


async def make_preview(path: Path) -> bool:
    """JPEG preview of a HEIC/HEIF with `sips` (macOS). False when sips is missing, fails, or times out."""
    exe = shutil.which("sips")
    if exe is None:
        return False
    out = preview_path(path)
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "-s", "format", "jpeg", "-s", "formatOptions", "85", "-Z", str(PREVIEW_PX), str(path), "--out", str(out),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await asyncio.wait_for(proc.wait(), 30)
    except (TimeoutError, OSError):
        out.unlink(missing_ok=True)
        return False
    ok = (
        proc.returncode == 0
        and out.exists()
        and out.stat().st_size > 0
        and out.read_bytes()[:3] == b"\xff\xd8\xff"
    )
    if not ok:
        out.unlink(missing_ok=True)
    return ok


async def small_jpeg(path: Path) -> bytes | None:
    """A picture of at most PREVIEW_PX as JPEG bytes, for a reader the original is too big for. None where `sips` is missing."""
    out = preview_path(path)
    try:
        return await asyncio.to_thread(out.read_bytes) if await make_preview(path) else None
    finally:
        out.unlink(
            missing_ok=True
        )  # only a HEIC keeps its preview; nothing else would ever delete this one


def attachments_root(settings: Any) -> Path:
    db = str(getattr(settings, "db_path", ":memory:"))
    base = Path(db).parent if db != ":memory:" else Path("/tmp/agent-hub-memory")  # noqa: S108
    return base / "attachments"


def clean_name(name: str | None) -> str:
    """A display name only: no path, no control or bidi characters, at most 120 chars. Never used as a file name."""
    n = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    n = "".join(ch for ch in n if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    return n.strip(" .")[:120] or "file"


def image_mime(declared: str, head: bytes) -> str | None:
    if declared not in _MAGIC or not head.startswith(_MAGIC[declared]):
        return None
    if declared == "image/webp" and head[8:12] != b"WEBP":
        return None
    return declared


def public(r: Any) -> dict[str, Any]:
    return {
        "id": r["id"],
        "name": r["name"],
        "mime": r["mime"],
        "size": r["size"],
        "image": bool(r["is_image"]),
        "preview": r["mime"]
        in HEIC_MIMES,  # a JPEG preview exists (GET ...?preview=1): HEIC/HEIF only
    }


# ---- what a reader can do with a file ------------------------------------------------------------------
NO_FILES = {  # kinds whose way into the hub carries no file at all
    "voice": "it listens and speaks, files do not reach it",
    "spectre": "it reads through Slack, where files are not passed on",
}
NO_PICTURES = (
    "chatgpt",
    "gemini",
    "perplexity",
)  # their apps do not promise to show a tool's picture


READ_BYTES = 256 * 1024


def _parts(path: Path) -> Iterator[str]:
    """The file as text, a piece at a time: a page of a 25 MB file never puts the file in memory. Raises UnicodeDecodeError."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    with path.open("rb") as f:
        while data := f.read(READ_BYTES):
            yield decoder.decode(data)
    yield decoder.decode(b"", final=True)


@lru_cache(maxsize=512)  # a stored file never changes, and its name is unique
def text_length(path: Path) -> int | None:
    """How many characters the file has as text, or None when it is not text. The bytes decide: valid UTF-8 without NULs, and not a
    PDF (which can be plain ASCII and still says nothing to a reader)."""
    with path.open("rb") as f:
        if f.read(5) == b"%PDF-":
            return None
    n = 0
    try:
        for part in _parts(path):
            if "\0" in part:
                return None
            n += len(part)
    except UnicodeDecodeError:
        return None
    return n


def read_part(path: Path, offset: int, limit: int) -> str:
    """`limit` characters of a text file from character `offset` on; reads no further than that."""
    out, at = "", 0
    for part in _parts(path):
        out += part[max(0, offset - at) :][: limit - len(out)]
        at += len(part)
        if len(out) >= limit:
            break
    return out


def form_of(r: Any, path: Path) -> str:
    """picture, text or other."""
    if r["is_image"] or (r["mime"] in HEIC_MIMES and preview_path(path).exists()):
        return "picture"
    return "other" if text_length(path) is None else "text"


def on_hub_machine(machine: str | None) -> bool:
    """Is this agent (agents.machine) on the hub's own computer, whose disk holds the files? Not said = yes: every agent registered
    from another computer has its machine set. The hub's computer is `mini` everywhere in the hub."""
    own = os.environ.get("HUB_MACHINE", "").strip() or socket.gethostname().split(".")[0]
    return (machine or "").strip().lower() in ("", "mini", own.lower())


def opens(kind: str, tier: str, machine: str | None, form: str) -> str | None:
    """None when such an agent can read a file of this form with get_attachment, else why not."""
    if kind in ("human", "system"):
        return None
    if kind in NO_FILES:
        return NO_FILES[kind]
    if tier in ("owner", "local") and on_hub_machine(machine):
        return None  # it opens the file itself, from the hub's disk
    if form == "text":
        return None
    if form == "picture":
        return "its app may not show pictures" if kind in NO_PICTURES else None
    return "it can read text and pictures only"


async def who_cannot_open(
    db: Database, state: Any, sent: dict[str, Any], sender: str
) -> list[dict[str, Any]]:
    """For the answer to a send: [{file, id, why, agents}] for each file some reader cannot open. An address that is read by
    somebody else counts as that reader. Never fails a send that happened."""
    try:
        files = await db.fetchall(
            "SELECT * FROM attachments WHERE message_id=? ORDER BY id", (sent["id"],)
        )
        if not files:
            return []
        copied = [c["to"] for c in sent.get("_forwarded", [])]
        readers = await db.fetchall(
            "SELECT id, kind, trust_tier, machine FROM agents WHERE revoked_at IS NULL AND id != ? AND ((inbox_to IS NULL AND id IN"
            f" (SELECT agent_id FROM members WHERE room_id=?)) OR id IN ({','.join('?' * len(copied))})) ORDER BY id",
            (sender, sent["room_id"], *copied),
        )
        out = []
        for r in files:
            path = attachments_root(state.settings) / r["room_id"].replace(":", "_") / r["id"]
            form = await asyncio.to_thread(form_of, r, path)
            left: dict[str, list[str]] = {}
            for a in readers:
                if why := opens(a["kind"], a["trust_tier"], a["machine"], form):
                    left.setdefault(why, []).append(a["id"])
            out += [
                {"file": r["name"], "id": r["id"], "why": why, "agents": ids[:20]}
                for why, ids in left.items()
            ]
        return out
    except Exception:
        log.exception("could not tell who can open the files", extra={"message": sent.get("id")})
        return []


# A send-only address is read by somebody else, who gets a copy of the message in another room (messages/forward.py). The copy has no
# rows here; the files are the original's. The hub alone can make such a copy: `caused_by` a sender chooses is always in its own room.
_COPIES = (
    "messages c JOIN messages o ON o.id=c.caused_by AND o.room_id != c.room_id"
    " JOIN attachments a ON a.message_id=o.id AND json_extract(c.data,'$.forwarded.message_id')=o.id"
)


async def attach(db: Database, envs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Set `attachments` on every envelope / short message dict (in place). Always present, [] when none."""
    ids = [e["id"] for e in envs]
    found: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i : i + 400]
        marks = ",".join("?" * len(chunk))
        rows = await db.fetchall(
            f"SELECT a.*, a.message_id AS shown_on FROM attachments a WHERE a.message_id IN ({marks})"
            f" UNION ALL SELECT a.*, c.id AS shown_on FROM {_COPIES} WHERE c.id IN ({marks}) ORDER BY id",
            (*chunk, *chunk),
        )
        for r in rows:
            found.setdefault(r["shown_on"], []).append(public(r))
    for e in envs:
        e["attachments"] = found.get(e["id"], [])
    return envs


async def authorize_upload(db: Database, ctx: AuthContext, room_ref: str, limits: Limits) -> Any:
    """The same gate as a send: scope, membership/post policy, archive, global pause."""
    if "hub:send" not in ctx.scopes:
        await rooms.deny(db, ctx, "attachment.upload", room_ref, (403, "missing scope hub:send"))
    room = await rooms.get_room(db, room_ref, ctx)
    me = await rooms.get_member(db, room["id"], ctx.agent_id)
    d = perms.can_post(room["kind"], room["post_policy"], me["role"] if me else None, ctx.tier)
    if d is None and room["archived_at"]:
        d = (409, "room is archived")
    if d:
        await rooms.deny(db, ctx, "attachment.upload", room["id"], d)
    await limits.guard_paused(db, ctx)
    return room


def check_length(raw: str | None) -> None:
    """Content-Length is required and checked BEFORE the body is parsed (parsing spools to a temp file)."""
    if raw is None or not raw.isdigit():
        raise HubError(411, "Content-Length is required")
    if int(raw) > MAX_FILE + FRAMING:
        raise HubError(413, "file exceeds 25 MB")


async def save_upload(
    db: Database, settings: Any, ctx: AuthContext, room: Any, up: UploadFile
) -> dict[str, Any]:
    pending = await db.fetchone(
        "SELECT COUNT(*) n FROM attachments WHERE uploader_id=? AND message_id IS NULL",
        (ctx.agent_id,),
    )
    if pending is not None and pending["n"] >= MAX_PENDING:
        raise HubError(409, f"at most {MAX_PENDING} unsent attachments at a time")
    aid = new_id()
    root = attachments_root(settings) / room["id"].replace(":", "_")
    root.mkdir(parents=True, exist_ok=True)
    path = root / aid
    sha, size, head = hashlib.sha256(), 0, b""
    try:
        with path.open("wb") as out:  # noqa: ASYNC230 (a local disk, bounded by MAX_FILE)
            while chunk := await up.read(256 * 1024):
                size += len(chunk)
                if size > MAX_FILE:
                    raise HubError(413, "file exceeds 25 MB")
                if not head:
                    head = chunk[:16]
                sha.update(chunk)
                out.write(chunk)
        if size == 0:
            raise HubError(422, "empty file")
        declared = (up.content_type or "").split(";")[0].strip().lower()
        img = image_mime(declared, head)
        mime = img or (declared if _MIME.match(declared) else "application/octet-stream")
        heic = None if img else heic_mime(head)
        if heic:
            mime = heic if await make_preview(path) else "application/octet-stream"
        elif mime in HEIC_MIMES:  # a declared-only HEIC type without HEIC bytes is not one
            mime = "application/octet-stream"
        row = {
            "id": aid,
            "name": clean_name(up.filename),
            "mime": mime,
            "size": size,
            "is_image": int(img is not None),
        }
        async with db.write() as c:
            put = await c.execute(
                # counted again where it is stored: files sent up side by side do not pass the limit together
                "INSERT INTO attachments(id, room_id, uploader_id, name, mime, size, sha256, is_image, created_at)"
                " SELECT ?,?,?,?,?,?,?,?,? WHERE"
                " (SELECT COUNT(*) FROM attachments WHERE uploader_id=? AND message_id IS NULL) < ?",
                (
                    aid,
                    room["id"],
                    ctx.agent_id,
                    row["name"],
                    mime,
                    size,
                    sha.hexdigest(),
                    row["is_image"],
                    now(),
                    ctx.agent_id,
                    MAX_PENDING,
                ),
            )
            if put.rowcount != 1:
                raise HubError(409, f"at most {MAX_PENDING} unsent attachments at a time")
            await audit(
                c,
                ctx.agent_id,
                "attachment.upload",
                room["id"],
                {"id": aid, "size": size, "mime": mime},
            )
    except BaseException:
        path.unlink(missing_ok=True)
        preview_path(path).unlink(missing_ok=True)
        raise
    return public(row)


Attach = Callable[
    [str], Awaitable[list[str]]
]  # room id -> ids of uploads that wait there for the message


def uploads(db: Database, settings: Any, ctx: AuthContext, files: list[UploadFile]) -> Attach:
    """For a message whose room is only known when it is posted: the files are saved there, then."""

    async def into(room_id: str) -> list[str]:
        out: list[str] = []
        try:
            for f in files:
                out.append((await save_upload(db, settings, ctx, {"id": room_id}, f))["id"])
        except (
            BaseException
        ):  # one was refused: those before it do not wait for a message that never comes
            await drop_unsent(db, settings, ctx, out)
            raise
        return out

    return into


def copies(db: Database, settings: Any, ctx: AuthContext, message_id: str) -> Attach:
    """The files of a message that is posted again elsewhere: a copy for the new one. One no longer on disk is left out."""

    async def copy_over(room_id: str) -> list[str]:
        rows = await db.fetchall(
            "SELECT * FROM attachments WHERE message_id=? ORDER BY id", (message_id,)
        )
        root, out = attachments_root(settings), []
        try:
            for r in rows:
                src = root / r["room_id"].replace(":", "_") / r["id"]
                if not src.is_file():
                    continue
                aid = new_id()
                dst = root / room_id.replace(":", "_") / aid
                dst.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.copyfile, src, dst)
                if preview_path(src).is_file():
                    await asyncio.to_thread(shutil.copyfile, preview_path(src), preview_path(dst))
                async with db.write() as c:
                    await c.execute(
                        "INSERT INTO attachments(id, room_id, uploader_id, name, mime, size, sha256, is_image, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            aid,
                            room_id,
                            ctx.agent_id,
                            r["name"],
                            r["mime"],
                            r["size"],
                            r["sha256"],
                            r["is_image"],
                            now(),
                        ),
                    )
                out.append(aid)
        except BaseException:
            await drop_unsent(db, settings, ctx, out)
            raise
        return out

    return copy_over


async def drop_unsent(db: Database, settings: Any, ctx: AuthContext, ids: list[str] | None) -> None:
    """Files saved for a message that was then refused: gone at once, rows and bytes, so they do not count as unsent. One that
    did go out with a message stays."""
    for aid in ids or []:
        async with db.write() as c:
            async with c.execute(
                "DELETE FROM attachments WHERE id=? AND uploader_id=? AND message_id IS NULL RETURNING room_id",
                (aid, ctx.agent_id),
            ) as cur:
                r = await cur.fetchone()
        if r is not None:
            path = attachments_root(settings) / r["room_id"].replace(":", "_") / aid
            path.unlink(missing_ok=True)
            preview_path(path).unlink(missing_ok=True)


async def discard(db: Database, settings: Any, ctx: AuthContext, message_id: str) -> None:
    """A message that was taken back at once: the files its remover had put on it go, rows and bytes. Nobody else's do."""
    async with db.write() as c:
        async with c.execute(
            "SELECT id, room_id FROM attachments WHERE message_id=? AND uploader_id=?",
            (message_id, ctx.agent_id),
        ) as cur:
            rows = list(await cur.fetchall())
        if not rows:
            return
        await c.execute(
            "DELETE FROM attachments WHERE message_id=? AND uploader_id=?",
            (message_id, ctx.agent_id),
        )
        await audit(
            c, ctx.agent_id, "attachment.discard", message_id, {"ids": [r["id"] for r in rows]}
        )
    for r in rows:
        path = attachments_root(settings) / r["room_id"].replace(":", "_") / r["id"]
        path.unlink(missing_ok=True)
        preview_path(path).unlink(missing_ok=True)


async def claim(c: Any, ctx: AuthContext, room_id: str, message_id: str, ids: list[str]) -> None:
    """Inside the message's write transaction: each id must be a pending upload of the sender in THIS room."""
    for aid in ids:
        async with c.execute(
            "SELECT uploader_id, room_id, message_id FROM attachments WHERE id=?", (aid,)
        ) as cur:
            r = await cur.fetchone()
        if r is None or r["uploader_id"] != ctx.agent_id or r["message_id"] is not None:
            raise HubError(422, f"attachment {aid} is not an unsent upload of yours")
        if r["room_id"] != room_id:
            raise HubError(422, f"attachment {aid} was uploaded for a different room")
        await c.execute("UPDATE attachments SET message_id=? WHERE id=?", (message_id, aid))


def check_ids(ids: list[str] | None) -> list[str]:
    out = list(dict.fromkeys(ids or []))
    if len(out) > MAX_PER_MESSAGE:
        raise HubError(422, f"at most {MAX_PER_MESSAGE} attachments per message")
    if not all(re.fullmatch(r"[0-9A-Za-z]{10,40}", i) for i in out):
        raise HubError(422, "attachments must be ids returned by an upload")
    return out


async def _has_copy(db: Database, agent_id: str, message_id: str) -> bool:
    """Was a copy of this message made for `agent_id`? It is in the DM of the sender and that reader (messages/forward.py)."""
    m = await db.fetchone("SELECT sender_id FROM messages WHERE id=?", (message_id,))
    if m is None:
        return False
    return (
        await db.fetchone(
            f"SELECT 1 FROM {_COPIES} JOIN members mem ON mem.room_id=c.room_id AND mem.agent_id=?"
            " WHERE c.room_id=? AND o.id=? LIMIT 1",
            (agent_id, rooms.dm_room_id(m["sender_id"], agent_id), message_id),
        )
        is not None
    )


async def open_for(db: Database, settings: Any, ctx: AuthContext, aid: str) -> tuple[Any, Path]:
    """Row + path if `ctx` may read it: a member of the message's room, or of the room of a copy the hub made for the reader of a
    send-only address (the owner tier may read any, audited when not a member); a pending upload only by its uploader. Unknown,
    forbidden and missing look the same (404)."""
    missing = HubError(
        404,
        f"attachment not found, or not visible to {ctx.agent_id}: give a file's id (not a message's), from a message you can read",
    )
    if "hub:read" not in ctx.scopes:
        raise HubError(403, "missing scope hub:read")
    r = await db.fetchone("SELECT * FROM attachments WHERE id=?", (aid,))
    ok = False
    if r is not None:
        if r["message_id"] is None:
            ok = r["uploader_id"] == ctx.agent_id
        else:
            member = await rooms.get_member(db, r["room_id"], ctx.agent_id)
            ok = member is not None or await _has_copy(db, ctx.agent_id, r["message_id"])
            if not ok and ctx.tier == "owner":  # allowed, and leaves a trace
                ok = True
                async with db.write() as c:
                    await audit(c, ctx.agent_id, "attachment.read.owner", r["room_id"], {"id": aid})
    if not ok or r is None:
        raise missing
    root = (attachments_root(settings) / r["room_id"].replace(":", "_")).resolve()
    path = (root / r["id"]).resolve()
    if not path.is_relative_to(root) or not path.exists():  # noqa: ASYNC240
        raise missing
    return r, path


def serve(
    r: Any, path: Path, force_download: bool = False, preview: bool = False
) -> tuple[Path, str, dict[str, str]]:
    """(file, media type, headers) for a download. `preview` serves the JPEG made for a HEIC/HEIF, inline; if there is none it is 404."""
    if preview:
        pv = preview_path(path)
        if r["mime"] not in HEIC_MIMES or not pv.exists():  # noqa: ASYNC240
            raise HubError(404, "no preview for this attachment")
        base = r["name"].rsplit(".", 1)[0] or "preview"
        return pv, "image/jpeg", headers({**dict(r), "name": base + ".jpg", "is_image": 1})
    return (
        path,
        r["mime"] if r["is_image"] else "application/octet-stream",
        headers(r, force_download),
    )


def headers(r: Any, force_download: bool = False) -> dict[str, str]:
    from urllib.parse import quote

    inline = bool(r["is_image"]) and not force_download
    disp = "inline" if inline else "attachment"
    return {
        "Content-Disposition": f"{disp}; filename*=UTF-8''{quote(r['name'], safe='')}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "Cache-Control": "private, max-age=3600",
    }


async def sweep_pending(db: Database, settings: Any) -> int:
    """Delete uploads that were never sent (older than PENDING_TTL_S) and their files."""
    from hub.auth.tokens import in_seconds

    rows = await db.fetchall(
        "SELECT id, room_id FROM attachments WHERE message_id IS NULL AND created_at < ?",
        (in_seconds(-PENDING_TTL_S),),
    )
    gone = 0
    for r in rows:
        async with db.write() as c:
            # the row first: a file that was sent since it was read keeps both
            cur = await c.execute(
                "DELETE FROM attachments WHERE id=? AND message_id IS NULL", (r["id"],)
            )
        if cur.rowcount != 1:
            continue
        f = attachments_root(settings) / r["room_id"].replace(":", "_") / r["id"]
        f.unlink(missing_ok=True)  # noqa: ASYNC240
        preview_path(f).unlink(missing_ok=True)  # noqa: ASYNC240
        gone += 1
    return gone
