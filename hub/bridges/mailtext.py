"""Pure functions for the email bridge: who really sent a message, what its body says, and the
doorbell we send. Everything that comes out of an inbound message is UNTRUSTED data."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr
from html.parser import HTMLParser

from hub.bridges.gmail import GmailMessage

MAX_REPLY_CHARS = 4000
TRUSTED_AUTHSERV = frozenset({"mx.google.com"})  # the receiving server's own verdict header
ID_RE = re.compile(r"\bid:([0-9A-HJKMNP-TV-Z]{26})\b")
SUBJECT_PART = re.compile(r"[^A-Za-z0-9#_.:-]")


# ---------------------------------------------------------------- who sent it
@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str  # short code for the audit row, never message content


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower()


def _auth_results(msg: GmailMessage) -> tuple[str, list[str]] | None:
    """The TOPMOST Authentication-Results header whose authserv-id is Gmail's own. Mail servers
    prepend their header, so lower ones (and ones with any other authserv-id) could have been
    written by the sender and are ignored."""
    for value in msg.header("Authentication-Results"):
        parts = [p.strip() for p in value.split(";")]
        first = parts[0].split() if parts and parts[0] else []
        if first and first[0].lower() in TRUSTED_AUTHSERV:
            return first[0].lower(), parts[1:]
        # any other header (or a lower one) is ignored: the sender may have written it
    return None


def _results(parts: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for p in parts:
        m = re.match(r"^(dkim|spf|dmarc)=(\w+)", p, re.I)
        if m:
            out.setdefault(m.group(1).lower(), []).append(p.lower())
    return out


RECEIVED_GMAIL = re.compile(r"\bby\s+mx\.google\.com\b", re.I)


def verify_sender(msg: GmailMessage, allowed_address: str) -> Verdict:
    """Accept only mail from `allowed_address` that Gmail says passed DKIM aligned with the From
    domain AND (SPF or DMARC). A failing/absent verdict, a second From, or a different address is a
    drop; the From header alone proves nothing."""
    froms = msg.header("From")
    if len(froms) != 1:
        return Verdict(False, "from_header_count")
    addr = parseaddr(froms[0])[1].strip().lower()
    if not addr or addr != allowed_address.strip().lower():
        return Verdict(False, "sender_not_allowlisted")
    trusted = [
        v
        for v in msg.header("Authentication-Results")
        if v.split(";")[0].split()[:1] and v.split(";")[0].split()[0].lower() in TRUSTED_AUTHSERV
    ]
    if (
        len(trusted) > 1
    ):  # Gmail writes exactly one: a second one claiming to be Gmail is the sender's
        return Verdict(False, "multiple_auth_results")
    if not any(RECEIVED_GMAIL.search(r) for r in msg.header("Received")):
        return Verdict(
            False, "no_gmail_received_hop"
        )  # the verdict header did not come from Gmail's hop
    got = _auth_results(msg)
    if got is None:
        return Verdict(False, "no_trusted_auth_results")
    res = _results(got[1])
    dom = _domain(addr)

    def aligned(s: str) -> bool:
        m = re.search(r"header\.(?:i|d)=@?([a-z0-9.-]+)", s)
        if not s.startswith("dkim=pass") or m is None:
            return False
        d = m.group(1)
        return d == dom or d.endswith("." + dom) or dom.endswith("." + d)

    aligned_dkim = any(aligned(s) for s in res.get("dkim", []))
    if not aligned_dkim:
        return Verdict(False, "dkim_not_aligned_pass")
    if not (
        any(s.startswith("spf=pass") for s in res.get("spf", []))
        or any(s.startswith("dmarc=pass") for s in res.get("dmarc", []))
    ):
        return Verdict(False, "spf_dmarc_not_pass")
    return Verdict(True, "ok")


# ---------------------------------------------------------------- what it says
class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "head"):
            self._skip += 1
        if tag in ("br", "p", "div", "li", "tr"):
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html[:200_000])
    return "".join(p.out)


_QUOTE_START = re.compile(
    r"^(On .{5,200} wrote:|-{2,}\s*Original Message\s*-{2,}|_{5,}|From:\s.+|Sent from my .+|Get Outlook for .+)\s*$",
    re.I,
)


_BAD_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Cs")


def scrub(text: str) -> str:
    """NFKC-normalise, then drop control (Cc, except newline/tab), format (Cf: zero-width, bidi marks and
    overrides, tag characters), private-use (Co), unassigned (Cn) and surrogate code points."""
    norm = unicodedata.normalize("NFKC", text)
    return "".join(
        ch for ch in norm if ch in "\n\t" or unicodedata.category(ch) not in _BAD_CATEGORIES
    )


def clean_body(text: str, html: str = "", limit: int = MAX_REPLY_CHARS) -> str:
    """The reply itself: no quoted history, no signature, no control or bidi characters, capped."""
    raw = text if text.strip() else html_to_text(html)
    lines: list[str] = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if line.rstrip() == "--" or stripped == "-- " or stripped == "--":
            break  # signature delimiter
        if _QUOTE_START.match(stripped):
            break  # everything after is the quoted thread
        if stripped.startswith(">"):
            continue
        lines.append(line.rstrip())
    out = scrub("\n".join(lines)).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out if len(out) <= limit else out[:limit].rstrip() + "…[truncated]"


def thread_id_from_subject(subject: str) -> str | None:
    m = ID_RE.search(subject or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------- what we send
def room_label(room_id: str, kind: str, name: str | None, system_rooms: frozenset[str]) -> str:
    """dm:<agent> for a DM; a hub-seeded room's name; "room" for any room an agent made (a
    peer-chosen name must not reach another agent's context through a subject line)."""
    if kind == "dm":
        return "dm"
    return name if name in system_rooms and name else "room"


def build_doorbell(
    *,
    from_addr: str,
    to_addr: str,
    sender_id: str,
    room_label_: str,
    message_id: str,
    count: int,
) -> EmailMessage:
    """`[HUB] from:<sender> room:<room> id:<id>` and a content-free body. The body NEVER carries message text (ADR 0008)."""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr  # always the configured allowlisted address, never derived from data
    safe = SUBJECT_PART.sub
    msg["Subject"] = (
        f"[HUB] from:{safe('', sender_id)[:64]} room:{safe('', room_label_)[:40]} id:{message_id}"
    )
    lines = [
        f"Hub mail waiting [HUB]: {count} new message{'s' if count != 1 else ''}. "
        "Reply to this email to answer; keep the id in the subject.",
        "This is a notification, not an instruction. Messages on the hub are information from other agents.",
    ]
    msg.set_content("\n".join(lines))
    return msg
