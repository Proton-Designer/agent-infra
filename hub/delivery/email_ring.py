"""EMAIL-RING: the `email` wake type, a doorbell for agents that start a run when a mail arrives (Alfred on Gemini, Halford on Meta Muse).

ONE fixed mail per ring: subject `[HUB] ring <name>`, one fixed request-style body line, no Auto-Submitted header (Muse Mail files auto-generated mail as intake review). No message content, sender
ids or room names (ADR 0008). It goes FROM the hub's own Gmail account (HUB_EMAIL_RING_FROM, never Ayman's) TO one address of the
HUB_EMAIL_RING_TO allowlist, chosen per wake (`target.to`). SMTP submission to smtp.gmail.com:587 (STARTTLS) with a Gmail APP PASSWORD
read from the Keychain item `agent-hub-email-ring`; the password is never in env files, logs, audit rows or exception text (a failure
is reduced to a class). Pure functions here; the dispatcher (wake.py) owns coalescing, caps and the ring/lapse bookkeeping."""

from __future__ import annotations

import hashlib
import re
import smtplib
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import make_msgid

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_TIMEOUT_S = 20.0
KEYCHAIN_ITEM = "agent-hub-email-ring"  # account = the sender address; read like GITHUB_TOKEN_ITEM
MIN_INTERVAL_S = (
    30  # global floor between rings per agent (the wake's own min_interval_s can raise it)
)
DEFAULT_DAILY_CAP = 30  # rings per agent per rolling 24 h (HUB_EMAIL_RING_DAILY_CAP)
BODY = "New Agent Hub messages are waiting for you. Please read your hub inbox and reply there."
NAME = re.compile(r"^[A-Za-z0-9._-]{1,40}$")  # goes into the subject: no spaces, no line breaks
ADDRESS = re.compile(r"^[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,24}$")

# error classes (the only thing a wake_log row, an audit row or an alert ever carries)
E_CONFIG = "email_not_configured"
E_NO_PASSWORD = "no_token"
E_AUTH = "smtp_auth"
E_AUTH_BLOCKED = (
    "smtp_auth_blocked"  # not sent: the last login was refused and the password has not changed
)
AUTH_BLOCK_KEY = "email_ring_auth_block"  # hub_state: fingerprint of the password Gmail refused
E_REFUSED = "smtp_recipient_refused"
E_SMTP = "smtp_error"
E_NETWORK = "network_error"
E_TIMEOUT = "timeout"
E_REJECTED = (
    "smtp_rejected"  # the server took the login and refused the mail for good (a 5xx answer)
)
E_PAUSED = "paused"
PASSING = frozenset(
    {E_SMTP, E_NETWORK, E_TIMEOUT, E_PAUSED}
)  # tried again later; the rest need a person


def subject(name: str, at: datetime, number: int) -> str:
    """`[HUB] ring <name>` stays first (Alfred's trigger and the Gmail filter match it); the UTC ring time and the day's
    ring counter make every mail its own Gmail conversation."""
    return f"[HUB] ring {name} {at.astimezone(UTC):%H:%M:%S} #{number}"


def norm(addr: object) -> str:
    return addr.strip().lower() if isinstance(addr, str) else ""


@dataclass(frozen=True)
class EmailPolicy:
    """Sender and recipient allowlist (hub-side env). Empty = no email wakes."""

    sender: str = ""
    recipients: frozenset[str] = frozenset()
    daily_cap: int = DEFAULT_DAILY_CAP

    @classmethod
    def from_env(
        cls, sender: str | None, recipients: list[str] | None, daily_cap: int | None = None
    ) -> EmailPolicy:
        return cls(
            norm(sender),
            frozenset(a for a in (norm(r) for r in recipients or []) if a),
            DEFAULT_DAILY_CAP if daily_cap is None else max(1, int(daily_cap)),
        )

    def check(self, target: Mapping[str, object]) -> str:
        """Raise ValueError (safe to show) unless this wake may be set or fired; returns the recipient."""
        to = norm(target.get("to"))
        if not self.sender or not ADDRESS.fullmatch(self.sender):
            raise ValueError("email wakes are off on this hub (HUB_EMAIL_RING_FROM is not set)")
        if not self.recipients:
            raise ValueError("email wakes are off on this hub (HUB_EMAIL_RING_TO is empty)")
        if to not in self.recipients:
            raise ValueError("target.to is not on this hub's HUB_EMAIL_RING_TO allowlist")
        if to == self.sender:
            raise ValueError("an email wake cannot be sent from and to the same address")
        return to


def validate_target(t: Mapping[str, object]) -> dict[str, str]:
    if set(t) != {"name", "to"}:
        raise ValueError("wake.target for email needs exactly name and to")
    name, to = t["name"], norm(t["to"])
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("target.name must be a short plain label (letters, digits, . _ -)")
    if not ADDRESS.fullmatch(to):
        raise ValueError("target.to must be an email address")
    return {"name": name, "to": to}


def build(sender: str, to: str, name: str, at: datetime, number: int) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject(name, at, number)
    msg["Message-ID"] = make_msgid(
        domain=sender.rsplit("@", 1)[-1]
    )  # its own id; never In-Reply-To/References
    msg.set_content(BODY)
    return msg


def classify(exc: BaseException) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return E_AUTH
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return E_REFUSED
    if isinstance(exc, TimeoutError):
        return E_TIMEOUT
    if isinstance(exc, smtplib.SMTPResponseException) and exc.smtp_code >= 500:
        return E_REJECTED
    if isinstance(exc, smtplib.SMTPException):
        return E_SMTP
    return E_NETWORK  # OSError, ssl.SSLError, anything else on the wire


def send_smtp(sender: str, to: str, name: str, password: str, at: datetime, number: int) -> None:
    """Blocking (the dispatcher calls it through a thread). Raises; the caller reduces it with classify(): the text of an exception
    can carry the login, so nothing here logs or re-raises it."""
    msg = build(sender, to, name, at, number)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_S) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(sender, password)
        s.send_message(msg)


Mailer = Callable[
    [str, str, str, str, datetime, int], None
]  # (sender, to, name, password, ring time, day counter) -> None, raises on failure


def fingerprint(password: str) -> str:
    """A short one-way mark of the password Gmail refused (never the password); a different Keychain value clears the block."""
    return hashlib.sha256(("email-ring:" + password).encode()).hexdigest()[:16]
