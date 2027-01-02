"""Claude Code dialogs seen when a member (re)starts (checked on 2.1.332).

NOTHING THAT GRANTS A PERMISSION IS ANSWERED BY READING THE SCREEN. Folder trust and the bypass-permissions acceptance are set in
config before the launch (hub_teams.trust, the member's settings.json); a new-MCP-server prompt or any other prompt is left on screen
and the supervisor says so after 2 minutes. Only two kinds are answered, and only when the dialog's own structure is what ends the
pane (title, its exact option lines, its key hint as the LAST line: the same words quoted in a transcript sit above the input box):
  * the resume prompts for an old, large session: always the SAME conversation in full, never a summary or a new one
  * the development-channels warning for exactly `server:hub`, the channel this launcher itself puts on the command line (Claude Code
    has no setting that records this acceptance)
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable

# auto mode's footer loses "(shift+tab to cycle)" while a shell of the session runs ("· 1 shell · ↓ to manage"), so its own start is
# listed too, with its mark, which words in a conversation do not carry
MODE_FOOTERS = (
    "bypass permissions on",
    "accept edits on",
    "shift+tab to cycle",
    "? for shortcuts",
    "⏵⏵ auto mode on",
)
# any case: Claude Code 2.1.358 writes some hints in lower case
KEY_HINT = re.compile(
    r"^(?!esc to interrupt)(Enter to [a-z]+|Esc to [a-z ]+|Space to select)\b", re.I
)
CHOOSE_HINT = re.compile(
    r"^(Enter to confirm|Esc to (cancel|dismiss|resume))( · Esc to \w+)?$", re.I
)
SUMMARY, FULL, NEVER = (
    "Resume from summary (instant, recommended)",
    "Resume full session as-is",
    "Don't ask again",
)
LOOK_BACK = 12  # lines above the options in which the dialog's title must be
KIND_LOOK_BACK = 30  # lines above the key hint that say what kind of dialog it is
QUESTION_ROWS = (
    "Chat about this",
    "Type something",
    "Submit answers",
)  # AskUserQuestion's own rows
ASKS_PERMISSION = re.compile(r"(Do you want to|Allow) .*\?$")
OPTION_YES = re.compile(r"(❯\s*)?1\.\s+Yes\b")
# the titles of permission boxes: only one of THESE is ever repeated in a message, never a command or a path from the screen
PERMISSION_TITLES = (
    "Bash command", "Edit file", "Create file", "Write file", "Overwrite file", "Read file", "Fetch", "Web Search", "Tool use",
    "Read outside the working directories",
)  # fmt: skip


def _lines(pane: str) -> list[str]:
    return [s for ln in pane.splitlines() if (s := ln.strip().strip("│").strip())]


def _menu(pane: str, options: tuple[str, ...]) -> tuple[int, list[str]] | None:
    """(selected index, the lines above) when the pane ENDS in a menu of exactly these options followed by its key hint."""
    lines = _lines(pane)
    if len(lines) < len(options) + 1 or not CHOOSE_HINT.match(lines[-1]):
        return None
    block = lines[-1 - len(options) : -1]
    selected = []
    for i, (line, want) in enumerate(zip(block, options, strict=True)):
        m = re.fullmatch(rf"(?P<cur>❯\s*)?(\d+\.\s+)?{re.escape(want)}(\s{{2,}}.*)?", line)
        if not m:
            return None
        if m["cur"]:
            selected.append(i)
    if len(selected) != 1:
        return None
    return selected[0], lines[: -1 - len(options)][-LOOK_BACK:]


def _which(pane: str) -> tuple[str, int, int] | None:
    """(kind, selected, wanted) for the dialogs that may be answered."""
    got = _menu(pane, (SUMMARY, FULL, NEVER))
    if got and any(re.fullmatch(r"This session is .+ old and .+ tokens\.", x) for x in got[1]):
        return "resume", got[0], 1
    got = _menu(pane, ("Resume", "Start a new conversation"))
    if got and any(x.startswith("This conversation has been inactive for ") for x in got[1]):
        return "resume", got[0], 0
    got = _menu(pane, ("I am using this for local development", "Exit"))
    if (
        got
        and "WARNING: Loading development channels" in got[1]
        and "Channels: server:hub" in got[1]
    ):
        return "channels", got[0], 0
    return None


def answer_once(
    pane: str, key: Callable[[str], None], sleep: Callable[[float], None] = time.sleep
) -> str:
    """Return the dialog kind answered ("resume", "channels") or "" (nothing is pressed)."""
    found = _which(pane)
    if not found:
        return ""
    kind, selected, wanted = found
    for _ in range(abs(wanted - selected)):
        key("Down" if wanted > selected else "Up")
        sleep(0.3)
    key("Enter")
    return kind


# TEAM-WAKE-FROM-START: screens on which a member looks alive (an empty prompt) and cannot hear. Only a whole result line of Claude
# Code's own (glyph ⎿ ⏺ or ∷), with nothing said or typed after it, counts: quoted prose and a login already redone do not.
BLOCKED_SCREENS = (
    (
        "login",
        re.compile(  # any leading glyph; the line must be the error itself and end in the instruction
            r"^[^\w\s❯\"'`]+\s*(Login |Not logged in|Invalid API key|API Error|Please run /login).*?/login\.?$"
        ),
    ),
    (
        "account",
        re.compile(
            r"^([⎿⏺∷]\s*)?(Error: )?(This )?[Ss]ession belongs to (another|a different) account\.?$"
        ),
    ),
)


def blocked_screen(pane: str) -> tuple[str, str]:
    """(kind, the screen's own line) when the pane's LAST thing above the input box needs a login or another account; else
    ("", ""). Only a later prompt (❯) ends it: what the screen cannot tell is decided by the transcript (identity.login_live)."""
    lines = _lines(pane)
    box = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("❯")), len(lines))
    for line in reversed(lines[:box][-10:]):
        for kind, pattern in BLOCKED_SCREENS:
            if pattern.search(line):
                return kind, line[:160]
        if line.startswith(
            "❯"
        ):  # something was asked after it: over. NOT at a ⏺ line: Claude Code prints its own
            break  # notices under the error with the same glyph (the transcript decides for a team member)
    return "", ""


def showing_dialog(pane: str) -> bool:
    """Something is waiting for a keypress: a dialog's key hint ends the pane, with no input box mode line."""
    tail = _lines(pane)[-3:]
    return not any(f in x for x in tail for f in MODE_FOOTERS) and any(
        KEY_HINT.match(x) for x in tail
    )


def dialog_kind(pane: str) -> tuple[str, str]:
    """(kind, tool) of the dialog that ends the pane: "question" (Claude asked its person something), "permission" (a tool waits for
    Allow or Deny; tool = the box's title, when it is a known one), "trust" (the folder question) or "other". Said, never answered:
    nothing is pressed because of this. "" when no dialog shows."""
    if not showing_dialog(pane):
        return "", ""
    lines = _lines(pane)[-KIND_LOOK_BACK:]
    hint = next(x for x in reversed(lines[-3:]) if KEY_HINT.match(x))
    if hint.lower().startswith("enter to select"):
        if any(row in x for x in lines for row in QUESTION_ROWS):
            return "question", ""
    elif any(x.endswith("Yes, I trust this folder") for x in lines[-4:]):
        return "trust", ""
    elif any(ASKS_PERMISSION.match(x) for x in lines) and any(OPTION_YES.match(x) for x in lines):
        return "permission", next((x for x in reversed(lines) if x in PERMISSION_TITLES), "")
    return "other", ""


_BORDER = re.compile(r"[─━╭╮┌┐═]{10,}.*")
_MARKS = re.compile(r"[❯☐☒☑✔✓◯◉●○]|\[[ x✔✓]?\]")


def fingerprint(pane: str) -> str:
    """Which dialog this is: the same for the same question wherever the cursor or a tick stands, another for another one. What it
    says is hashed, never kept. It starts at the border above its first option; without one, a few lines above that."""
    lines = _lines(pane)[-KIND_LOOK_BACK:]
    first = next(
        (i for i in range(len(lines) - 1, -1, -1) if re.match(r"(❯\s*)?1\.\s", lines[i])),
        len(lines),
    )
    top = next(
        (i + 1 for i in range(first - 1, -1, -1) if _BORDER.match(lines[i])),
        max(first - LOOK_BACK, 0),
    )
    said = [" ".join(_MARKS.sub(" ", x).split()) for x in lines[top:] if not _BORDER.match(x)]
    return hashlib.sha256("\n".join(x for x in said if x).encode()).hexdigest()[:12]


def at_prompt(pane: str) -> bool:
    """The main input is showing: the prompt glyph and the mode footer under it, and no dialog."""
    tail = _lines(pane)[-8:]
    return (
        any(f in x for x in tail[-4:] for f in MODE_FOOTERS)
        and any(x.startswith("❯") for x in tail)
        and not showing_dialog(pane)
    )


def empty_prompt(pane: str) -> bool:
    """The input box is showing with NOTHING in it: a bare prompt glyph, closed by the box's lower border or the mode footer on
    the very next line, and no dialog. Anything typed there (by a person, or a second line of it) makes this False."""
    if not at_prompt(pane):
        return False
    lines = _lines(pane)
    for i in range(len(lines) - 1, max(len(lines) - 8, 0) - 1, -1):
        if lines[i].startswith("❯"):
            below = lines[i + 1].strip() if i + 1 < len(lines) else ""
            return lines[i].strip() == "❯" and (
                below.startswith("─") or any(f in below for f in MODE_FOOTERS)
            )
    return False


GONE_S = 15.0  # longer than the launch script's own shell takes before it becomes claude


def settle(
    get_pane: Callable[[], str],
    key: Callable[[str], None],
    clock=time.monotonic,
    sleep=time.sleep,
    timeout: float = 90.0,
    poll: float = 1.5,
    on_dialog: Callable[[str], None] | None = None,
    gone: Callable[[], bool] | None = None,
) -> bool:
    """Wait until the main prompt shows twice in a row, answering what `answer_once` may. False on timeout (a prompt nobody may
    answer stays up), and as soon as the member has been `gone` for GONE_S: the supervisor does nothing else while it waits here,
    and a member that died while starting will never show a prompt."""
    end, clean, down = clock() + timeout, 0, None
    while clock() < end:
        if gone and gone():
            down = clock() if down is None else down
            if clock() - down >= GONE_S:
                return False
        else:
            down = None
        p = get_pane()
        kind = answer_once(p, key, sleep)
        if kind:
            clean = 0
            if on_dialog:
                on_dialog(kind)
        else:
            clean = clean + 1 if at_prompt(p) else 0
            if clean >= 2:
                return True
        sleep(poll)
    return False
