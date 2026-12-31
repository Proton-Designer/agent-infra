"""TAILKEY-WARN: a Tailscale node key has an end date. When it is reached, the private address, the public connector door and remote
shell of this machine stop together, with no word before. So the host says it 30, 14 and 3 days before, and once when it is over.

Only `Self.KeyExpiry` of `tailscale status --json` is read. Nothing is changed: renewing it, or switching expiry off, is Ayman's."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

STEPS = (30, 14, 3)  # days before the key ends
SOCKET = Path("~/Library/Application Support/agent-infra/tailscale/tailscaled.sock")
BINARY = "/opt/homebrew/bin/tailscale"  # the supervisor's PATH under launchd does not have it


def read(sock: Path | None = None, binary: str = BINARY, run: Callable[..., Any] = subprocess.run) -> datetime | None:  # fmt: skip
    """When this machine's key ends; None when it never does or it cannot be told (then nothing is said)."""
    sock = sock or SOCKET.expanduser()
    if not sock.exists():
        return None  # no Tailscale of ours here
    try:
        done = run([binary, f"--socket={sock}", "status", "--json"], capture_output=True, text=True, timeout=20, check=False)  # fmt: skip
        ends = json.loads(done.stdout)["Self"].get("KeyExpiry")
        at = datetime.fromisoformat(ends.replace("Z", "+00:00")) if ends else None
        return at if at and at.tzinfo else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return None


def text(host: str, ends: datetime, over: bool) -> str:
    day = f"{ends.astimezone():%-d %b %Y}"
    fix = (
        "In login.tailscale.com > Machines, open this machine's menu and choose Disable key expiry"
        " (or sign this machine in to Tailscale again, which keeps expiry on)."
    )
    if over:
        return (
            f"The Tailscale key of {host} has ended ({day}): remote access to it has stopped. {fix}"
        )
    return f"The Tailscale key of {host} ends on {day}: remote access to it stops then. {fix}"


def check(
    record: Path,
    host: str,
    now: datetime,
    send: Callable[[str, dict[str, Any]], None],
    read: Callable[[], datetime | None] = read,
) -> bool:
    """One look; True when something was said. A send that fails leaves the record, so it is said at the next look."""
    ends = read()
    if ends is None:
        return False
    days = (ends - now) / timedelta(days=1)
    step = 0 if days <= 0 else min((s for s in STEPS if days <= s), default=None)
    if step is None:
        return False
    try:
        was = json.loads(record.read_text())
        said = int(was["said"]) if was["ends"] == ends.isoformat() else None
    except (OSError, ValueError, KeyError, TypeError):
        said = None
    if said is not None and step >= said:
        return False
    send(text(host, ends, step == 0), {"kind": "tailscale_key", "host": host})
    record.write_text(json.dumps({"ends": ends.isoformat(), "said": step}))
    return True
