"""HubError: an HTTPException the service layer raises; MCP/REST layers both handle it."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException


class HubError(HTTPException):
    def __init__(
        self, status_code: int, detail: Any, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)


class RateLimited(HubError):
    """429 with a JSON body {code, message, retry_after} and a Retry-After header."""

    def __init__(self, message: str, retry_after: float) -> None:
        secs = max(1, int(retry_after + 0.999))
        super().__init__(
            429,
            {"code": "rate_limited", "message": message, "retry_after": secs},
            headers={"Retry-After": str(secs)},
        )
