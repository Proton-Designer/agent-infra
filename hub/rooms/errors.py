"""HubError: an HTTPException the service layer raises; MCP/REST layers both handle it."""

from __future__ import annotations

from fastapi import HTTPException


class HubError(HTTPException):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(status_code=status_code, detail=detail)
