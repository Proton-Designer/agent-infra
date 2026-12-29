"""EVIDENCE-GATES P2: the ledger of what an agent's tools reported, and what it proves.

The rows come from the session's own hooks (no tokens: nothing is printed). Two questions are asked of them:
`proof` (may this card be Done?) and `contradicted` (does a final message claim what the ledger shows otherwise?). Both only
find out; the gates `proof_done` and `claims` decide what follows (observe: recorded)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database
from hub.gates import service as gates
from hub.rooms.errors import HubError

KEEP_DAYS = 14
ROWS_MAX = 50
CMD_MAX = 1000
CUT = "\u2026"  # ends a command too long to keep whole: it then proves nothing
TESTS = re.compile(
    r"(?:^|[\s/])(?:pytest|make (?:check|test)|npm (?:run )?test|go test|cargo test)\b"
)
COMMIT = re.compile(r"\bgit\b[^;|&]*\bcommit\b")
DEPLOY = re.compile(r"prod\.sh\s+deploy(?!\s+--dry-run)")
CLAIMS = ("tests pass", "committed", "deployed")
RAN_HOW = "one line `ran: <command> => <exit code>` per check you re-ran"
_RAN = re.compile(
    r"^[ \t]*[-*]?[ \t]*ran[ \t]*:[ \t]*(.+?)[ \t]*(?:=>|->|→)[ \t]*(?:exit[ \t]*)?(\d+)\b",
    re.M | re.I,
)
_AT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def add(db: Database, agent_id: str, rows: list[dict[str, Any]]) -> int:
    """Keep what the agent's hooks report about itself. Replaying a row changes nothing."""
    now = datetime.now(UTC)
    kept = []
    for r in rows[:ROWS_MAX]:
        at, kind = str(r.get("at") or ""), str(r.get("kind") or "")
        if kind not in ("cmd", "edit") or not _AT.fullmatch(at):
            continue
        code = r.get("exit")
        row = [
            agent_id,
            str(r.get("session") or "")[:100],
            kind,
            _capped(" ".join(str(r.get("cmd") or "").split())),
            code if type(code) is int else None,
            str(r.get("repo") or "")[:300],
            str(r.get("head") or "")[:40],
            int(bool(r.get("dirty"))),
            min(at, _iso(now)),  # a clock ahead of the hub's proves nothing about later
        ]
        key = hashlib.sha256(json.dumps([*row[:-1], at]).encode()).hexdigest()[:32]
        kept.append((key, *row))
    async with db.write() as c:
        await c.executemany(
            "INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
            kept,
        )
        await c.execute(
            "DELETE FROM evidence WHERE at < ?", (_iso(now - timedelta(days=KEEP_DAYS)),)
        )
    return len(kept)


def _capped(line: str) -> str:
    return line if len(line) <= CMD_MAX else line[: CMD_MAX - 1] + CUT


def _plain(command: str) -> str:
    return " ".join(command.replace("`", "").split())


def _tokens(command: str) -> list[str]:
    """Shell words, operators apart, quotes honoured; [] when it cannot be read."""
    lex = shlex.shlex(_plain(command), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return []


def _unwrap(words: list[str]) -> list[str]:
    """The command inside the wrappers our own rules ask for: agent-job, uv run, env, nice, timeout, `python -m`."""
    w = list(words)
    while w:
        head = w[0].rsplit("/", 1)[-1]
        if re.fullmatch(r"\w+=.*", w[0]) or head in ("time", "heavy.sh", "env"):
            w = w[1:]
        elif head == "agent-job" and len(w) > 2:
            w = w[2:]  # the lane
            if w[:1] == ["--what"]:
                w = w[2:]
            if w[:1] == ["--"]:
                w = w[1:]
        elif head == "uv" and w[1:2] == ["run"]:
            w = w[2:]
            while w and w[0].startswith("-"):
                w = w[1:]
        elif w[0] == "-u" or (head in ("nice",) and w[1:2] == ["-n"]):
            w = w[2:] if w[0] == "-u" else w[3:]
        elif head == "nice" or (head == "timeout" and len(w) > 2):
            w = w[1:] if head == "nice" else w[2:]
        elif head == "perl" and w[1:2] == ["-e"] and "exec @ARGV" in " ".join(w[2:3]):
            w = w[3:]
        elif head.startswith("python") and w[1:2] == ["-m"] and len(w) > 2:
            w = w[2:]
        else:
            return [head, *w[1:]]
    return w


# arguments after the named command that make it list or print instead of run
_NO_RUN = {"--collect-only", "--co", "--dry-run", "--help", "--version"}
_MAKE_NO_RUN = {"-n", "--just-print", "--recon", "-q", "--question", "-t", "--touch"}
_OPS = ("&&", "||", ";", "|", "&", "|&", ";;")


def _runs(program: str, extra: list[str]) -> bool:
    quiet = _NO_RUN | (_MAKE_NO_RUN if program == "make" else set())
    return not quiet.intersection(extra)


SHELLS = ("sh", "bash", "zsh")


def _script(part: list[str]) -> str:
    """The script of `sh -c <script>` (inside our wrappers), "" for anything else."""
    w = _unwrap(part)
    return w[2] if len(w) > 2 and w[0] in SHELLS and w[1] in ("-c", "-lc") else ""


def ran(command: str, wanted: str) -> bool:
    """Did the command run `wanted` AND is its exit status the command's: nothing after it can swallow a failure (`| tail`,
    `; echo`, `|| true`, `&`), nothing before can have skipped it (`||`). A cut command proves nothing."""
    if command.endswith(CUT):
        return False
    words, want = _tokens(command), _tokens(wanted)
    if not want:
        return False
    if any(t in _OPS for t in want):  # several steps named: the command must end with exactly them
        n = len(words) - len(want)
        return n >= 0 and words[n:] == want and (n == 0 or words[n - 1] == "&&")
    want = _unwrap(want)
    parts: list[list[str]] = [[]]
    ops: list[str] = []
    for t in words:
        if t in _OPS:
            ops.append(t)
            parts.append([])
        else:
            parts[-1].append(t)
    while parts and not parts[-1] and ops and ops[-1] == ";":  # a trailing ";" runs nothing
        parts.pop()
        ops.pop()
    keeps = {"&&", "|"} if "pipefail" in words else {"&&"}
    return any(
        (
            (_unwrap(part)[: len(want)] == want and _runs(want[0], _unwrap(part)[len(want) :]))
            # one shell for several checks: the same rules again inside it, and the shell's own status is judged below
            or ((script := _script(part)) != "" and ran(script, wanted))
        )
        and "||" not in ops[:i]
        and all(op in keeps for op in ops[i:])
        for i, part in enumerate(parts)
    )


def done_when(text: str) -> str:
    m = re.search(r"^[ \t]*[-*]?[ \t]*done_when[ \t]*:[ \t]*(.+)$", text, re.M | re.I)
    return _plain(m[1]) if m else ""


_SHA7 = "[0-9a-f]" * 7


async def proof(db: Database, task_id: str, mover: str = "") -> str:
    """ "" when `mover` may move the card to Done on the evidence, else what is missing (the gate's own words, never message text)."""
    if await db.fetchone(
        "SELECT 1 FROM messages WHERE kind='task_update' AND sender_id='system' AND json_extract(data,'$.task')=?"
        # exactly what the git sweep writes, "merged <sha>": no other note of the hub, whatever it quotes, is a proof
        f" AND (json_extract(data,'$.note') GLOB 'merged {_SHA7}*' OR json_extract(data,'$.note') GLOB 'deployed {_SHA7}*')"
        " AND json_extract(data,'$.note') NOT GLOB '* * *'",
        (task_id,),
    ):
        return ""
    t = await db.fetchone(
        "SELECT t.assignee_id, t.claimed_at, m.created_at, m.body, g.definition_of_done AS dod, g.details AS gd"
        " FROM tasks t JOIN messages m ON m.id=t.message_id LEFT JOIN goals g ON g.id=t.goal_id WHERE t.message_id=?",
        (task_id,),
    )
    if t is None:
        return ""
    from hub.teams import truth  # lazy: the team modules read the gates

    if any(d["ready"] for d in await truth.deliverables(db, task_id)):
        # a file proves nothing by existing (its assignee named it): it counts only when someone else ACCEPTS it
        if mover and mover != t["assignee_id"]:
            return ""
        return "a deliverable is done when the lead or Ayman accepts it, not by its own assignee"
    wanted = done_when(t["body"] or "") or done_when(f"{t['dod'] or ''}\n{t['gd'] or ''}")
    if not wanted:
        return (
            "no evidence: the work is not merged or deployed, and the card has no done_when command"
        )
    rows = await db.fetchall(
        "SELECT cmd, exit_code, repo, at FROM evidence WHERE agent_id=? AND kind='cmd' AND exit_code IS NOT NULL"
        " AND at >= ? ORDER BY at DESC",
        (t["assignee_id"], t["claimed_at"] or t["created_at"]),
    )
    last = next((r for r in rows if ran(r["cmd"], wanted)), None)
    if last is None:
        return "no evidence: not merged or deployed, and its done_when command has not been run (in the foreground)"
    if last["exit_code"] != 0:
        return "no evidence: the last run of its done_when command did not exit 0"
    if await db.fetchone(
        "SELECT 1 FROM evidence WHERE agent_id=? AND kind='edit' AND repo=? AND at > ?",
        (t["assignee_id"], last["repo"], last["at"]),
    ):
        return "no evidence: files changed after the last passing run of its done_when command"
    return ""


async def on_complete(db: Database, notifier: Any, agent_id: str, task_id: str) -> None:
    """An agent (never the owner) moves a card to Done. Raises (422) where the gate refuses."""
    if not gates.ON or not (lacking := await proof(db, task_id, agent_id)):
        return
    verdict = await gates.check(db, notifier, "proof_done", agent_id, lacking, task_id=task_id)
    if verdict.blocked:
        raise HubError(
            422,
            f"{verdict.message}. Merge it, run the done_when command and let it pass, or report the task blocked.",
        )


async def contradicted(db: Database, agent_id: str, session: str, claimed: list[str]) -> list[str]:
    """Of the claims, those this session's own ledger shows otherwise. No evidence either way contradicts nothing."""
    if not session:
        return []
    rows = await db.fetchall(
        "SELECT kind, cmd, exit_code FROM evidence WHERE agent_id=? AND session=? ORDER BY at DESC LIMIT 500",
        (agent_id, session),
    )
    out = []
    if "tests pass" in claimed:
        last = next((r for r in rows if r["kind"] == "cmd" and TESTS.search(r["cmd"])), None)
        if last is not None and last["exit_code"] not in (0, None):
            out.append("tests pass, but the last test run failed")
    if "committed" in claimed:
        last = next((r for r in rows if r["kind"] == "cmd" and COMMIT.search(r["cmd"])), None)
        if last is not None and last["exit_code"] not in (0, None):
            out.append("committed, but the last commit command failed")
    if "deployed" in claimed:
        last = next((r for r in rows if r["kind"] == "cmd" and DEPLOY.search(r["cmd"])), None)
        if last is not None and last["exit_code"] not in (0, None):
            out.append("deployed, but the last deploy command failed")
    return out


async def on_claims(
    db: Database, notifier: Any, agent_id: str, session: str, claimed: list[str]
) -> gates.Verdict:
    wrong = await contradicted(db, agent_id, session, claimed) if gates.ON else []
    if not wrong:
        return gates.Verdict(False, "off")
    return await gates.check(
        db, notifier, "claims", agent_id, "it says " + "; ".join(wrong), session=session
    )


# what counts as a re-run worth naming: a test, lint, type or QA command, or a script run as one
_CHECK = re.compile(
    r"^(?:pytest|ruff|pyright|mypy|npm (?:run )?test|go test|cargo test|make \S*(?:check|test|qa|lint)\S*)\b"
    r"|^(?:(?:ba|z)?sh )?\S+\.sh\b"
)
LINES_MAX = 6
LINE_MAX = 200


async def _since_hand_in(db: Database, reviewer_id: str, task_id: str) -> list[Any]:
    """The reviewer's own commands since the work was handed in for review, oldest first."""
    r = await db.fetchone(
        "SELECT MAX(at) AS at FROM (SELECT requested_at AS at FROM card_reviews WHERE task_id=:t AND sha='' UNION ALL"
        " SELECT at FROM audit_log WHERE action IN ('task.stage','task.update') AND target=:t AND json_extract(detail,'$.to')='review')",
        {"t": task_id},
    )
    return await db.fetchall(
        "SELECT cmd, exit_code, head FROM evidence WHERE agent_id=? AND kind='cmd' AND at >= ? ORDER BY at",
        (reviewer_id, (r["at"] if r else None) or ""),
    )


def _checks_in(command: str) -> list[str]:
    """The check commands inside a recorded one whose exit status is the recorded one, in words `ran` accepts."""
    parts: list[list[str]] = [[]]
    for t in _tokens(command):
        if t in _OPS:
            parts.append([])
        else:
            parts[-1].append(t)
    out = []
    for part in parts:
        if script := _script(
            part
        ):  # the checks of one shell, each still only if its status survived
            out += [line for line in _checks_in(script) if ran(command, line)]
            continue
        words = _unwrap(part)
        for i, w in enumerate(words):  # a redirection is not part of what ran
            if w and set(w) <= set("<>&"):
                words = words[: i - 1 if i and words[i - 1].isdigit() else i]
                break
        line = shlex.join(words)
        if len(line) <= LINE_MAX and _CHECK.match(line) and ran(command, line):
            out.append(line)
    return out


async def _card_commits(db: Database, task_id: str) -> tuple[set[str], dict[str, str]]:
    """(the commits bound to the card and its branch's tip now, {worktree of a watched repository: its HEAD})."""
    from hub.teams import approval, truth  # lazy: the team modules read the gates

    rows = await db.fetchall(
        "SELECT sha FROM card_commits WHERE task_id=:t UNION SELECT tip FROM card_branches WHERE task_id=:t"
        " UNION SELECT worked_tip FROM card_branches WHERE task_id=:t",
        {"t": task_id},
    )
    commits = {r["sha"] for r in rows} | {await approval.current_tip(db, task_id)}
    trees: dict[str, str] = {}
    for repo in await truth.repos(db):  # git runs only in these: a recorded path is only compared
        path = ""
        for line in (await truth.git(repo, "worktree", "list", "--porcelain") or "").splitlines():
            key, _, value = line.partition(" ")
            if key == "worktree":
                path = os.path.realpath(value)  # noqa: ASYNC240
            elif key == "HEAD":
                trees[path] = value
    return commits - {""}, trees


def _of_the_card(row: Any, commits: set[str], trees: dict[str, str]) -> bool:
    """Does something tie this run to the card? A command that changes folder: each folder is a worktree at a commit of the card.
    Else the commit the run was made at is one."""
    words = _tokens(row["cmd"])
    folders = [
        words[i + 1]
        for i, w in enumerate(words[:-1])
        if w == "cd" and (i == 0 or words[i - 1] in _OPS)
    ]
    if folders:
        return all(
            trees.get(os.path.realpath(os.path.expanduser(f)), "") in commits for f in folders
        )
    return row["head"] in commits


async def reruns(db: Database, reviewer_id: str, task_id: str) -> list[str]:
    """The `ran:` lines of a verdict, taken from the ledger: each check the reviewer ran for this card since the hand-in, its
    last result. A run that nothing ties to the card (their own build, another review) is not one."""
    last: dict[str, int] = {}
    commits, trees = await _card_commits(db, task_id)
    for row in await _since_hand_in(db, reviewer_id, task_id):
        if row["exit_code"] is None or not _of_the_card(
            row, commits, trees
        ):  # unfinished, or another work's
            continue
        for line in _checks_in(row["cmd"]):
            last.pop(line, None)  # newest last
            last[line] = row["exit_code"]
    return [f"ran: {line} => {code}" for line, code in list(last.items())[-LINES_MAX:]]


async def fill(db: Database, reviewer_id: str, task_id: str, note: str) -> str:
    """The verdict's note with its `ran:` lines taken from the ledger (exact commands, exit codes) when the reviewer's checks
    are on record. A line the reviewer typed stays as their note; one the ledger shows with another result stays a `ran:` line,
    so the re-run check still says so. Nothing on record: the note as it was."""
    if not gates.ON or not (mine := await reruns(db, reviewer_id, task_id)):
        return note
    rows = await _since_hand_in(db, reviewer_id, task_id)

    def typed(m: re.Match[str]) -> str:
        results = {r["exit_code"] for r in rows if ran(r["cmd"], _plain(m[1]))}
        wrong = results and int(m[2]) not in results
        return m[0] if wrong else "own note, " + m[0].strip()

    return "\n".join([*mine, _RAN.sub(typed, note)])


async def rerun(db: Database, reviewer_id: str, task_id: str, note: str) -> str:
    """P5: "" when the verdict's `ran:` lines are in the reviewer's own ledger since the work was handed in, else what is missing."""
    named = [(_plain(m[1]), int(m[2])) for m in _RAN.finditer(note)]
    if not named:
        return "the verdict names no re-run"
    rows = await _since_hand_in(db, reviewer_id, task_id)
    for command, code in named:
        if not any(x["exit_code"] == code and ran(x["cmd"], command) for x in rows):
            return "a re-run it names is not in the reviewer's ledger with that result since the hand-in"
    return ""


async def on_verdict(db: Database, notifier: Any, reviewer_id: str, task_id: str, note: str) -> str:
    """ "" or the warning to hand back. Raises (422) where the `review_rerun` gate refuses."""
    if not gates.ON or not (lacking := await rerun(db, reviewer_id, task_id, note)):
        return ""
    verdict = await gates.check(db, notifier, "review_rerun", reviewer_id, lacking, task_id=task_id)
    if verdict.blocked:
        raise HubError(422, f"{verdict.message}. Add {RAN_HOW}, run in your own session.")
    return f"{verdict.message}. Add {RAN_HOW}." if verdict.message else ""
