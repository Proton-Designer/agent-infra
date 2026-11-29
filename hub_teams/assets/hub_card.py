#!/usr/bin/env python3
"""PIPELINE-TRUTH B: bind the branch you are on to a pipeline card. Standard library only; no MCP tool.

    hub-card hook               (the post-commit git hook: silent unless this branch has no card)
    hub-card new "title"        create a card for you and bind this branch to it
    hub-card bind <card id>     bind this branch to a card you have
    hub-card dispatch <assignee> "title" --spec <path> [--team <id>] [--done-when X] [--may-touch Y] [--return-format Z]
                                                                       (lead) a card for them, which wakes them; the three
                                                                       fields default to those lines of the spec file
    hub-card reassign <card id> <assignee>                             (lead, owner)

Identity is this session's own hub token (HUB_TOKEN or HUB_TOKEN_FILE); without one the hook does nothing. The hook never fails or
holds up git: a hub that is down or slow costs at most a second, and the commit is kept in a spool file (no token in it) that the next
successful call replays."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HOOK_TIMEOUT_S = 1.0
CLI_TIMEOUT_S = 10.0
SPOOL_MAX = 200
REPLAY_MAX = 3  # per commit: git waits for these
CARD_ID = re.compile(r"(?<![0-9A-Za-z])01[0-9A-HJKMNP-TV-Z]{24}(?![0-9A-Za-z])")
NO_CARD = re.compile(r"^[ \t]*card[ \t]*:[ \t]*none\b[ \t]*\(", re.I | re.M)


def state_dir() -> Path:
    return Path(os.environ.get("HUB_PIPELINE_STATE") or "~/.local/state/agent-hub").expanduser()


def token() -> str:
    if value := os.environ.get("HUB_TOKEN", "").strip():
        return value
    path = os.environ.get("HUB_TOKEN_FILE", "").strip()
    try:
        return Path(path).read_text().strip() if path else ""
    except OSError:
        return ""


def key(tok: str) -> str:
    """Whose spool entry or marker this is, without keeping the token."""
    return hashlib.sha256(tok.encode()).hexdigest()[:16]


def cards_in(message: str) -> list[str]:
    """Card ids the message is ABOUT: its subject and its `card:` lines (an id merely mentioned in the body binds nothing)."""
    lines = message.splitlines()
    meant = lines[:1] + [x for x in lines[1:] if x.strip().lower().startswith("card:")]
    return list(dict.fromkeys(CARD_ID.findall("\n".join(meant))))[:5]


def git(*args: str, stdin: str | None = None) -> str:
    try:
        out = subprocess.run(
            ["git", *args], input=stdin, capture_output=True, text=True, timeout=5, check=False,
            errors="replace",
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def here() -> dict[str, Any] | None:
    """The branch being worked on; a worktree counts as the checkout that holds the shared .git directory."""
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
    sha = git("rev-parse", "HEAD")
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if not branch or not sha or not common:
        return None
    path = Path(common)
    repo = path.parent if path.name == ".git" else path
    return {"repo": os.path.realpath(repo), "branch": branch, "sha": sha}


def post(body: dict[str, Any], tok: str, timeout: float) -> tuple[int, dict[str, Any]]:
    return call("/v1/pipeline/branch", body, tok, timeout)


def call(
    path: str, body: dict[str, Any] | None, tok: str, timeout: float
) -> tuple[int, dict[str, Any]]:
    """POST `body` (GET without one). (status, answer); status 0 = the hub could not be reached."""
    url = os.environ.get("HUB_URL", "http://127.0.0.1:8700").rstrip("/") + path
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return 400, {}  # a token never travels in the clear
    req = urllib.request.Request(
        url, None if body is None else json.dumps(body).encode(),
        {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )  # fmt: skip
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {}
    except (OSError, ValueError):
        return 0, {}


def _spooled() -> list[dict[str, Any]]:
    try:
        lines = (state_dir() / "pipeline-spool.jsonl").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _spool_write(entries: list[dict[str, Any]]) -> None:
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        path = state_dir() / "pipeline-spool.jsonl"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in entries[-SPOOL_MAX:]))
        os.replace(tmp, path)
    except OSError:
        pass


def replay(tok: str) -> None:
    """Send what this member's earlier commits left behind. Replaying the same commit twice changes nothing on the hub."""
    entries = _spooled()
    if not entries:
        return
    left, sent = [], 0
    for e in entries:
        if e.get("who") != key(tok) or sent >= REPLAY_MAX:
            left.append(e)
            continue
        sent += 1
        status, _ = post(e.get("body") or {}, tok, HOOK_TIMEOUT_S)
        if status == 0 or status >= 500:
            left.append(e)
    _spool_write(left)


def _alive(tok: str) -> None:
    """Binding works here: the Claude Code hook drops its per-turn pipeline reminder while this is fresh."""
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        (state_dir() / f"pipeline-binding-{key(tok)}").touch()
    except OSError:
        pass


def hook() -> int:
    tok = token()
    at = here() if tok else None
    if at is None or at["branch"] in ("main", "master"):
        return 0
    message = git("log", "-1", "--format=%B")
    patch = git("patch-id", "--stable", stdin=git("show", "--format=%H", "HEAD") + "\n").split()
    body = {
        **at, "op": "commit", "cards": cards_in(message), "none": bool(NO_CARD.search(message)),
        "patch_id": patch[0] if patch else "",
    }  # fmt: skip
    status, got = post(body, tok, HOOK_TIMEOUT_S)
    if status == 0 or status >= 500:
        _spool_write([*_spooled(), {"who": key(tok), "body": body}])
        return 0
    if status == 200:
        _alive(tok)
        replay(tok)
        if line := str(got.get("line") or ""):
            print(line, file=sys.stderr)
    return 0


def command(op: str, arg: str) -> int:
    tok, at = token(), here()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    if at is None:
        print("hub-card: not on a branch of a git repository", file=sys.stderr)
        return 1
    body = {**at, "op": op, ("title" if op == "new" else "task_id"): arg}
    status, got = post(body, tok, CLI_TIMEOUT_S)
    if status == 200:
        print(got.get("line") or got.get("task_id") or "ok")
        return 0
    why = got.get("detail") or got.get("message") or ("hub unreachable" if status == 0 else status)
    print(f"hub-card: {why}", file=sys.stderr)
    return 1


def check(message_file: str) -> int:
    """The commit-msg hook: 3 = the hub says stop (and why); anything else lets git go on, also when the hub is unreachable."""
    tok = token()
    at = here() if tok else None
    if at is None:
        return 0
    try:
        message = "\n".join(
            x
            for x in Path(message_file).read_text(errors="replace").splitlines()
            if not x.startswith("#")
        )
    except OSError:
        return 0
    merged: list[str] = []
    if git("rev-parse", "--verify", "--quiet", "MERGE_HEAD"):
        if at["branch"] not in ("main", "master"):
            return 0  # main merged INTO a branch is not a merge to main
        merged = git("rev-list", "--max-count=50", "HEAD..MERGE_HEAD").split()
    elif at["branch"] in ("main", "master"):
        return 0
    body = {
        "point": "merge" if merged else "commit", "repo": at["repo"], "branch": at["branch"],
        "cards": cards_in(message), "none": bool(NO_CARD.search(message)), "merged": merged,
    }  # fmt: skip
    status, got = call("/v1/pipeline/check", body, tok, HOOK_TIMEOUT_S)
    if status != 200:
        return 0
    if line := str(got.get("line") or ""):
        print(line, file=sys.stderr)
    return 3 if got.get("block") else 0


def _failed(status: int, got: dict[str, Any]) -> int:
    why = got.get("detail") or got.get("message") or ("hub unreachable" if status == 0 else status)
    print(f"hub-card: {why}", file=sys.stderr)
    return 1


# what a send must say (hub/gates/directive_fields.py): lines of the card's details
FIELDS = ("done_when", "may_touch", "return_format")


def spec_fields(spec: str, given: dict[str, str]) -> dict[str, str]:
    """The three fields: as given on the command line, else that line of the spec file. Nothing is made up."""
    try:
        text = Path(spec).expanduser().read_text(errors="replace")[:200_000]
    except OSError:
        text = ""
    out = {}
    for name in FIELDS:
        found = re.search(rf"^[ \t]*[-*]?[ \t]*{name}[ \t]*:[ \t]*(\S.*)$", text, re.M | re.I)
        if value := " ".join((given.get(name) or (found[1] if found else "")).split())[:500]:
            out[name] = value
    return out


def dispatch(
    assignee: str, title: str, spec: str, team: str = "", given: dict[str, str] | None = None
) -> int:
    """A task given to a member IS a card: the hub wakes them with it; its details are where the spec is."""
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    if not team:
        status, got = call("/v1/agents/me/pipeline-brief", None, tok, CLI_TIMEOUT_S)
        if status != 200:
            return _failed(status, got)
        teams = [t["team"] for t in got.get("teams", [])]
        if len(teams) != 1:
            print(
                f"hub-card: say which team with --team ({', '.join(teams) or 'you are in none'})",
                file=sys.stderr,
            )
            return 1
        team = teams[0]
    if not Path(spec).expanduser().is_file():
        print(f"hub-card: warning: no file at {spec} here", file=sys.stderr)
    fields = spec_fields(spec, given or {})
    if lacking := [n for n in FIELDS if n not in fields]:
        print(
            f"hub-card: no {', '.join(lacking)} (add `{lacking[0]}: ...` lines to the spec, or --{lacking[0].replace('_', '-')}): "
            "the directive check may refuse this",
            file=sys.stderr,
        )
    details = "\n".join([f"Spec: {spec}", *(f"{k}: {v}" for k, v in fields.items())])
    body = {"title": title, "details": details, "assignee": assignee}
    status, got = call(f"/v1/teams/{urllib.parse.quote(team)}/tasks", body, tok, CLI_TIMEOUT_S)
    if status not in (200, 201):
        return _failed(status, got)
    print(got.get("id", "ok"))
    if warning := got.get("warning"):
        print(f"hub-card: {warning}", file=sys.stderr)
    return 0


def reassign(card: str, assignee: str) -> int:
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    status, got = call(
        f"/v1/tasks/{urllib.parse.quote(card)}/reassign", {"assignee": assignee}, tok, CLI_TIMEOUT_S
    )
    if status != 200:
        return _failed(status, got)
    print("ok")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "check":
        try:
            return check(argv[1])
        except Exception:  # noqa: BLE001  a hook never gets in git's way by failing
            return 0
    if argv == ["hook"]:
        try:
            return hook()
        except Exception:  # noqa: BLE001  a hook never gets in git's way
            return 0
    if len(argv) == 2 and argv[0] in ("new", "bind"):
        return command(argv[0], argv[1])
    if len(argv) >= 5 and argv[0] == "dispatch" and len(argv) % 2 == 1:
        flags = dict(zip(argv[3::2], argv[4::2], strict=True))
        known = {"--spec", "--team", *("--" + n.replace("_", "-") for n in FIELDS)}
        if "--spec" in flags and set(flags) <= known:
            given = {n: flags.get("--" + n.replace("_", "-"), "") for n in FIELDS}
            return dispatch(argv[1], argv[2], flags["--spec"], flags.get("--team", ""), given)
    if len(argv) == 3 and argv[0] == "reassign":
        return reassign(argv[1], argv[2])
    print(
        'usage: hub-card new "title" | bind <card id> | dispatch <assignee> "title" --spec <path> [--team <id>] [--done-when X] [--may-touch Y] [--return-format Z] | reassign <card id> <assignee>',
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
