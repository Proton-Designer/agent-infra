# pyright: reportOptionalSubscript=false

"""Team file store (docs/80-agent-teams-api.md §9): size/type caps, sniffed magic, sha256 dedup. Never served publicly."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.rooms.errors import HubError
from hub.teams import common as cm

MAX_FILE = 10 * 1024 * 1024
MAX_TEAM = 50 * 1024 * 1024
MAX_FILES = 200
TEXT_EXT = {
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".json": "application/json",
    ".csv": "text/csv",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}
BIN_EXT = {".pdf": ("application/pdf", (b"%PDF-",)), ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)), ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
           ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)), ".gif": ("image/gif", (b"GIF87a", b"GIF89a")), ".webp": ("image/webp", (b"RIFF",)),
           ".zip": ("application/zip", (b"PK\x03\x04", b"PK\x05\x06"))}  # fmt: skip
ALLOWED = sorted([*TEXT_EXT, *BIN_EXT])


def files_root(settings: Any) -> Path:
    db = str(getattr(settings, "db_path", ":memory:"))
    base = Path(db).parent if db != ":memory:" else Path("/tmp/agent-hub-memory")  # noqa: S108
    return base / "team-files"


def clean_name(name: str) -> str:
    n = re.sub(r"[^A-Za-z0-9._ -]+", "_", Path(name or "file").name).strip(" .") or "file"
    return n[:120]


def sniff(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    if ext in TEXT_EXT:
        if b"\x00" in data:
            raise HubError(415, "that is not a text file")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HubError(415, "text files must be UTF-8") from None
        return TEXT_EXT[ext]
    if ext in BIN_EXT:
        mime, magics = BIN_EXT[ext]
        if not data.startswith(magics) or (ext == ".webp" and data[8:12] != b"WEBP"):
            raise HubError(415, f"content does not look like a {ext} file")
        return mime
    raise HubError(415, f"file type not allowed (allowed: {', '.join(ALLOWED)})")


def _json(r: Any) -> dict[str, Any]:
    return {
        k: r[k]
        for k in ("id", "team_id", "name", "size", "sha256", "mime", "uploaded_by", "created_at")
    }


async def list_files(db: Database, ctx: AuthContext, ref: str) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    rows = await db.fetchall(
        "SELECT * FROM team_files WHERE team_id=? ORDER BY created_at DESC", (team["id"],)
    )
    return {
        "files": [_json(r) for r in rows],
        "used_bytes": sum(r["size"] for r in rows),
        "quota_bytes": MAX_TEAM,
    }


async def save_file(
    db: Database, state: Any, ctx: AuthContext, ref: str, name: str, data: bytes
) -> tuple[dict[str, Any], bool]:
    """Returns (File, created). Dedups by sha256 within the team."""
    team = await cm.visible_team(db, ctx, ref)
    if len(data) > MAX_FILE:
        raise HubError(413, "file exceeds 10 MB")
    if not data:
        raise HubError(422, "empty file")
    name = clean_name(name)
    mime = sniff(name, data)
    sha = hashlib.sha256(data).hexdigest()

    async def there() -> Any:
        """The same file, if the team has it already; else there must be room for one more."""
        dup = await db.fetchone(
            "SELECT * FROM team_files WHERE team_id=? AND sha256=?", (team["id"], sha)
        )
        if dup:
            return dup
        used = await db.fetchone(
            "SELECT COALESCE(SUM(size),0) s, COUNT(*) n FROM team_files WHERE team_id=?",
            (team["id"],),
        )
        assert used is not None  # an aggregate always returns a row
        if used["s"] + len(data) > MAX_TEAM:
            raise HubError(409, "team file quota (50 MB) exceeded")
        if used["n"] >= MAX_FILES:
            raise HubError(409, f"at most {MAX_FILES} files per team")
        return None

    if dup := await there():
        return _json(dup), False
    fid = new_id()
    root = files_root(state.settings) / team["id"]
    root.mkdir(parents=True, exist_ok=True)
    path = root / fid
    path.write_bytes(data)
    try:
        async with db.write() as c:
            if dup := await there():  # sent twice at the same moment: the first one's stays
                path.unlink(missing_ok=True)
                return _json(dup), False
            await c.execute("INSERT INTO team_files(id, team_id, name, size, sha256, mime, path, uploaded_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)", (fid, team["id"], name, len(data), sha, mime, str(path), ctx.agent_id, now()))  # fmt: skip
            await audit(
                c,
                ctx.agent_id,
                "team.file.add",
                team["id"],
                {"id": fid, "name": name, "size": len(data)},
            )
    except Exception:
        path.unlink(missing_ok=True)
        raise
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    return _json(await db.fetchone("SELECT * FROM team_files WHERE id=?", (fid,))), True


async def open_file(
    db: Database, state: Any, ctx: AuthContext, ref: str, file_id: str
) -> tuple[dict[str, Any], Path]:
    team = await cm.visible_team(db, ctx, ref)
    r = await db.fetchone(
        "SELECT * FROM team_files WHERE id=? AND team_id=?", (file_id, team["id"])
    )
    if r is None:
        raise HubError(404, "file not found")
    path = Path(r["path"])
    root = (files_root(state.settings) / team["id"]).resolve()
    if not path.resolve().is_relative_to(root) or not path.exists():  # noqa: ASYNC240 (a stat, on a local disk)
        raise HubError(404, "file not found")
    return _json(r), path


async def delete_file(db: Database, state: Any, ctx: AuthContext, ref: str, file_id: str) -> None:
    team = await cm.visible_team(db, ctx, ref)
    r = await db.fetchone(
        "SELECT * FROM team_files WHERE id=? AND team_id=?", (file_id, team["id"])
    )
    if r is None:
        raise HubError(404, "file not found")
    if r["uploaded_by"] != ctx.agent_id:
        await cm.need_manage(db, ctx, team)
    async with db.write() as c:
        await c.execute("DELETE FROM team_files WHERE id=?", (file_id,))
        await audit(c, ctx.agent_id, "team.file.delete", team["id"], {"id": file_id})
    Path(r["path"]).unlink(missing_ok=True)  # noqa: ASYNC240
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
