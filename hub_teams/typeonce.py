"""TYPE-ONCE: the one way anything types into a tmux pane. A person may be typing in that box, so: look at it (it must be
empty, no dialog), then ONE tmux command that checks nobody has pressed a key since before the look, pastes and presses Enter.
tmux stamps `session_activity` at every key from a client, before the pane sees it, and runs one command list without serving
clients in between, so his keys either refuse the send or land after it. Nothing of ours is ever left in his box.

Not covered: a dialog that opens by itself between the look and the paste (milliseconds; so a busy pane is not typed into),
and keys sent by another program (`send-keys` is not stamped).

Used by the supervisor and librarian (hub_teams.tmuxio), hub-node, and the shell scripts:
    python3 hub_teams/typeonce.py --target team:window [--wait S] [--allow-busy] -- "text"      (exit 0 sent, 3 not sent)
Standard library only: the scripts run it with the system python3."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

if __package__ in (None, ""):  # run as a script
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub_teams import dialogs, identity, policies, screen  # noqa: E402

QUIET_S = 2  # no key from him for this long before the look (tmux stamps whole seconds)
SENT = "sent"
RETRY_S = 3.0
TARGET = re.compile(r"[%=A-Za-z0-9_:.-]{1,130}")


def capture_argv(tmux: str, target: str, server: Sequence[str] = ()) -> list[str]:
    """`server`: the options that name one tmux server (`-S path` or `-L name`); none = the default one."""
    return [tmux, *server, "capture-pane", "-e", "-p", "-t", target, "-S", "-40"]


def why_not(styled: str, *, login_live: bool | None = None, allow_busy: bool = False) -> str:
    """Why this screen (captured with -e) must not be typed into, "" when it may. `allow_busy` is for a session typing its own
    slash command, which is mid-turn by definition: the box must still be empty and no dialog up."""
    text = identity.without_dim(styled)
    if not allow_busy:
        return screen.blocker(text, login_live)
    if policies.pane_compacting(text):
        return "compacting"
    if dialogs.showing_dialog(text):
        return "dialog"
    return "" if dialogs.empty_prompt(text) else "input_not_empty"


def send_argv(
    tmux: str, target: str, text: str, looked_at: float, server: Sequence[str] = ()
) -> list[str]:
    """One tmux invocation: load the text, then paste it and press Enter only if no key arrived since before the look. It prints
    SENT when it did. `target` is validated, so it can be quoted inside the command string."""
    if not TARGET.fullmatch(target):
        raise ValueError("bad tmux target")
    buf = f"hubtype-{uuid.uuid4().hex[:12]}"
    if text.endswith(";"):  # tmux reads a trailing ; in an argument as its command separator
        text = text[:-1] + "\\;"
    cutoff = str(int(looked_at) - QUIET_S)
    untouched = "#{&&:#{e|<:#{session_activity}," + cutoff + "},#{==:#{pane_in_mode},0}}"
    then = (
        f"paste-buffer -p -d -b {buf} -t '{target}' ; send-keys -t '{target}' Enter ; "
        f"display-message -p {SENT}"
    )
    other = f"delete-buffer -b {buf} ; display-message -p held"
    return [tmux, *server, "set-buffer", "-b", buf, "--", text, ";",
            "if-shell", "-F", "-t", target, untouched, then, other]  # fmt: skip


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=20)


def type_once(
    target: str,
    text: str,
    *,
    tmux: str = "tmux",
    server: Sequence[str] = (),
    login_live: bool | None = None,
    allow_busy: bool = False,
    run: Callable[[list[str]], subprocess.CompletedProcess[str]] = _run,
    clock: Callable[[], float] = time.time,
) -> str:
    """ "" when `text` was typed and submitted, else why not (nothing was typed: try again later)."""
    if not TARGET.fullmatch(target):
        raise ValueError("bad tmux target")
    looked_at = clock()  # BEFORE the look: a key during it refuses the send
    seen = run(capture_argv(tmux, target, server))
    if seen.returncode != 0:
        return "unreadable"
    if why := why_not(seen.stdout, login_live=login_live, allow_busy=allow_busy):
        return why
    did = run(send_argv(tmux, target, text, looked_at, server))
    if did.returncode != 0:
        return "tmux_failed"
    return "" if did.stdout.strip() == SENT else "person_typing"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="typeonce")
    p.add_argument("--target", required=True)
    p.add_argument("--wait", type=float, default=0.0, help="keep trying for this many seconds")
    p.add_argument("--allow-busy", action="store_true", help="own pane only")
    p.add_argument("--tmux", default="tmux")
    p.add_argument("text")
    a = p.parse_args(argv)
    end = time.monotonic() + a.wait
    while why := type_once(a.target, a.text, tmux=a.tmux, allow_busy=a.allow_busy):
        if time.monotonic() >= end:
            print(f"NOT SENT ({why}): nothing was typed", file=sys.stderr)
            return 3
        time.sleep(RETRY_S)
    print(f"SENT {a.target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
