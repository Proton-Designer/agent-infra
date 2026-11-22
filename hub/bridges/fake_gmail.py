"""An in-memory Gmail for tests and local development: inbox + sent, no network."""

from __future__ import annotations

import email.policy
from email.message import EmailMessage
from itertools import count

from hub.bridges.gmail import GmailMessage


class FakeGmail:
    def __init__(self) -> None:
        self.inbox: dict[str, GmailMessage] = {}
        self.sent: list[EmailMessage] = []
        self.send_threads: list[str | None] = []
        self.fail_send = False
        self._n = count(1)

    def deliver(
        self,
        *,
        from_: str,
        subject: str,
        text: str,
        auth_results: str
        | None = "mx.google.com; dkim=pass header.i=@instinct.example header.s=s1;"
        " spf=pass smtp.mailfrom=instinct.example; dmarc=pass header.from=instinct.example",
        extra_headers: list[tuple[str, str]] | None = None,
        html: str = "",
    ) -> str:
        n = next(self._n)
        mid = f"g{n:04d}"
        headers: list[tuple[str, str]] = []
        if auth_results is not None:
            headers.append(("Authentication-Results", auth_results))  # Gmail prepends its own
        headers += [("From", from_), ("To", "hub@example.test"), ("Subject", subject)]
        headers += extra_headers or []
        self.inbox[mid] = GmailMessage(mid, f"t{n:04d}", headers, text, html, n)
        return mid

    async def list_ids(self, query: str, max_results: int = 50) -> list[str]:
        return list(self.inbox)[-max_results:]

    async def get(self, message_id: str) -> GmailMessage:
        return self.inbox[message_id]

    async def send(self, raw: bytes, thread_id: str | None = None) -> tuple[str, str]:
        if self.fail_send:
            raise RuntimeError("gmail down")
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        assert isinstance(msg, EmailMessage)
        self.sent.append(msg)
        self.send_threads.append(thread_id)
        n = next(self._n)
        return f"s{n:04d}", thread_id or f"t{n:04d}"
