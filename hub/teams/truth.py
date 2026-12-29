"""PIPELINE-TRUTH phase A: a sweep that holds the board against git, with no model and no agent turn (HUB_PIPELINE_TRUTH=1).

Every EVERY_S, per repository the hub knows (running teams' folders and HUB_PIPELINE_REPOS):
  merged / deployed  cards handed in as `branch @sha` follow it onto main, and into the deployed checkout (hub/rules/hygiene.py)
  live branches      a repository named `path:branch` has no deploy: reaching that branch completes its cards
  already live       a card still in review whose commits are all live is flagged, however it got there
  unlinked           work on main that no card names (a merge counts as one piece of work)
  loose branches     a member's branch ahead of main with a fresh commit that no card names: that member is untracked
  stale              a card unchanged for a day while its assignee works on something else
The result is kept as one snapshot (hub_state) for the digest and the team page. git is only ever read, with a timeout, and any
failure leaves that part out: the sweep never blocks anyone."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub import alive
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import receipts
from hub.delivery import tasks as dtasks
from hub.rules import hygiene
from hub.teams import common as cm

log = logging.getLogger("hub.truth")
ON = False
EXTRA_REPOS: tuple[str, ...] = ()
EXTRA_SETTING = ""  # HUB_PIPELINE_REPOS as written
LIVE: dict[
    str, str
] = {}  # repository path -> its live branch (`path:branch` in HUB_PIPELINE_REPOS)
DEPLOY_DIR: Path | None = None
EVERY_S = 600
DAYS = 7
STALE_H = 24
STATE_KEY = "pipeline_truth"
SINCE_KEY = (
    "pipeline_truth_since"  # {"": when the sweep first ran, repo name: marked as history at}
)
MAX_LISTED = 50
GIT_TIMEOUT_S = 10
OPEN_STATES = ("working", "review")
DELIVERABLE = re.compile(r"^[ \t]*deliverable[ \t]*:[ \t]*`?([^\n`]{1,300}?)`?[ \t]*$", re.I | re.M)
NO_CARD = re.compile(r"^[ \t]*card[ \t]*:[ \t]*none\b[ \t]*\(", re.I | re.M)
AUTHOR = re.compile(r"\(\s*((?:eng\d+|lead))\b|^Merge branch '((?:eng\d+|lead))-", re.I)


def deploy_dir_of(db_path: str) -> Path:
    """scripts/prod.sh keeps the deployed checkout beside the hub's data folder: <data>/hub/hub.db and <data>/deploy."""
    return Path(db_path).expanduser().parent.parent / "deploy"


def configure(on: bool, extra: str = "", deploy_dir: Path | None = None) -> None:
    global ON, EXTRA_REPOS, EXTRA_SETTING, DEPLOY_DIR, LIVE
    ON, EXTRA_SETTING = on, extra
    paths, live = [], {}
    for entry in (p.strip() for p in extra.split(",")):
        path, sep, branch = entry.rpartition(":")
        if not sep:
            path, branch = entry, ""
        if path:
            paths.append(path)
            if re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", branch):
                live[os.path.realpath(os.path.expanduser(path))] = branch
    EXTRA_REPOS, LIVE = tuple(paths), live
    DEPLOY_DIR = deploy_dir


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _git(repo: str, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", "-C", repo, *args],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False, errors="replace",
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


async def git(repo: str, *args: str) -> str | None:
    return await asyncio.to_thread(_git, repo, *args)


async def repos(db: Database) -> list[str]:
    rows = await db.fetchall(
        "SELECT home_dir FROM teams WHERE status IN ('running','paused') AND home_dir IS NOT NULL"
    )
    return _checkouts([r["home_dir"] for r in rows] + list(EXTRA_REPOS))


def live_branch(repo: str) -> str | None:
    return LIVE.get(os.path.realpath(repo))


def trunk(repo: str) -> str:
    """The branch work lands on: the repository's live branch, else main."""
    return live_branch(repo) or "main"


def _checkouts(paths: list[str]) -> list[str]:
    full = (os.path.realpath(os.path.expanduser(p)) for p in paths)
    return list(dict.fromkeys(p for p in full if (Path(p) / ".git").exists()))


# ------------------------------------------------------------------------------------------------ what the cards name
async def named(db: Database) -> tuple[set[str], str]:
    """(every commit id any card update or title names as work, all of that text: a branch name counts as named too)."""
    rows = await db.fetchall(
        "SELECT json_extract(data,'$.note') AS note, json_extract(data,'$.result_ref') AS ref FROM messages"
        " WHERE kind='task_update'"
    )
    titles = await db.fetchall(
        "SELECT m.body AS note, NULL AS ref FROM tasks t JOIN messages m ON m.id=t.message_id WHERE t.team_id IS NOT NULL"
    )
    # a note on a card that does not change stage is kept in the audit log only
    noted = await db.fetchall(
        "SELECT json_extract(detail,'$.note') AS note, NULL AS ref FROM audit_log WHERE action='task.note'"
        " AND COALESCE(json_extract(detail,'$.late'), 0) = 0"  # what came too late for a finished card puts no work on it
    )
    bound = await db.fetchall("SELECT branch, tip FROM card_branches WHERE task_id IS NOT NULL")
    commits = await db.fetchall("SELECT sha FROM card_commits")
    shas: set[str] = {r["sha"] for r in commits} | {r["tip"] for r in bound}
    said = [r["branch"] for r in bound]
    for r in [*rows, *titles, *noted]:
        note, ref = str(r["note"] or ""), str(r["ref"] or "")
        shas.update(hygiene.shas_in(note, ref))
        said.append(note)
    return shas, "\n".join(said)


def _is_named(commit: str, shas: set[str], lengths: set[int]) -> bool:
    return any(commit[:n] in shas for n in lengths)


def _linked(message: str) -> bool:
    ids, tasks = hygiene.refs_in(message.splitlines())
    return bool(ids or tasks or hygiene.trailer_ids([message]) or NO_CARD.search(message))


def _groups(log_: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """(first-parent commit, [(commit, message)]) per piece of work, from ONE `git log`: a merge brings the commits only its side
    reaches. Oldest first-parent commit first, so each commit lands in the merge that brought it in."""
    commits: dict[str, tuple[list[str], str]] = {}
    order: list[str] = []
    for chunk in log_.split("\x1e"):
        parts = chunk.strip().split("\x1f", 2)
        if len(parts) == 3:
            commits[parts[0]] = (parts[1].split(), parts[2])
            order.append(parts[0])
    chain: list[str] = []
    at = order[0] if order else None  # --topo-order: the head comes first
    while at in commits:
        chain.append(at)
        at = next(iter(commits[at][0]), None)
    taken = set(chain)
    out = []
    for head in reversed(chain):
        group, todo = [(head, commits[head][1])], list(commits[head][0][1:])
        while todo:
            c = todo.pop()
            if c in commits and c not in taken:
                taken.add(c)
                group.append((c, commits[c][1]))
                todo.extend(commits[c][0])
        out.append((head, group))
    return out[::-1]


async def _same_patch(repo: str, heads: list[str], patches: set[str]) -> set[str]:
    """Those of `heads` whose change is one already seen on a bound branch (rebased or cherry-picked: new sha, same patch id)."""
    if not patches or not heads:
        return set()

    def run() -> str:
        shown = _git(repo, "show", "--format=%H", *heads)
        if shown is None:
            return ""
        got = subprocess.run(
            ["git", "-C", repo, "patch-id", "--stable"], input=shown, capture_output=True, text=True,
            timeout=GIT_TIMEOUT_S, check=False,
        )  # fmt: skip
        return got.stdout

    pairs = (line.split() for line in (await asyncio.to_thread(run)).splitlines())
    return {p[1] for p in pairs if len(p) == 2 and p[0] in patches}


async def _since(db: Database) -> dict[str, str]:
    r = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (SINCE_KEY,))
    return json.loads(r["value"]) if r else {}


async def _put(c: Any, key: str, value: Any) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json.dumps(value), now()),
    )


async def mark_history(db: Database, actor: str, repo: str) -> None:
    """Everything now on main of `repo` is history, not drift: only what lands from here on is listed."""
    marks = await _since(db)
    marks[repo] = _iso(datetime.now(UTC))
    snap = await _kept(db)
    async with db.write() as c:
        await _put(c, SINCE_KEY, marks)
        if snap:
            snap["unlinked_n"] -= snap.get("unlinked_by_repo", {}).pop(repo, 0)
            snap["unlinked"] = [u for u in snap["unlinked"] if u["repo"] != repo]
            await _put(c, STATE_KEY, snap)
        await audit(c, actor, "pipeline.history", repo, {})


async def unlinked(
    repo: str, shas: set[str], patches: set[str] | None = None, since: str = "", span: str = ""
) -> list[dict[str, str]]:
    """Work on main in the last DAYS that no card names: one entry per direct commit or per merge."""
    which = (
        (span,) if span else (trunk(repo), f"--since={DAYS}.days")
    )  # a deploy asks about its own range
    log_ = await git(repo, "log", *which, "--topo-order", "--format=%H%x1f%P%x1f%B%x1e")
    if log_ is None:
        return []
    lengths = {len(s) for s in shas}
    open_ = [
        (head, group)
        for head, group in _groups(log_)
        if not any(_linked(body) or _is_named(h, shas, lengths) for h, body in group)
    ]
    if since and open_:  # landed before the baseline = history
        at = datetime.fromisoformat(since.replace("Z", "+00:00")).strftime(
            "%Y-%m-%dT%H:%M:%S+00:00"
        )
        recent = set((await git(repo, "rev-list", f"--since={at}", trunk(repo)) or "").split())
        open_ = [(head, group) for head, group in open_ if head in recent]
    seen = await _same_patch(repo, [h for _, g in open_ for h, _ in g][:200], patches or set())
    out = []
    for head, group in open_:
        if any(h in seen for h, _ in group):
            continue
        subject = group[0][1].strip().split("\n")[0]
        who = AUTHOR.search(subject)
        out.append(
            {"repo": Path(repo).name, "sha": head[:12], "subject": subject[:120],
             "agent": next((g for g in who.groups() if g), "-") if who else "-"}
        )  # fmt: skip
    return out


async def loose_branches(
    db: Database, repo: str, said: str, shas: set[str], at: datetime
) -> list[dict[str, str]]:
    """Members' branches with a commit in the last day, not on main, that no card names by branch or commit."""
    listed = await git(
        repo,
        "for-each-ref",
        "refs/heads",
        f"--no-merged={trunk(repo)}",
        "--format=%(refname:short) %(objectname) %(committerdate:unix)",
    )
    if not listed:
        return []
    members = await db.fetchall(
        "SELECT tm.team_id, tm.agent_id FROM team_members tm JOIN teams t ON t.id=tm.team_id"
        " WHERE tm.removed_at IS NULL AND t.status IN ('running','paused')"
    )
    short = {m["agent_id"].removeprefix(f"{m['team_id']}-"): m for m in members}
    out = []
    for line in listed.splitlines():
        branch, tip, when = line.rsplit(" ", 2)
        member = next(
            (m for name, m in short.items() if branch == name or branch.startswith(f"{name}-")),
            None,
        )
        if member is None or at.timestamp() - float(when) > STALE_H * 3600:
            continue
        own = await git(repo, "rev-list", "--max-count=100", f"{trunk(repo)}..{tip}") or ""
        if re.search(rf"(?<![\w-]){re.escape(branch)}(?![\w-])", said) or any(
            _is_named(c, shas, {len(s) for s in shas}) for c in own.split()
        ):
            continue
        out.append({"team": member["team_id"], "agent": member["agent_id"], "branch": branch})
    return out


# ------------------------------------------------------------------------------------------------ moving and flagging
async def _follow_rebases(db: Database, repo: str) -> None:
    """A bound branch's tip as it is now (a rebase gives the same work new ids; a deleted branch keeps the last one seen)."""
    listed = await git(
        repo,
        "for-each-ref",
        "refs/heads",
        f"--no-merged={trunk(repo)}",
        "--format=%(refname:short) %(objectname)",
    )
    now_at = dict(line.rsplit(" ", 1) for line in (listed or "").splitlines())
    for r in await db.fetchall("SELECT branch, tip FROM card_branches WHERE repo=?", (repo,)):
        tip = now_at.get(r["branch"])
        if tip and tip != r["tip"]:
            async with db.write() as c:
                await c.execute(  # a rebased branch keeps its work; one that had none still has none
                    "UPDATE card_branches SET worked_tip=CASE WHEN worked_tip=tip THEN ? ELSE worked_tip END, tip=?"
                    " WHERE repo=? AND branch=? AND tip=?",  # not over a commit reported since git was asked
                    (tip, tip, repo, r["branch"], r["tip"]),
                )


async def _follow_git(db: Database, state: Any, repo: str, seen: dict[str, str]) -> list[str]:
    """Cards whose handed-in commits reached main (merged) or the deployed checkout (complete) since the last sweep. `seen` holds
    the heads that sweep saw and is updated. Only commits new since then count, as for the git hooks: a note that merely quotes
    older work moves nothing. A repository seen for the first time has nothing new."""
    moved: list[str] = []
    live = live_branch(repo)
    # a live branch is the end of the road: what reaches it (merge or fast-forward) is complete
    heads = [("deployed", repo, live)] if live else [("merged", repo, "main")]
    if not live and DEPLOY_DIR is not None and _checkouts([str(DEPLOY_DIR)]):
        heads.append(("deployed", str(DEPLOY_DIR), "HEAD"))
    for event, where, ref in heads:
        head = (await git(where, "rev-parse", ref) or "").strip()
        # the deployed checkout counts for this repository only if its head is a commit of it
        if not head or await git(repo, "cat-file", "-e", f"{head}^{{commit}}") is None:
            continue
        reached = set((await git(repo, "rev-list", "--max-count=3000", head) or "").split())
        key = f"{event}:{repo}"
        last = seen.get(key)
        new: str | None = ""
        if last and last != head:
            new = await git(repo, "rev-list", "--max-count=3000", f"{last}..{head}")
        done = await hygiene.apply_refs(
            db, state, event, head, [], repo, fresh=set((new or "").split()), reached=reached,
            remark=False, any_team=bool(live),
        )  # fmt: skip
        moved += done.moved
        seen[key] = head
    return moved


async def stale(db: Database, at: datetime) -> list[dict[str, str]]:
    """Open, unblocked cards unchanged for STALE_H while the assignee has been active since. Not one that rightly waits (hub.teams.waits)."""
    cut = _iso(at - timedelta(hours=STALE_H))
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.team_id, t.assignee_id, t.state, t.updated_at,"
        " (SELECT v.reviewer_id FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha='' ORDER BY v.verdict IS NOT NULL, v.seat"
        " LIMIT 1) AS reviewer"  # of two, one whose answer is missing
        " FROM tasks t JOIN teams m ON m.id=t.team_id"
        f" WHERE t.state IN ({','.join('?' * len(OPEN_STATES))}) AND t.assignee_id IS NOT NULL AND t.updated_at < ?"
        " AND m.status='running'"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
        " ORDER BY t.updated_at",
        (*OPEN_STATES, cut),
    )
    from hub.teams import waits  # lazy, as the others: it reads through the delivery modules

    active: dict[str, bool] = {}
    queue: dict[str, waits.Wait] | None = None
    out = []
    for r in rows:
        who = r["assignee_id"]
        if who not in active:
            active[who] = (await receipts.activity_at(db, who)) >= cut
        if queue is None:
            queue = waits.jobs()
        turn = r["reviewer"] if r["state"] == "review" and r["reviewer"] else who
        if active[who] and await waits.judge(db, turn, at, queue, r["id"]) is not None:
            out.append(
                {"id": r["id"], "team": r["team_id"], "agent": who, "since": r["updated_at"]}
            )
    return out


def _exists(home: str, path: str) -> bool:
    """Is `path` (relative to the team's folder, or absolute) a file INSIDE that folder? Existence only: nothing is read."""
    try:
        root = Path(home).resolve()
        full = (root / path).resolve()
        return full.is_relative_to(root) and full.is_file()
    except (OSError, ValueError):
        return False


async def deliverables(db: Database, task_id: str | None = None) -> list[dict[str, Any]]:
    """Cards in review whose work is a file, not commits (`deliverable: <path>` in the card or in its assignee's hand-in):
    ready to accept when the file is there. Nothing completes by itself: the lead or the owner accepts."""
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.team_id, t.assignee_id, m.body, g.home_dir FROM tasks t JOIN messages m ON m.id=t.message_id"
        " JOIN teams g ON g.id=t.team_id WHERE t.state='review' AND g.status IN ('running','paused') AND g.home_dir IS NOT NULL"
        " AND (? IS NULL OR t.message_id=?)",
        (task_id, task_id),
    )
    out = []
    for r in rows:
        notes = await db.fetchall(
            "SELECT json_extract(data,'$.note') AS note FROM messages WHERE kind='task_update' AND sender_id=?"
            " AND json_extract(data,'$.task')=? AND json_extract(data,'$.state')='review' ORDER BY rowid",
            (r["assignee_id"], r["id"]),
        )
        # the newest hand-in that names one wins over the card's own text
        named_in = [DELIVERABLE.findall(str(x["note"] or "")) for x in notes]
        found = next(
            (n for n in reversed(named_in) if n), DELIVERABLE.findall(str(r["body"] or ""))
        )
        if found:
            path = found[-1].strip()
            ready = await asyncio.to_thread(_exists, r["home_dir"], path)
            out.append({"id": r["id"], "team": r["team_id"], "path": path, "ready": ready})
    return out


async def _live_head(repo: str) -> str:
    """The commit that is live for `repo`: its live branch, else the deployed checkout when that is a checkout of it, else main."""
    if live := live_branch(repo):
        return (await git(repo, "rev-parse", live) or "").strip()
    if DEPLOY_DIR is not None and _checkouts([str(DEPLOY_DIR)]):
        head = (await git(str(DEPLOY_DIR), "rev-parse", "HEAD") or "").strip()
        if head and await git(repo, "cat-file", "-e", f"{head}^{{commit}}") is not None:
            return head
    return (await git(repo, "rev-parse", "main") or "").strip()


async def already_live(db: Database, watched: list[str]) -> list[dict[str, str]]:
    """Cards still in review whose every handed-in (or bound) commit is already live, whenever it got there. Flagged, never
    moved: the owner closes them. Not one whose reviewer asked for changes."""
    cards = await db.fetchall(
        "SELECT t.message_id AS id, t.team_id, t.assignee_id FROM tasks t JOIN teams g ON g.id=t.team_id"
        " WHERE t.state='review' AND g.status IN ('running','paused') AND NOT EXISTS (SELECT 1 FROM both_card_reviews v"
        " WHERE v.task_id=t.message_id AND v.sha='' AND v.verdict='CHANGES')"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
    )
    handed = await hygiene._handed_in(db, list(cards))  # noqa: SLF001
    heads = [(repo, head) for repo in watched if (head := await _live_head(repo))]
    out = []
    for card in cards:
        shas = handed.get(card["id"]) or []
        for repo, head in heads:
            if shas and all(
                [
                    await git(repo, "merge-base", "--is-ancestor", s, head) is not None
                    for s in shas[:10]
                ]
            ):
                out.append({"id": card["id"], "team": card["team_id"], "repo": Path(repo).name})
                break
    return out


async def sweep(db: Database, state: Any, at: datetime | None = None) -> dict[str, Any]:
    from hub.teams import coverage, derive, late

    at = at or datetime.now(UTC)
    began = time.monotonic()
    moved: list[str] = []
    seen: dict[str, str] = (await _kept(db) or {}).get("heads", {})
    for repo in await repos(db):
        await _follow_rebases(db, repo)
        moved += await _follow_git(db, state, repo, seen)
    moved += await derive.run(db, state)  # the backstop for a hook that did not run
    await late.unreviewed(
        db
    )  # what was finished since: did a review cover the commit that shipped?
    shas, said = await named(
        db
    )  # after the moves: their notes name nothing new, but a hand-in may just have arrived
    loose: list[dict[str, str]] = []
    outside: list[dict[str, str]] = []
    rows = await db.fetchall("SELECT patch_id FROM card_commits WHERE patch_id != ''")
    patches = {r["patch_id"] for r in rows}
    waived = 0  # `card: none (..)` on main in the last day: the way round, counted
    marks = await _since(db)
    if "" not in marks:  # the first run: what is already there is history
        marks[""] = _iso(at)
        async with db.write() as c:
            await _put(c, SINCE_KEY, marks)
    by_repo: dict[str, int] = {}
    await coverage.archive_dead(
        db
    )  # HUB-WAIT-METRICS: hub-made cards that can never complete (nothing live in their repo)
    for repo in await repos(db):
        name = Path(repo).name
        found = await unlinked(repo, shas, patches, marks.get(name) or marks[""])
        new = []
        if (
            derive.ON
        ):  # cards only for what landed since derive was switched on, never a week's backlog
            since_on = max(marks.get(name) or marks[""], await coverage.switched_on(db, _iso(at)))
            new = await unlinked(repo, shas, patches, since_on)
        if new and (made := await coverage.unlinked_cards(db, state, repo, new)):
            for card_id in made:
                moved += await derive.run(
                    db, state, card_id
                )  # already on main, perhaps already live
            found = await unlinked(
                repo, (await named(db))[0], patches, marks.get(name) or marks[""]
            )
        by_repo[name] = by_repo.get(name, 0) + len(found)
        outside += found
        bodies = await git(repo, "log", trunk(repo), "--since=1.day", "--format=%B%x1e") or ""
        waived += sum(1 for body in bodies.split("\x1e") if NO_CARD.search(body))
        loose += await loose_branches(db, repo, said, shas, at)
    snap = {
        "at": _iso(at), "unlinked": outside[:MAX_LISTED], "unlinked_n": len(outside), "unlinked_by_repo": by_repo, "waived": waived,
        "loose": loose, "coverage": await coverage.report(db),
        "stale": (await stale(db, at))[:MAX_LISTED], "deliverables": (await deliverables(db))[:MAX_LISTED], "landed": (await already_live(db, await repos(db)))[:MAX_LISTED], "moved": moved, "heads": seen, "ms": int((time.monotonic() - began) * 1000),
    }  # fmt: skip
    async with db.write() as c:
        await _put(c, STATE_KEY, snap)
    log.info(
        "pipeline truth sweep",
        extra={"ms": snap["ms"], "moved": len(moved), "unlinked": len(outside)},
    )
    return snap


# what a card listed in the snapshot must still be, when the snapshot is read minutes later
_LISTED = {"stale": OPEN_STATES, "landed": ("review",), "deliverables": ("review",)}


async def snapshot(db: Database) -> dict[str, Any] | None:
    """The last sweep, without the cards that were finished, parked, blocked or moved since: a list or a count of cards that need
    something never names one that does not."""
    snap = await _kept(db) if ON else None
    if snap is None or not (ids := {x["id"] for k in _LISTED for x in snap.get(k, [])}):
        return snap
    now_is = {
        r["id"]: r["state"]
        for r in await db.fetchall(
            "SELECT t.message_id AS id, t.state FROM tasks t LEFT JOIN teams g ON g.id=t.team_id WHERE t.message_id IN"
            " (SELECT value FROM json_each(?)) AND COALESCE(g.status, '') != 'archived' AND NOT EXISTS (SELECT 1 FROM task_blockers b"
            " WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)",
            (json.dumps(sorted(ids)),),
        )
    }
    for k, states in _LISTED.items():
        snap[k] = [x for x in snap.get(k, []) if now_is.get(x["id"]) in states]
    return snap


async def _kept(db: Database) -> dict[str, Any] | None:
    r = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (STATE_KEY,))
    return json.loads(r["value"]) if r else None


async def digest_line(db: Database, since: str) -> str:
    snap = await snapshot(db)
    if snap is None:
        return ""
    rows = await db.fetchall(
        "SELECT COALESCE(json_extract(detail,'$.by'),'') AS how, COUNT(*) AS n FROM audit_log WHERE action='task.stage'"
        " AND at >= ? GROUP BY how",
        (since,),
    )
    code = sum(r["n"] for r in rows if r["how"] == "git")
    hand = sum(r["n"] for r in rows if r["how"] != "git")
    return (
        f"pipeline: {snap['unlinked_n']} unlinked commits, {len(snap['stale'])} stale cards,"
        f" cards moved by code {code} / by hand {hand}"
        + (f", {len(snap['landed'])} live but still in review" if snap.get("landed") else "")
        + (f", {snap['waived']} commits waved through (card: none)" if snap.get("waived") else "")
        + (
            f", git hooks missing in {', '.join(c['missing'][:5])}"
            if (c := snap.get("coverage") or {}).get("missing")
            else ""
        )
        + (
            f", {len(c['unwatched'])} repositories in use are not watched"
            if c.get("unwatched")
            else ""
        )
        + "".join(
            f"\n  to watch (in the agent-infra checkout): {line}" for line in c.get("watch", [])
        )
    )


async def settle(db: Database, state: Any, actor: str, task_id: str, action: str) -> bool:
    """The owner's Close or Park of a stale card (Close completes it; Park puts it aside in the backlog until a date), or Accept of a
    deliverable that is there."""
    new = {"close": "completed", "park": "submitted", "accept": "completed"}[action]
    note = {"close": "closed as stale", "accept": "deliverable accepted"}.get(action, "")
    if action == "accept" and not any(d["ready"] for d in await deliverables(db, task_id)):
        return False  # not in review, or the file is not there (any more)
    from hub.teams import blockers, derive

    if derive.ON and task_id in await derive.parents(db):
        return False  # its children decide
    async with db.write() as c:
        async with c.execute(
            "SELECT t.message_id, t.state, t.team_id, t.assignee_id, m.lead_agent_id AS lead FROM tasks t LEFT JOIN teams m ON m.id=t.team_id"
            " WHERE t.message_id=? AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)",
            (task_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None or row["state"] not in OPEN_STATES:
            return False  # gone, moved on, or blocked since the list was drawn
        if action == "park":  # as every other parking: until a date, on the lead
            until = _iso(datetime.now(UTC) + timedelta(days=blockers.PARK_DAYS))
            posted = await blockers.park_in(c, row, row["lead"], actor, "stale", until)
            assert posted is not None  # read in this transaction
        else:
            await c.execute(
                "UPDATE tasks SET state=?, updated_at=? WHERE message_id=?", (new, now(), task_id)
            )
            await audit(
                c, actor, "task.stage", task_id, {"from": row["state"], "to": new, "note": note}
            )
            posted = await dtasks._record_update(c, task_id, actor, new, note, None)  # noqa: SLF001
        # it leaves the stale list at once, not at the next sweep
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (STATE_KEY,)) as cur:
            kept = await cur.fetchone()
        if kept:
            snap = json.loads(kept["value"])
            for listed in ("stale", "deliverables", "landed"):
                snap[listed] = [x for x in snap.get(listed, []) if x["id"] != task_id]
            await c.execute(
                "UPDATE hub_state SET value=? WHERE key=?", (json.dumps(snap), STATE_KEY)
            )
    if state is not None:
        await dtasks._announce(db, state.notifier, actor, posted)  # noqa: SLF001
        stage = "complete" if new == "completed" else "backlog"
        await cm.emit(
            state, db, "task.stage",
            {"task_id": task_id, "team_id": row["team_id"], "stage": stage, "from_stage": None,
             "assignee_id": row["assignee_id"]},
            row["team_id"],
        )  # fmt: skip
    return True


async def loop(db: Database, state: Any, every_s: float = EVERY_S) -> None:
    while True:
        try:
            await sweep(db, state)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("pipeline truth sweep failed")
        await asyncio.sleep(every_s)
