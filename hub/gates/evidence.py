"""EVIDENCE-GATES P2: the ledger of what an agent's tools reported, and what it proves.

The rows come from the session's own hooks (no tokens: nothing is printed). Two questions are asked of them:
`proof` (may this card be Done?) and `contradicted` (does a final message claim what the ledger shows otherwise?). Both only
find out; the gates `proof_done` and `claims` decide what follows (observe: recorded)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.gates import recorder, shell
from hub.gates import service as gates
from hub.gates.shell import CUT, ran
from hub.rooms.errors import HubError

KEEP_DAYS = 14
ROWS_MAX = 50
CMD_MAX = 1000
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


SKEW_S = 30  # a clock this far off is corrected; less is the time a report travels


def _skew(report: dict[str, Any] | None, now: datetime) -> timedelta:
    """How far the reporting machine's clock is behind the hub's: its runs are compared with moments the hub wrote down."""
    there = (report or {}).get("now")
    if not isinstance(there, (int, float)) or isinstance(there, bool):
        return timedelta(0)
    off = now.timestamp() - there
    return timedelta(seconds=off) if SKEW_S < abs(off) < 86400 else timedelta(0)


def _text(value: Any, most: int) -> str:
    return str(value or "").encode(errors="replace").decode()[:most]


async def add(
    db: Database,
    agent_id: str,
    rows: list[dict[str, Any]],
    report: dict[str, Any] | None = None,
    skipped: list[int] | None = None,
) -> int:
    """Keep what the agent's hooks report about itself. Replaying a row changes nothing. `report`: the recorder's own state, kept
    with it. `skipped` gets the places of the rows that cannot be kept (the sender sets them aside, and the rest is not held up)."""
    now = datetime.now(UTC)
    off, oldest = _skew(report, now), _iso(now - timedelta(days=KEEP_DAYS))
    kept = []
    for i, r in enumerate(rows[:ROWS_MAX]):
        at, kind = str(r.get("at") or ""), str(r.get("kind") or "")
        try:
            if kind not in ("cmd", "edit") or not _AT.fullmatch(at):
                raise ValueError
            stamp = datetime.fromisoformat(at)
            when = _iso(stamp + off) if off else at
        except (ValueError, OverflowError):
            when = ""
        if when < oldest:
            if skipped is not None:
                skipped.append(i)
            continue
        code = r.get("exit")
        row = [
            agent_id,
            _text(r.get("session"), 100),
            kind,
            _capped(" ".join(_text(r.get("cmd"), 100_000).split())),
            code if type(code) is int and abs(code) < 2**31 else None,
            _text(r.get("repo"), 300),
            _text(r.get("head"), 40),
            int(bool(r.get("dirty"))),
            min(when, _iso(now)),  # a clock ahead of the hub's proves nothing about later
        ]
        key = hashlib.sha256(json.dumps([*row[:-1], at]).encode()).hexdigest()[:32]
        kept.append((key, *row))
    async with db.write() as c:
        await c.executemany(
            "INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
            kept,
        )
        await c.execute("DELETE FROM evidence WHERE at < ?", (oldest,))
        if report is not None:
            await recorder.put(c, agent_id, report, now)
    return len(kept)


def _capped(line: str) -> str:
    return line if len(line) <= CMD_MAX else line[: CMD_MAX - 1] + CUT


def done_when(text: str) -> str:
    m = re.search(r"^[ \t]*[-*]?[ \t]*done_when[ \t]*:[ \t]*(.+)$", text, re.M | re.I)
    return shell.plain(m[1]) if m else ""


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
        lacking = "no evidence: not merged or deployed, and its done_when command has not been run (in the foreground)"
        silent = await recorder.silence(db, t["assignee_id"] or "", t["claimed_at"] or "")
        return f"{lacking}, as far as is recorded: {silent}" if silent else lacking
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


async def _handed_in(db: Database, reviewer_id: str, task_id: str) -> str:
    """Since when this reviewer's own runs count: the hand-in, or when they were asked."""
    r = await db.fetchone(
        "SELECT MAX(at) AS at FROM (SELECT requested_at AS at FROM both_card_reviews WHERE task_id=:t AND sha='' AND reviewer_id=:r UNION ALL"
        " SELECT at FROM audit_log WHERE action IN ('task.stage','task.update') AND target=:t AND json_extract(detail,'$.to')='review')",
        {"t": task_id, "r": reviewer_id},
    )
    return (r["at"] if r else None) or ""


async def _since_hand_in(db: Database, reviewer_id: str, task_id: str) -> list[Any]:
    """The reviewer's own commands since the work was handed in for review, oldest first."""
    return await db.fetchall(
        "SELECT cmd, exit_code, head, at FROM evidence WHERE agent_id=? AND kind='cmd' AND at >= ? ORDER BY at",
        (reviewer_id, await _handed_in(db, reviewer_id, task_id)),
    )


def _checks_in(command: str) -> list[str]:
    """The check commands inside a recorded one whose exit status is the recorded one, in words `ran` accepts."""
    return [
        line
        for line in shell.lines_in(command)
        if len(line) <= LINE_MAX and _CHECK.match(line) and ran(command, line)
    ]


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
    folders = shell.folders_in(row["cmd"])
    if folders:
        return all(
            trees.get(os.path.realpath(os.path.expanduser(f)), "") in commits for f in folders
        )
    return row["head"] in commits


async def handin_line(db: Database, agent_id: str | None, task_id: str) -> str:
    """For a handed-in card: did its holder run `make handin` on its newest commit? It only says; it never blocks."""
    from hub.teams import approval, truth

    repo, tip, _ = await approval.newest(db, task_id)
    if not agent_id or not tip:
        return ""
    makefile = await truth.git(repo, "show", f"{tip}:Makefile")
    if not re.search(r"^handin\s*:", makefile or "", re.MULTILINE):
        return ""  # nothing to run in that repository
    _, trees = await _card_commits(db, task_id)
    last: int | None = None
    for row in await db.fetchall(
        "SELECT cmd, exit_code, head FROM evidence WHERE agent_id=? AND kind='cmd' AND cmd LIKE '%make handin%' ORDER BY at",
        (agent_id,),
    ):
        if (
            row["exit_code"] is not None
            and _of_the_card(row, {tip}, trees)
            and ran(row["cmd"], "make handin")
        ):
            last = row["exit_code"]
    said = "not run" if last is None else "green" if last == 0 else "red"
    return f"make handin on {tip[:12]}: {said}"


async def reruns(db: Database, reviewer_id: str, task_id: str) -> list[str]:
    """The `ran:` lines of a verdict, taken from the ledger: each check the reviewer ran for this card since the hand-in, its
    last result. A run that nothing ties to the card (their own build, another review) is not one, nor is one of a round this
    reviewer has already answered with CHANGES."""
    last: dict[str, int] = {}
    commits, trees = await _card_commits(db, task_id)
    sent_back = await db.fetchone(
        "SELECT MAX(verdict_at) AS at FROM both_card_reviews WHERE task_id=? AND verdict_by=? AND verdict='CHANGES'",
        (task_id, reviewer_id),
    )
    answered = (sent_back["at"] if sent_back else None) or ""
    for row in await _since_hand_in(db, reviewer_id, task_id):
        if row["at"] <= answered:  # a round they already sent back: its red run says nothing now
            continue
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
        results = {r["exit_code"] for r in rows if ran(r["cmd"], shell.plain(m[1]))}
        wrong = results and int(m[2]) not in results
        return m[0] if wrong else "own note, " + m[0].strip()

    return "\n".join([*mine, _RAN.sub(typed, note)])


UNRECORDED = "the hub cannot tell"  # nothing says the run did not happen


async def rerun(db: Database, reviewer_id: str, task_id: str, note: str) -> str:
    """P5: "" when the verdict's `ran:` lines are in the reviewer's own ledger since the work was handed in, else what is known of
    the first that is not. Four different answers: nobody records this agent, or its recorder is proven to have missed something (both `UNRECORDED`); it
    ran with another result; its recorder works and has no such run."""
    named = [(shell.plain(m[1]), int(m[2])) for m in _RAN.finditer(note)]
    if not named:
        return "the verdict names no re-run"
    rows = await _since_hand_in(db, reviewer_id, task_id)
    unknown = ""  # said only when nothing is known to be wrong
    for command, code in named:
        results = [r["exit_code"] for r in rows if ran(r["cmd"], command)]
        if code in results:
            continue
        if done := [r for r in results if r is not None]:
            return f"a re-run it names ran, with another result: exit {done[-1]}, not {code}"
        if results:
            unknown = (
                f"{UNRECORDED}: a re-run it names was started, and its result was never recorded"
            )
            continue
        if any(shell.mentions(r["cmd"], command) for r in rows):
            return (
                "a re-run it names is part of a recorded command that does not prove it: the exit status there is not the "
                "check's (a pipe, `;`, `|| true`, another machine), or it ran less than is named"
            )
        if silent := await recorder.silence(
            db, reviewer_id, await _handed_in(db, reviewer_id, task_id)
        ):
            unknown = (
                f"{UNRECORDED}: {silent}, so a re-run it names is not in the reviewer's ledger"
            )
            continue
        return (
            "a re-run it names is not in the reviewer's ledger since the hand-in, and nothing shows that its recorder failed: not run "
            "(if it did run, run any command in that session, which sends what still waits there, and give the verdict again)"
        )
    return unknown


async def on_verdict(db: Database, notifier: Any, reviewer_id: str, task_id: str, note: str) -> str:
    """ "" or the warning to hand back. Raises (422) where the `review_rerun` gate refuses: never for a run nobody could record."""
    if not gates.ON or not (lacking := await rerun(db, reviewer_id, task_id, note)):
        return ""
    if lacking.startswith(UNRECORDED):
        async with db.write() as c:
            await audit(c, reviewer_id, "gate.unchecked", task_id, {"gate": "review_rerun"})
        return f"Not checked by the 'review_rerun' check: {lacking}."
    verdict = await gates.check(db, notifier, "review_rerun", reviewer_id, lacking, task_id=task_id)
    if verdict.blocked:
        raise HubError(422, f"{verdict.message}. Add {RAN_HOW}, run in your own session.")
    return f"{verdict.message}. Add {RAN_HOW}." if verdict.message else ""
