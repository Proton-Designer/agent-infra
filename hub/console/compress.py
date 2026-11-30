"""CONSOLE-TAB-INSTANT: console pages and fragments go out gzipped (Chat is 200 KB of HTML, a phone's tap waited for it).

GET only: an answer to a POST (a token shown once, a form's result) is left as it is. The cookie is SameSite=Strict and
every change needs a custom header, so another site cannot make the owner's browser fetch these to measure their length."""

from __future__ import annotations

import gzip
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute
from starlette.responses import HTMLResponse

SMALL = 1024


class Compressed(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def run(request: Request) -> Response:
            got = await handle(request)
            if request.method != "GET" or "gzip" not in request.headers.get("accept-encoding", ""):
                return got
            if not isinstance(got, HTMLResponse) and "text/html" not in got.headers.get(
                "content-type", ""
            ):
                return got
            body = bytes(getattr(got, "body", b""))  # a stream has none: left alone
            if len(body) < SMALL or "content-encoding" in got.headers:
                return got
            got.body = gzip.compress(body, compresslevel=5)
            got.headers["content-encoding"] = "gzip"
            got.headers["content-length"] = str(len(got.body))
            got.headers.add_vary_header("Accept-Encoding")
            return got

        return run
