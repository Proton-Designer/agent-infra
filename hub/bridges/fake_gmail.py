"""An in-memory Gmail for tests and local development: inbox + sent, no network."""

from __future__ import annotations

import email.policy
import email.utils
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
from itertools import count

from hub.bridges.gmail import GmailMessage


class FakeGmail:
    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self.clock = clock or (lambda: datetime.now(UTC))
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
        message_id: str | None = None,
        received: bool = True,
        date_ms: int | None = None,
        date_header: str | None = None,
    ) -> str:
        n = next(self._n)
        mid = f"g{n:04d}"
        headers: list[tuple[str, str]] = []
        if auth_results is not None:
            headers.append(("Authentication-Results", auth_results))  # Gmail prepends its own
        if received:  # Gmail prepends: its internal hop on top, then the mx.google.com hop
            headers.append(
                ("Received", "by 2002:a05:6a00:1 with SMTP id x; Sun, 22 Nov 2026 12:00:00 -0600")
            )
            headers.append(
                ("Received", "from mail.instinct.example by mx.google.com with ESMTPS id g1")
            )
        when = datetime.fromtimestamp(
            date_ms / 1000 if date_ms is not None else self.clock().timestamp() + 1, UTC
        )
        headers.append(
            ("Date", email.utils.format_datetime(when) if date_header is None else date_header)
        )
        headers += [("From", from_), ("To", "hub@example.test"), ("Subject", subject)]
        if message_id != "":  # "" = deliver without a Message-ID header
            headers.append(("Message-ID", message_id or f"<{mid}@instinct.example>"))
        headers += extra_headers or []
        self.inbox[mid] = GmailMessage(
            mid,
            f"t{n:04d}",
            headers,
            text,
            html,
            date_ms if date_ms is not None else int((self.clock().timestamp() + 1) * 1000),
        )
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
