#!/usr/bin/env python3
"""PIPELINE-TRUTH B: bind the branch you are on to a pipeline card. Standard library only; no MCP tool.

    hub-card hook               (the post-commit git hook: silent unless this branch has no card)
    hub-card new "title"        create a card for you and bind this branch to it
    hub-card bind <card id>     bind this branch to a card you have
    hub-card dispatch <assignee> "title" --spec <path> [--team <id>] [--done-when X] [--may-touch Y] [--return-format Z] [--kind report]
                                                                       (lead) a card for them, which wakes them; the three
                                                                       fields default to those lines of the spec file
    hub-card reassign <card id> <assignee>                             (lead, owner)
    hub-card another-model <card id>                                   (owner only; a lead is refused) a card the model refused goes
                                                                       to another model; the answer is a file on the card, not checked
    hub-card parent <card id> <parent card id>|none                    (lead, owner) one step of a larger job; the parent's stage
                                                                       then follows its children. dispatch also takes --parent
    hub-card sent <member> --card <id> | --new "title" [--spec <path>] (send-to-agent.sh) a task typed into a pane is a card in
                                                                       progress; prints the id. Exit 4: the hub was not asked
    hub-card sent <member> --review <id> | --second-review <id>        they are named the card's reviewer, or a second one beside the
                                                                       first: then the card needs both verdicts
    hub-card verdict <card id> APPROVE|CHANGES <review file> [--sha X] (the card's named reviewer, owner): the commit judged
                                                                       is --sha, else the file's first @sha
    hub-card restart <member>                                          (that team's lead) start a member of yours again, in its own
                                                                       conversation, at its next idle moment; asked again: has it happened?

Identity is this session's own hub token (HUB_TOKEN or HUB_TOKEN_FILE); without one the hook does nothing. The hook never fails or
holds up git: a hub that is down or slow costs at most a second, and the commit is kept in a spool file (no token in it) that the next
successful call replays."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

HOOK_TIMEOUT_S = 1.0
CLI_TIMEOUT_S = 10.0
SPOOL_MAX = 2000  # commits; past it the oldest go (written down)
SPOOL_KEEP_S = 14 * 86400.0
REFUSED_MAX = 100
NOTES_MAX = 256 * 1024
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
    path: str, body: dict[str, Any] | None, tok: str, timeout: float, method: str | None = None
) -> tuple[int, dict[str, Any]]:
    """POST `body` (GET without one). (status, answer); status 0 = the hub could not be reached."""
    url = os.environ.get("HUB_URL", "http://127.0.0.1:8700").rstrip("/") + path
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return 400, {}  # a token never travels in the clear
    req = urllib.request.Request(
        url, None if body is None else json.dumps(body).encode(),
        {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}, method=method,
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
    except (OSError, ValueError, http.client.HTTPException):
        return 0, {}


def _note(text: str) -> str:
    """One line in the log of what went unchecked or was lost: git is never held up, and nothing goes silently."""
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}"
    path = state_dir() / "pipeline-unchecked.log"
    with contextlib.suppress(OSError):
        state_dir().mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > NOTES_MAX:
            os.replace(path, path.with_name(path.name + ".1"))  # keep one old file
        with open(path, "a") as f:
            f.write(line + "\n")
    return line


@contextlib.contextmanager
def _locked(name: str, seconds: float = 1.0) -> Iterator[None]:
    """Commits of several members of one machine share the spool: each change of it is made alone. TimeoutError when busy."""
    state_dir().mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir() / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("the spool is busy") from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


def _spooled(rewrites: bool = False) -> list[dict[str, Any]]:
    """What waits. `rewrites`: the caller writes it back, and so drops what is damaged."""
    try:
        lines = (state_dir() / "pipeline-spool.jsonl").read_text(errors="replace").split("\n")
    except FileNotFoundError:
        return []
    out = []
    for line in filter(None, lines):
        try:
            got = json.loads(line)
        except ValueError:
            got = None
        if isinstance(got, dict):
            out.append(got)
        elif rewrites:
            _note("a damaged line of the commit spool was dropped")
    return out


def _spool_write(entries: list[dict[str, Any]]) -> None:
    path = state_dir() / "pipeline-spool.jsonl"
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    now = time.time()
    # an older version wrote no time
    entries = [e if isinstance(e.get("at"), (int, float)) else {**e, "at": now} for e in entries]
    kept = [e for e in entries if now - e["at"] < SPOOL_KEEP_S][-SPOOL_MAX:]
    if len(kept) < len(entries):
        _note(f"{len(entries) - len(kept)} commit(s) never reached the hub, dropped from the spool")
    tmp.write_text("".join(json.dumps(e) + "\n" for e in kept))
    os.replace(tmp, path)


def _spool(who: str, body: dict[str, Any], status: int) -> None:
    """The hub did not take it. Refused as it is: set aside (sending it again changes nothing). Anything else: kept."""
    entry = {"at": time.time(), "who": who, "body": body}
    try:
        with _locked("pipeline-spool.lock"):
            if status not in (400, 409, 413, 422):
                _spool_write([*_spooled(rewrites=True), entry])
                return
            path = state_dir() / "pipeline-refused.jsonl"
            before = path.read_text(errors="replace").splitlines() if path.exists() else []
            lines = [*before, json.dumps({**entry, "status": status})][-REFUSED_MAX:]
            path.write_text("\n".join(lines) + "\n")
            _note(f"commit {str(body.get('sha'))[:12]} refused by the hub ({status}), set aside")
    except (OSError, ValueError, TypeError) as e:
        _note(f"commit {str(body.get('sha'))[:12]} is not recorded ({type(e).__name__})")


def replay(tok: str) -> None:
    """Send what this member's earlier commits left behind. Replaying the same commit twice changes nothing on the hub. An entry
    leaves the spool only after the hub's answer."""
    try:
        with _locked("pipeline-replay.lock", 0.0):  # one at a time: git waits for these
            mine = [e for e in _spooled() if e.get("who") == key(tok)][:REPLAY_MAX]
            gone = []
            for e in mine:
                body = e.get("body") or {}
                status, _ = post(body, tok, HOOK_TIMEOUT_S)
                if status == 200:
                    gone.append(e)
                elif status in (400, 409, 413, 422):
                    _spool(key(tok), body, status)
                    gone.append(e)
                else:
                    break
            if gone:
                with _locked("pipeline-spool.lock"):
                    _spool_write([e for e in _spooled(rewrites=True) if e not in gone])
    except (OSError, ValueError, TypeError) as e:
        if not isinstance(e, TimeoutError):  # busy: the next commit does it
            _note(f"the commit spool could not be sent ({type(e).__name__})")


def hook() -> int:
    tok = token()
    at = here() if tok else None
    if at is None:
        return 0
    message = git("log", "-1", "--format=%B")  # on main the hub only notes who made the commit
    patch = git("patch-id", "--stable", stdin=git("show", "--format=%H", "HEAD") + "\n").split()
    body = {
        **at, "op": "commit", "cards": cards_in(message), "none": bool(NO_CARD.search(message)),
        "patch_id": patch[0] if patch else "",
    }  # fmt: skip
    status, got = post(body, tok, HOOK_TIMEOUT_S)
    if status != 200:
        _spool(key(tok), body, status)
    else:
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


def _unchecked(repo: str, head: str, why: str) -> None:
    """Fail open, and say so: git is never held up by a hub that is down or will not answer, and what went unchecked is
    written down."""
    line = _note(f"merge not checked ({why}): {repo} {head[:12]}")
    print(f"pipeline: {line}", file=sys.stderr)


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
    branches: list[str] = []
    if git("rev-parse", "--verify", "--quiet", "MERGE_HEAD"):
        if at["branch"] not in ("main", "master"):
            return 0  # main merged INTO a branch is not a merge to main
        merged = git("rev-list", "--max-count=50", "HEAD..MERGE_HEAD").split()
        # the branch being merged, by name: a rebased one has ids the hub has not seen
        named = git(
            "for-each-ref", "--points-at", "MERGE_HEAD", "--format=%(refname:short)", "refs/heads"
        )
        branches = [b for b in named.splitlines() if b not in ("main", "master")][:10]
    elif at["branch"] in ("main", "master"):
        return 0
    body = {
        "point": "merge" if merged else "commit", "repo": at["repo"], "branch": at["branch"],
        "cards": cards_in(message), "none": bool(NO_CARD.search(message)), "merged": merged,
        **({"branches": branches} if branches else {}),
    }  # fmt: skip
    status, got = call("/v1/pipeline/check", body, tok, HOOK_TIMEOUT_S)
    if status == 400 or status == 422:  # a hub older than this file knows no `branches`
        status, got = call(
            "/v1/pipeline/check",
            {k: v for k, v in body.items() if k != "branches"},
            tok,
            HOOK_TIMEOUT_S,
        )
    if status != 200:
        if merged and status != 404:  # 404: the hub has the check switched off
            why = "hub unreachable" if status == 0 or status >= 500 else f"hub answered {status}"
            _unchecked(at["repo"], merged[0], why)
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


# NIGHT-17: the fields are read as people write them: any case; a space, `_` or `-` between the words; "-", "#" or "**" in front; a
# heading with the text below it; two on one line; "Return:" and "Report:" for return_format. The same reader is in hub/gates/directive_fields.py
# (that one runs on team machines without the hub); tests/gates/test_fields_as_written.py holds both to the same cases.
_LINE = re.compile(
    r"^[ \t]*(?P<mark>(?:[-*>]|#{1,6})[ \t]*)?(?P<bold>\*\*|__)?(?P<name>done[ _-]?when|may[ _-]?touch|return(?:[ _-]?format)?|report)"
    r"(?:\*\*|__)?[ \t]*(?P<colon>:)?(?:\*\*|__)?(?P<rest>.*)$",
    re.I,
)
_NAMED = re.compile(
    r"^[ \t]*(?:[-*>][ \t]*)?(?:done_when|may_touch|return_format)\b", re.I
)  # it ends the block above
_INLINE = re.compile(r"(?<=[.;]) +(?=(?:done[ _]when|may[ _]touch|return[ _]format)[ \t]*:)", re.I)


def _label(line: str) -> tuple[str, str] | None:
    """(the word, what follows it on the line) when the line names a field: with a colon, or as a heading of its own."""
    m = _LINE.match(line)
    if not m:
        return None
    rest = m["rest"].strip()
    if not m["colon"]:
        heading = "#" in (m["mark"] or "") or m["bold"]
        if not heading or (rest and not rest.startswith("(")):
            return None
        rest = ""
    return m["name"].lower(), rest


def fields_in(text: str) -> dict[str, str]:
    """The fields the text holds, each with what it says (on its line, else on the lines below up to the next heading)."""
    lines = _INLINE.sub("\n", text).splitlines()
    got: dict[tuple[str, bool], str] = {}
    for i, line in enumerate(lines):
        if not (found := _label(line)):
            continue
        word, value = found
        if not value:
            below: list[str] = []
            for nxt in lines[i + 1 :]:
                if (
                    nxt.lstrip().startswith("#")
                    or _label(nxt)
                    or _NAMED.match(nxt)
                    or (below and not nxt.strip())
                ):
                    break
                if nxt.strip():
                    below.append(nxt.strip())
            value = " ".join(below)
        name = {"d": "done_when", "m": "may_touch", "r": "return_format"}[word[0]]
        if value := " ".join(value.split())[:500]:
            got.setdefault(
                (name, word == "report"), value
            )  # "Report:" only where nothing says "Return"
    names = ("done_when", "may_touch", "return_format")
    return {n: v for n in names if (v := got.get((n, False)) or got.get((n, True)))}


def spec_fields(spec: str, given: dict[str, str]) -> dict[str, str]:
    """The three fields: as given on the command line, else as the spec file says them. Nothing is made up."""
    try:
        text = Path(spec).expanduser().read_text(errors="replace")[:200_000]
    except OSError:
        text = ""
    out = {}
    found = fields_in(text)
    for name in FIELDS:
        if value := " ".join((given.get(name) or found.get(name, "")).split())[:500]:
            out[name] = value
    return out


def parent(card: str, above: str) -> int:
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    status, got = call(
        f"/v1/tasks/{urllib.parse.quote(card)}/parent", {"parent_id": None if above == "none" else above},
        tok, CLI_TIMEOUT_S, "PUT",
    )  # fmt: skip
    if status != 200:
        return _failed(status, got)
    print("ok")
    return 0


def _after(flags: dict[str, str]) -> str:
    """`--after <card>`: it starts when that card is done; `--when-live <card>`: when it is live."""
    live = flags.get("--when-live", "")
    return f"live:{live}" if live else flags.get("--after", "")


def _teams_in(brief: dict[str, Any]) -> list[str]:
    return [t["team"] for t in brief.get("teams", [])]


def dispatch(
    assignee: str,
    title: str,
    spec: str,
    team: str = "",
    given: dict[str, str] | None = None,
    above: str = "",
    kind: str = "",
    after: str = "",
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
        teams = _teams_in(got)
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
    # CARD-TRUTH C1: `kind: report` marks a card with no code to ship (an audit, a review, a check); only that card completes on its
    # reviewer's APPROVE without a deploy
    details = "\n".join(
        [
            f"Spec: {spec}",
            *(f"{k}: {v}" for k, v in fields.items()),
            *(["kind: report"] if kind == "report" else []),
        ]
    )
    body = {
        "title": title,
        "details": details,
        "assignee": assignee,
        **({"parent_id": above} if above else {}),
        **({"after": after} if after else {}),
    }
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


def another_model(card: str) -> int:
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    path = f"/v1/tasks/{urllib.parse.quote(card)}/another-model"
    status, got = call(path, {}, tok, CLI_TIMEOUT_S)
    if status != 200:
        return _failed(status, got)
    print(f"ok: the answer is file {(got.get('file') or {}).get('id')} on the card, not checked")
    return 0


RESTART_TOLD = "queued, happens at the next idle moment"
RESTART_KEPT_S = 86400.0


def _restart_seen(team: str, member: str, asked: float) -> str:
    """What this machine's supervisor wrote since `asked`: "done", "waits", "" when it has not taken it up, "?" when the file is
    not here (the team runs on another machine)."""
    base = Path(os.environ.get("TEAMS_STATE_DIR") or "~/.local/state/agent-teams").expanduser()
    try:
        mem = json.loads((base / "supervisor" / f"{team}.json").read_text())
    except (OSError, ValueError):
        return "?"
    if float((mem.get("restarted") or {}).get(member) or 0) >= asked:
        return "done"
    return "waits" if member in (mem.get("restart_asked") or []) else ""


def restart(member: str) -> int:
    """The hub's own rules decide: only that team's lead (or Ayman), never the lead itself."""
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    status, got = call("/v1/agents/me/pipeline-brief", None, tok, CLI_TIMEOUT_S)
    if status != 200:
        return _failed(status, got)
    record = state_dir() / "restarts.json"
    try:
        asked = {k: v for k, v in json.loads(record.read_text()).items() if time.time() - float(v) < RESTART_KEPT_S}  # fmt: skip
    except (OSError, ValueError, TypeError, AttributeError):
        asked = {}

    def keep() -> None:
        record.parent.mkdir(parents=True, exist_ok=True)
        tmp = record.with_suffix(f".{os.getpid()}")
        tmp.write_text(json.dumps(asked))
        os.replace(tmp, record)

    for team in _teams_in(got):
        name = f"{team}/{member}"
        if name not in asked:
            continue
        at = time.strftime("%H:%M", time.localtime(asked[name]))
        seen = _restart_seen(team, member, asked[name])
        if seen == "done" or (seen == "" and time.time() - asked[name] > 120):
            del asked[name]
            keep()
        print(
            {
                "done": f"done: {member} was started again in its conversation (asked {at})",
                "waits": f"not yet (asked {at}): it happens at the next idle moment",
                "?": f"asked {at}; its machine is not this one, so it cannot be seen from here: see the team page",
                "": f"its machine has not queued it (asked {at}): see the team page, or ask again",
            }[seen]
        )
        return 0
    refused: tuple[int, dict[str, Any]] = (404, {"detail": "you are in no team"})
    for team in _teams_in(got):
        path = f"/v1/teams/{urllib.parse.quote(team)}/members/{urllib.parse.quote(member)}/restart"
        now = time.time()
        status, got = call(path, {}, tok, CLI_TIMEOUT_S)
        if status in (200, 201):
            asked[f"{team}/{member}"] = now
            keep()
            print(RESTART_TOLD)
            return 0
        refused = (status, got)
        if status != 404:  # 404: no such member there; perhaps in another team of the caller's
            break
    return _failed(*refused)


NOT_ASKED = 4  # no token, no hub, or the pipeline is off: the message may still be delivered


def sent(to: str, flags: dict[str, str]) -> int:
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return NOT_ASKED
    body = {
        "to": to,
        "card_id": flags.get("--card") or flags.get("--review") or flags.get("--second-review", ""),
        **({"review": True} if flags.keys() & {"--review", "--second-review"} else {}),
        **({"second": True} if "--second-review" in flags else {}),
        "title": flags.get("--new", ""),
        "team": flags.get("--team", ""),
    }
    if spec := flags.get("--spec", ""):
        fields = spec_fields(spec, {})
        body["details"] = "\n".join([f"Spec: {spec}", *(f"{k}: {v}" for k, v in fields.items())])
    if after := _after(flags):
        body["after"] = after
    if said := flags.get(
        "--details", ""
    ):  # a card that waits: the message is not typed, so it is here
        body["details"] = "\n".join(x for x in (body.get("details", ""), said) if x)
    status, got = call("/v1/pipeline/dispatch", body, tok, CLI_TIMEOUT_S)
    if status == 200:
        print(got.get("task_id", ""))
        if line := str(got.get("line") or ""):
            print(f"hub-card: {line}", file=sys.stderr)
        return 0
    detail = got.get("detail")
    # a hub without the route, or with the feature off; a card that is not there is a refusal
    off = status == 404 and (detail == "Not Found" or "is off" in str(detail))
    _failed(status, got)
    return NOT_ASKED if status == 0 or status >= 500 or off else 1


# a commit written as the work judged: "branch@abc1234" or "@abc1234", read as the hub reads a hand-in: never a base such as
# "main @..." or "off main @..."
JUDGED = re.compile(r"(?P<ref>[\w./-]*)@(?P<sha>[0-9a-f]{7,40})(?![0-9A-Za-z])")
BASE = re.compile(r"(?:\b(?:off|base|from|main|onto)\s*)$", re.I)
RAN = re.compile(r"^[ \t]*[-*]?[ \t]*ran[ \t]*:.*$", re.I | re.M)
SAME = re.compile(
    r"^[ \t]*[-*]?[ \t]*same[ \t]*:.*$", re.I | re.M
)  # a defect that was there the round before
NOTE_MAX = 1900


def judged(text: str) -> list[str]:
    """The different commits the file names as work (a review with delta sections names several)."""
    found: list[str] = []
    for m in JUDGED.finditer(text):
        if m["ref"] == "main" or BASE.search(text[: m.start()]):
            continue
        if not any(x.startswith(m["sha"]) or m["sha"].startswith(x) for x in found):
            found.append(m["sha"])
    return found


# what a card was sent back for; the same words as hub/teams/reviews.py
KINDS = ("check-was-red", "alarm-repeats", "request-hidden", "says-done", "no-limit", "right-too-wide", "test-proves-nothing", "other")  # fmt: skip
KIND = re.compile(r"^[ \t]*[-*]?[ \t]*kind[ \t]*:[ \t]*(\S+)[ \t]*$", re.I | re.M)
CHECK = re.compile(r"^[ \t]*[-*]?[ \t]*check[ \t]*:[ \t]*\S.*$", re.I | re.M)


def verdict(card: str, value: str, review: str, sha: str = "") -> int:
    """The verdict goes on the work card itself: no review card."""
    tok = token()
    if not tok:
        print("hub-card: no hub token in this session (HUB_TOKEN)", file=sys.stderr)
        return 1
    path = Path(review).expanduser()
    try:
        text = path.read_text(errors="replace")[:200_000]
    except OSError:
        print(f"hub-card: cannot read the review file {review}", file=sys.stderr)
        return 1
    kind = KIND.search(text)
    named = kind is not None and kind[1].lower() in KINDS
    if value == "CHANGES" and not named:  # said, never refused: the verdict matters more
        print(f"hub-card: no kind of mistake named. Next time a line `kind: <word>` in the review file, one of: {', '.join(KINDS)}", file=sys.stderr)  # fmt: skip
    check = CHECK.search(text)
    if value == "CHANGES" and check is None:
        print("hub-card: no missing check named. Next time a line `check: <at most 12 words>`: what would have caught it", file=sys.stderr)  # fmt: skip
    if not sha:
        found = judged(text)
        if len(found) != 1:  # never guessed: an old section's commit, or a probe's
            why = f"the file names {', '.join(found[:5])}" if found else "the file names none"
            print(f"hub-card: which commit did you judge ({why})? pass --sha", file=sys.stderr)
            return 1
        sha = found[0]
    # the re-run and `same:` lines first: a long review is cut at the end, and the hub reads them
    lines = [m.group(0).strip() for m in (*RAN.finditer(text), *SAME.finditer(text))]
    lines += [f"kind: {kind[1].lower()}"] if value == "CHANGES" and kind and named else []
    lines += [check.group(0).strip()] if value == "CHANGES" and check else []
    head = "\n".join([f"review file: {path.resolve()}", *lines])
    body = {"verdict": value, "sha": sha, "note": f"{head}\n{text}"[:NOTE_MAX]}
    status, got = call(f"/v1/tasks/{urllib.parse.quote(card)}/verdict", body, tok, CLI_TIMEOUT_S)
    if status != 200:
        return _failed(status, got)
    print(
        f"{got.get('verdict')} recorded for {str(got.get('sha'))[:12]}; the card is {got.get('state')}"
    )
    if waited := got.get("waiting_for"):
        print(f"still waited for: the verdict of {', '.join(waited)}")
    if warning := got.get("warning"):
        print(f"hub-card: {warning}", file=sys.stderr)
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
        flags = dict(zip(argv[3::2], argv[4::2]))  # noqa: B905  (Python 3.9; the count is even)
        known = {
            "--spec",
            "--team",
            "--parent",
            "--kind",
            "--after",
            "--when-live",
            *("--" + n.replace("_", "-") for n in FIELDS),
        }
        if "--spec" in flags and set(flags) <= known:
            given = {n: flags.get("--" + n.replace("_", "-"), "") for n in FIELDS}
            return dispatch(
                argv[1],
                argv[2],
                flags["--spec"],
                flags.get("--team", ""),
                given,
                flags.get("--parent", ""),
                flags.get("--kind", ""),
                _after(flags),
            )
    if len(argv) == 2 and argv[0] == "restart":
        return restart(argv[1])
    if len(argv) == 3 and argv[0] == "parent":
        return parent(argv[1], argv[2])
    if len(argv) == 3 and argv[0] == "reassign":
        return reassign(argv[1], argv[2])
    if len(argv) == 2 and argv[0] == "another-model":
        return another_model(argv[1])
    if argv[:1] == ["sent"] and len(argv) >= 4 and len(argv) % 2 == 0:
        flags = dict(zip(argv[2::2], argv[3::2]))  # noqa: B905  (Python 3.9; the count is even)
        one_of = {"--card", "--new", "--review", "--second-review"}
        later = {"--after", "--when-live", "--details"} if "--new" in flags else set()
        if set(flags) <= {*one_of, "--spec", "--team", *later} and len(set(flags) & one_of) == 1:
            return sent(argv[1], flags)
    if argv[:1] == ["verdict"] and (len(argv) == 4 or (len(argv) == 6 and argv[4] == "--sha")):
        return verdict(argv[1], argv[2], argv[3], argv[5] if len(argv) == 6 else "")
    print(
        'usage: hub-card new "title" | bind <card id> | dispatch <assignee> "title" --spec <path> [--team <id>] [--done-when X] [--may-touch Y] [--return-format Z] [--parent <card id>] [--kind report] [--after <card id> | --when-live <card id>] | parent <card id> <parent>|none | reassign <card id> <assignee> | another-model <card id> | restart <member> | verdict <card id> APPROVE|CHANGES <review file> [--sha X] | sent <member> --card <id>|--review <id>|--second-review <id>|--new "title" [--spec <path>]',
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
