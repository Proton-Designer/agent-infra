"""Files on a directive (TASK-210 F6). Same caps and content sniffing as team files; never served publicly; always data.

A file is uploaded first and belongs to nobody but its uploader until a directive created by that same identity claims it. The
disk name is the id, so nothing the uploader typed ever reaches a path."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.rooms.errors import HubError
from hub.teams.files import MAX_FILE, clean_name, files_root, sniff

PER_DIRECTIVE = 20
MAX_BYTES = 50 * 1024 * 1024
MAX_UNCLAIMED = 40
UNCLAIMED_S = 24 * 3600


def root(settings: Any) -> Path:
    return files_root(settings) / "_directives"


def _public(r: Any) -> dict[str, Any]:
    return {k: r[k] for k in ("id", "name", "size", "mime", "uploaded_by", "created_at")}


async def upload(
    db: Database, state: Any, ctx: AuthContext, name: str, data: bytes
) -> dict[str, Any]:
    if "hub:directives" not in ctx.scopes:
        raise HubError(403, "missing scope hub:directives")
    if len(data) > MAX_FILE:
        raise HubError(413, "file exceeds 10 MB")
    if not data:
        raise HubError(422, "empty file")
    name = clean_name(name)
    mime = sniff(name, data)
    await purge(db, state)

    async def room_left() -> None:
        held = await db.fetchone(
            "SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM goal_files WHERE goal_id IS NULL AND uploaded_by=?",
            (ctx.agent_id,),
        )
        assert held is not None  # an aggregate always returns a row
        if held["n"] >= MAX_UNCLAIMED or held["s"] + len(data) > MAX_BYTES:
            raise HubError(409, "too many uploads are waiting for a directive")

    await room_left()  # before anything is written to the disk
    fid = new_id()
    folder = root(state.settings)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / fid
    path.write_bytes(data)
    try:
        async with db.write() as c:
            await room_left()  # and where it counts: uploads side by side do not pass together
            await c.execute(
                "INSERT INTO goal_files(id, name, size, sha256, mime, uploaded_by, created_at) VALUES (?,?,?,?,?,?,?)",
                (fid, name, len(data), hashlib.sha256(data).hexdigest(), mime, ctx.agent_id, now()),
            )
            await audit(c, ctx.agent_id, "directive.file.upload", fid, {"size": len(data)})
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return _public(await db.fetchone("SELECT * FROM goal_files WHERE id=?", (fid,)))


def check_ids(ids: Any) -> list[str]:
    if ids is None:
        return []
    if not isinstance(ids, list) or not all(isinstance(i, str) and 0 < len(i) <= 64 for i in ids):
        raise HubError(422, "file_ids must be a list of upload ids")
    found = list(dict.fromkeys(ids))
    if len(found) > PER_DIRECTIVE:
        raise HubError(422, f"at most {PER_DIRECTIVE} files per directive")
    return found


async def claim(db: Database, c: Any, ctx: AuthContext, goal_id: str, ids: list[str]) -> None:
    """Inside the creating write transaction: only the uploader's own, still unclaimed files; all or nothing."""
    total = 0
    for fid in ids:
        r = await db.fetchone(
            "SELECT size FROM goal_files WHERE id=? AND goal_id IS NULL AND uploaded_by=?",
            (fid, ctx.agent_id),
        )
        if r is None:
            raise HubError(422, "an attached file is gone or not yours: add it again")
        total += r["size"]
        await c.execute("UPDATE goal_files SET goal_id=? WHERE id=?", (goal_id, fid))
    if total > MAX_BYTES:
        raise HubError(409, "the files of one directive may total 50 MB")


async def listing(db: Database, goal_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT * FROM goal_files WHERE goal_id=? ORDER BY created_at, id", (goal_id,)
    )
    return [_public(r) for r in rows]


async def locate(
    db: Database, state: Any, goal_id: str, file_id: str
) -> tuple[dict[str, Any], Path]:
    """The caller has already checked that it may see the directive."""
    r = await db.fetchone("SELECT * FROM goal_files WHERE id=? AND goal_id=?", (file_id, goal_id))
    path = root(state.settings) / r["id"] if r else None
    if r is None or path is None or not path.is_file():  # noqa: ASYNC240 (a stat, on a local disk)
        raise HubError(404, "file not found")
    return _public(r), path


async def purge(db: Database, state: Any) -> None:
    old = await db.fetchall(
        "SELECT id FROM goal_files WHERE goal_id IS NULL AND created_at < ?",
        (in_seconds(-UNCLAIMED_S),),
    )
    for r in old:
        async with db.write() as c:
            # the row first: a file that a directive took since it was read keeps both
            cur = await c.execute(
                "DELETE FROM goal_files WHERE id=? AND goal_id IS NULL", (r["id"],)
            )
        if cur.rowcount == 1:
            (root(state.settings) / r["id"]).unlink(missing_ok=True)
