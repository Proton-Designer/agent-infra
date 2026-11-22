"""The Gmail surface the email bridge needs, as a Protocol, plus the real client.

Scopes (checked 2026-11-21, developers.google.com/workspace/gmail/api/auth/scopes):
`gmail.readonly` (restricted: list/get) and `gmail.send` (sensitive: messages.send with a
base64url RFC 2822 `raw`, developers.google.com/workspace/gmail/api/guides/sending). NOTHING broader:
no modify/compose/insert/settings, so the bridge can neither delete nor label mail, and tracks what it
has processed itself (email_seen).
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
)


@dataclass(frozen=True)
class GmailMessage:
    id: str
    thread_id: str
    headers: list[tuple[str, str]]  # in message order, top first
    text: str = ""  # decoded text/plain part ("" if none)
    html: str = ""  # decoded text/html part, only used when there is no text part
    internal_date_ms: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def header(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k.lower() == name.lower()]


class GmailClient(Protocol):
    async def list_ids(self, query: str, max_results: int = 50) -> list[str]: ...
    async def get(self, message_id: str) -> GmailMessage: ...
    async def send(self, raw: bytes, thread_id: str | None = None) -> tuple[str, str]:
        """Send one RFC 2822 message; returns (message id, thread id)."""
        ...


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _is_attachment(part: dict[str, Any]) -> bool:
    """Attachments and forwarded messages are never the reply body: skip them (and what is inside)."""
    if part.get("filename"):
        return True
    if str(part.get("mimeType", "")).lower().startswith("message/"):
        return True
    for h in part.get("headers") or []:
        if (
            str(h.get("name", "")).lower() == "content-disposition"
            and "attachment" in str(h.get("value", "")).lower()
        ):
            return True
    return False


def _walk(part: dict[str, Any], out: dict[str, str]) -> None:
    if _is_attachment(part):
        return
    mt = part.get("mimeType", "")
    body = (part.get("body") or {}).get("data")
    if body and mt in ("text/plain", "text/html") and mt not in out:
        out[mt] = _decode(body)
    for p in part.get("parts") or []:
        _walk(p, out)


class GoogleGmail:
    """The real client (google-api-python-client, blocking calls run in a thread). Credentials come
    from an authorized-user JSON file the user created with `python -m hub.bridges.gmail_auth`
    (NU-10); the file is read O_NOFOLLOW-style by the caller and never logged."""

    def __init__(self, token_file: Path) -> None:
        self._token_file = token_file
        self._svc: Any = None

    def _service(self) -> Any:
        if self._svc is None:
            from google.oauth2.credentials import Credentials  # pyright: ignore
            from googleapiclient.discovery import build  # pyright: ignore

            creds = Credentials.from_authorized_user_file(str(self._token_file), list(SCOPES))
            self._svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._svc

    async def list_ids(self, query: str, max_results: int = 50) -> list[str]:
        def run() -> list[str]:
            r = (
                self._service()
                .users()
                .messages()
                .list(userId="me", q=query, maxResults=max_results)
                .execute()
            )
            return [m["id"] for m in r.get("messages", [])]

        return await asyncio.to_thread(run)

    async def get(self, message_id: str) -> GmailMessage:
        def run() -> GmailMessage:
            m = (
                self._service()
                .users()
                .messages()
                .get(userId="me", id=message_id, format="full")
                .execute()
            )
            payload = m.get("payload") or {}
            headers = [(h["name"], h["value"]) for h in payload.get("headers", [])]
            bodies: dict[str, str] = {}
            _walk(payload, bodies)
            return GmailMessage(
                m["id"],
                m.get("threadId", ""),
                headers,
                bodies.get("text/plain", ""),
                bodies.get("text/html", ""),
                int(m.get("internalDate", 0)),
            )

        return await asyncio.to_thread(run)

    async def send(self, raw: bytes, thread_id: str | None = None) -> tuple[str, str]:
        def run() -> tuple[str, str]:
            body: dict[str, Any] = {"raw": base64.urlsafe_b64encode(raw).decode()}
            if thread_id:
                body["threadId"] = thread_id
            r = self._service().users().messages().send(userId="me", body=body).execute()
            return r["id"], r.get("threadId", "")

        return await asyncio.to_thread(run)
