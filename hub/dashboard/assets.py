"""The console's scripts and styles (CONSOLE-TAB-GLITCH). A page links each file by a hash of its content, so a browser may keep
it for good: a tab switch on the phone then costs the page itself, not one more round trip per file. A deploy changes the hash,
and with it the address. A file asked for without its current hash is asked about on every use, as before: without that a browser
keeps an old stylesheet for hours after a deploy and draws the new page's markup with it."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

STATIC = Path(__file__).parent / "static"
FOREVER = "public, max-age=31536000, immutable"


@lru_cache(maxsize=256)
def _hash(path: str, mtime_ns: int, size: int) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def version(path: str | Path) -> str:
    st = Path(path).stat()
    return _hash(str(path), st.st_mtime_ns, st.st_size)


def asset(name: str) -> str:
    """`asset("os.css")` in a template: the file's address with its content hash."""
    return f"/dashboard/static/{name}?v={version(STATIC / name)}"


class ConsoleStatic(StaticFiles):
    def file_response(
        self, full_path: Any, stat_result: Any, scope: Scope, status_code: int = 200
    ) -> Response:
        got = super().file_response(full_path, stat_result, scope, status_code)
        # only the hash of what is on disk NOW: an older page asking for its old hash must not pin the new file under it
        current = scope.get("query_string", b"") == f"v={version(full_path)}".encode()
        got.headers["Cache-Control"] = FOREVER if current else "no-cache"
        return got
