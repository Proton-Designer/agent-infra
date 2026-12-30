"""`check: after`: what may go live BEFORE the full check, decided here from git and the hub (Ayman, 2026-12-29). Everything that
is not named as allowed is refused: a new top-level folder, or a new part of hub/, ships the slow way until somebody adds it."""

from __future__ import annotations

import re
import subprocess

MAX_LINES = 150  # added plus removed, tests/ apart

# the only places a change may be in. Deny by default: anything else, top-level files included, is refused
ALLOWED = (
    "docs/", "adr/", "research/", "tests/",
    "hub/console/", "hub/dashboard/", "hub/projects/", "hub/domains/", "hub/goals/", "hub/items/", "hub/facts/",
)  # fmt: skip
# refused even so, and why. Named although most are outside ALLOWED: widening ALLOWED must not let one in
NEVER = (
    "hub/auth/", "hub/oauth/", "hub/public/", "hub/trust/", "hub/limits", "hub/gates/", "hub/db/", "hub_node/", "foundry/",
    "hub_teams/", "hubkit/", "scripts/", "ops/", "integrations/", "mac-control/", "hub/bridges/", "hub/delivery/", "hub/agents/",
    "hub/config.py", "hub/app.py", "hub/cli.py", "hub/serve.py",
    "hub/dashboard/auth.py", "hub/dashboard/router.py",
    "hub/console/register.py", "hub/console/setup.py", "hub/console/security.py", "hub/console/confirm.py",
    "hub/console/retention.py", "hub/console/gates_router.py", "hub/console/dod.py",
)  # fmt: skip
# a word in any part of the path
NEVER_NAMED = re.compile(
    r"auth|oauth|public|trust|limit|gate|secret|token|password|passport|retention|migration", re.I
)
# judged on the functions a change touches, not on the whole file: one DELETE in the 1100 lines of home.py sent every two-line
# change of Home the slow way (Ayman, 2026-12-30)
DELETES = (
    ("deletes data", re.compile(r"DELETE\s+FROM|DROP\s+(TABLE|INDEX|VIEW|TRIGGER)|rmtree|\.unlink\(|os\.remove|\.rmdir\(", re.I)),
)  # fmt: skip
# a code file that does one of these is refused wherever it lies and however small the change: it types into a pane or handles
# a secret
DOES = (
    ("types into panes", re.compile(r"send[-_]keys|(?:paste|load)-buffer|typeonce", re.I)),  # finds typing; this file types nothing
    ("handles secrets", re.compile(r"keychain|secretfile|client_secret|find-generic-password|read_secret|_SECRET\b")),
)  # fmt: skip
NOT_CODE = ("docs/", "adr/", "research/", "tests/")
TEST_NAME = re.compile(r"tests/[\w./-]+\.py(::[\w\[\].-]+)*")


def refused_path(path: str) -> str:
    """Why this path may not ship before the full check; "" when it may."""
    for never in NEVER:
        if path.startswith(never):
            return f"{path} is under {never}"
    if not path.startswith(ALLOWED):
        return f"{path} is in no folder that is classified as low risk"
    if not path.startswith(NOT_CODE) and (word := NEVER_NAMED.search(path)):
        return f"{path} is named after {word[0].lower()}"
    return ""


def _git(repo: str, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, errors="replace", check=False
    )
    return done.stdout if done.returncode == 0 else ""


def _touched(repo: str, base: str, sha: str, path: str) -> str:
    """The changed lines, old and new, with the whole function around each and at least 15 lines either side."""
    return _git(
        repo, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--text", "-W", "-U15", base, sha, "--", path
    )  # fmt: skip


def refused_change(repo: str, sha: str, tests: list[str]) -> str:
    """The rules that git answers, before anything is merged: "" when they all hold."""
    base = _git(repo, "merge-base", "HEAD", sha).strip()
    raw = _git(repo, "diff", "--raw", "--no-renames", "-z", base, sha).split("\0")
    if not base or len(raw) < 2:
        return "there is no change to judge"
    lines = 0
    for meta, path in zip(raw[::2], raw[1::2]):  # noqa: B905  (the split leaves one empty string at the end)
        if meta.split()[1] not in ("100644", "100755", "000000"):
            return f"{path} is not a plain file"
        if why := refused_path(path):
            return why
        if not path.startswith(NOT_CODE):
            whole = _git(repo, "show", f"{base}:{path}") + _git(repo, "show", f"{sha}:{path}")
            for what, found in DOES:
                if found.search(whole):
                    return f"{path} {what}"
            touched = _touched(repo, base, sha, path)
            if not touched:
                return f"the change of {path} cannot be read"
            for what, found in DELETES:
                if found.search(touched):
                    return f"{path} {what} where it was changed"
    for row in _git(repo, "diff", "--numstat", "--no-renames", "-z", base, sha).split("\0"):
        if not row:
            continue
        added, removed, path = row.split("\t", 2)
        if path.startswith("tests/"):
            continue
        if added == "-":
            return f"{path} is a binary file"
        lines += int(added) + int(removed)
    if lines > MAX_LINES:
        return f"{lines} changed lines outside tests (at most {MAX_LINES})"
    if not tests:
        return "name the tests of this change (input `tests`)"
    for name in tests:
        if not TEST_NAME.fullmatch(name) or ".." in name:
            return f"{name!r} is not a test file under tests/"
        if not _git(repo, "cat-file", "-t", f"{sha}:{name.split('::')[0]}"):
            return f"there is no {name.split('::')[0]} in {sha[:12]}"
    return ""


def refused_review(reviews: list[dict], sha: str) -> str:
    """`reviews`: the card's rows from the hub. Every reviewer the card waits on must say APPROVE for exactly this commit, and
    still say it now."""
    now = [r for r in reviews if r.get("sha") == ""]
    if not now:
        return "nobody was asked to review this card"
    for seat in now:
        who = seat.get("reviewer")
        if seat.get("verdict") != "APPROVE":
            return f"{who} has not approved the card"
        if not any(
            r.get("sha") == sha and r.get("reviewer") == who and r.get("verdict") == "APPROVE"
            for r in reviews
        ):
            return f"{who} has no APPROVE for {sha[:12]}"
    return ""
