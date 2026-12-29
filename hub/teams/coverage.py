"""PIPELINE-DERIVE step 8: work lands on the board even when a machine was never set up for it.

Hooks: a watched repository without the pipeline git hooks is listed (the digest and the team page say so); sessions report the
repository they start in and install the hooks there if the hub watches it. A reported path is never read by the hub itself: git
runs only in the teams' folders and HUB_PIPELINE_REPOS.

No hook needed: with derive on, a commit on main that no card covers gets a card of its own, "Unlinked: <subject>", bound to that
commit, so derive moves it like any other. It is given to the member whose branch was merged, else the one whose session made the
commit, else nobody. Never by git author. Nobody is woken."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.limits import Limits, get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import derive, truth

HOOKS = ("post-merge", "post-commit", "commit-msg")
MARK = "installed by scripts/install-git-hooks.sh"
MAX_NEW = 10  # per repository and pass
KEEP_DAYS = 14  # a repository no session has started in for this long is forgotten
THROWAWAY = (  # temporary folders: a clone there is never kept
    "/tmp/", "/private/tmp/", "/var/tmp/", "/private/var/tmp/", "/var/folders/", "/private/var/folders/",
)  # fmt: skip
ON_KEY = "pipeline_derive_on"  # hub_state: when derive was first on


def this_machine() -> str:
    """As the plugin names the machine a session runs on."""
    raw = os.environ.get("HUB_MACHINE", "").strip() or socket.gethostname().split(".")[0]
    return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:24] or "machine"


async def switched_on(db: Database, at: str) -> str:
    """When derive was switched on: kept from the first time it is asked, and then taken from the first move derive ever logged
    (it may have been on for a while), else `at`. Work from before that gets no card."""
    r = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (ON_KEY,))
    if r:
        return json.loads(r["value"])
    first = await db.fetchone(
        "SELECT MIN(at) AS at FROM audit_log WHERE action='task.stage' AND agent_id='system'"
        " AND json_extract(detail,'$.note') LIKE 'auto: %'"
    )
    since = (first["at"] if first else None) or at
    async with db.write() as c:
        await truth._put(c, ON_KEY, since)  # noqa: SLF001
    return since


# a reported path and branch end up in a command a person copies: nothing a shell or the setting's syntax would read otherwise
PATH_OK = re.compile(r"/[A-Za-z0-9._+ /-]{1,399}")
BRANCH_OK = re.compile(r"[A-Za-z0-9._/-]{1,80}")
PROD_ENV = '"$HOME/Library/Application Support/agent-infra/prod.env"'
SYSTEM = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")


async def hooks_missing(repo: str) -> bool:
    """Is any of the pipeline hooks not there? Looks where git runs them from and the installer writes them (core.hooksPath
    included). Only for a repository the hub watches (git runs in it); the hook files are read, never executed."""
    found = await truth.git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    folder = Path((found or "").strip() or Path(repo) / ".git" / "hooks")
    for name in HOOKS:
        try:
            if MARK not in (folder / name).read_text(errors="replace")[:4000]:
                return True
        except OSError:
            return True
    return False


async def register(
    db: Database, agent_id: str, repo: str, hooks: str, machine: str, branch: str = ""
) -> dict[str, Any]:
    """A session says which repository it started in and whether the hooks are there. `watched` tells it whether to install them."""
    repo = repo.rstrip("/")
    if not PATH_OK.fullmatch(repo) or hooks not in ("ok", "missing"):
        raise HubError(422, "repo is an absolute path of plain characters; hooks is ok or missing")
    branch = branch if BRANCH_OK.fullmatch(branch) else ""
    if repo.startswith(THROWAWAY):
        return {"watched": False}  # a temporary clone is not kept, or named for ever
    async with db.write() as c:
        await c.execute(
            "INSERT INTO pipeline_repos(repo, machine, branch, agent_id, hooks, at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(repo, machine) DO UPDATE SET branch=excluded.branch, agent_id=excluded.agent_id, hooks=excluded.hooks,"
            " at=excluded.at",
            (repo, machine[:64], branch, agent_id, hooks, now()),
        )
    return {
        "watched": derive.ON and repo in await truth.repos(db)
    }  # off: nothing is installed anywhere


async def committed_by(db: Database, agent_id: str, sha: str) -> None:
    """A commit, as the git hook of that member's session reports it. The first report stands."""
    async with db.write() as c:
        await c.execute(
            "INSERT INTO commit_agents(sha, agent_id, at) VALUES (?,?,?) ON CONFLICT(sha) DO NOTHING",
            (sha, agent_id, now()),
        )


def watch_command(repo: str, branch: str) -> str:
    """The one line that adds `repo` to HUB_PIPELINE_REPOS (the last line of a key wins in prod.env), keeping what is there."""
    entries = [e.strip() for e in truth.EXTRA_SETTING.split(",") if e.strip()]
    value = ",".join([*entries, f"{repo}:{branch or 'main'}"])
    line = shlex.quote("HUB_PIPELINE_REPOS=" + value)
    # on its own line even when the file does not end with a newline (blank lines are skipped)
    return f"printf '\\n%s\\n' {line} >> {PROD_ENV} && scripts/prod.sh restart hub"


async def _expire(db: Database) -> None:
    """Forget a repository nobody has started a session in for KEEP_DAYS, a temporary one, and one on this machine whose folder
    is gone (another machine's folders cannot be looked at: those go by age)."""
    old = (
        (datetime.now(UTC) - timedelta(days=KEEP_DAYS))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    gone = []
    for r in await db.fetchall("SELECT repo, machine, at FROM pipeline_repos"):
        here = r["machine"] == this_machine()
        if (
            r["at"] < old
            or r["repo"].startswith(THROWAWAY)
            or (here and not await asyncio.to_thread(os.path.isdir, r["repo"]))
        ):
            gone.append((r["repo"], r["machine"], r["at"]))
    if gone:
        async with db.write() as c:
            await c.executemany(  # not one where a session was started since it was read
                "DELETE FROM pipeline_repos WHERE repo=? AND machine=? AND at=?", gone
            )


async def report(db: Database) -> dict[str, list[str]]:
    """{"missing": repositories lacking hooks, "unwatched": repositories sessions work in that the hub does not watch, "watch": how
    to watch each of those that is on this machine}. Nothing while derive is off."""
    if not derive.ON:
        return {}
    watched = await truth.repos(db)
    await _expire(db)
    rows = await db.fetchall(
        "SELECT repo, machine, branch, hooks FROM pipeline_repos ORDER BY repo, machine"
    )
    missing = [Path(r).name for r in watched if await hooks_missing(r)]
    missing += [
        f"{Path(r['repo']).name} ({r['machine'] or 'unknown machine'})"
        for r in rows
        if r["hooks"] == "missing" and r["repo"] not in watched
    ]
    unwatched = {r["repo"]: r for r in rows if r["repo"] not in watched}
    watch = []
    for repo, r in list(unwatched.items())[:3]:
        here = await asyncio.to_thread(os.path.isdir, os.path.join(repo, ".git"))
        watch.append(
            watch_command(repo, r["branch"])
            if here
            else f"{repo} is on {r['machine'] or 'another machine'}"
        )
    return {"missing": missing[:20], "unwatched": list(unwatched)[:20], "watch": watch}


async def _owner_of(db: Database, repo: str, head: str) -> tuple[str, list[str]]:
    """(the member this piece of work is given to, or "", the commits it brought) for a first-parent commit of main."""
    line = (await truth.git(repo, "rev-list", "--parents", "-n1", head) or "").split()
    parents = line[1:]
    brought = (
        (
            await truth.git(repo, "rev-list", "--max-count=100", f"{parents[0]}..{head}") or ""
        ).split()
        if parents
        else [head]
    )
    tips = parents[1:2] + brought
    for sha in (
        tips
    ):  # the branch that was merged (its tip is the second parent), then any bound commit in it
        r = await db.fetchone(
            "SELECT agent_id FROM card_branches WHERE tip=? ORDER BY updated_at DESC LIMIT 1",
            (sha,),
        )
        if r and r["agent_id"] != "system":
            return r["agent_id"], brought
    for sha in [head, *brought]:  # the session that made the commit
        r = await db.fetchone("SELECT agent_id FROM commit_agents WHERE sha=?", (sha,))
        if r:
            return r["agent_id"], brought
    return "", brought


async def _team(db: Database, repo: str, agent_id: str) -> Any:
    teams = await db.fetchall(
        "SELECT * FROM teams WHERE status IN ('running','paused') AND room_id IS NOT NULL ORDER BY id"
    )
    for t in teams:
        if t["home_dir"] and os.path.realpath(os.path.expanduser(t["home_dir"])) == repo:  # noqa: ASYNC240
            return t
    for t in teams:  # a repository that is no team's folder: the team of whoever did the work
        if agent_id and await cm.member_of(db, t["id"], agent_id):
            return t
    last = await db.fetchone(  # else the team whose cards were last bound there
        "SELECT k.team_id FROM card_branches b JOIN tasks k ON k.message_id=b.task_id WHERE b.repo=? ORDER BY b.updated_at DESC LIMIT 1",
        (repo,),
    )
    return next((t for t in teams if last and t["id"] == last["team_id"]), None)


async def _add(
    db: Database, state: Any, repo: str, head: str, title: str, details: str
) -> str | None:
    agent, _ = await _owner_of(db, repo, head)
    team = await _team(db, repo, agent)
    if team is None:
        return None
    if agent and not await cm.member_of(db, team["id"], agent):
        agent = ""
    async with db.write() as c:
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member',?) ON CONFLICT(room_id, agent_id) DO NOTHING",
            (team["room_id"], SYSTEM.agent_id, now()),
        )
    # sent without a mention and without notify_committed: a card made by code wakes nobody. The message is the hub's own words
    # only: the commit's subject (an agent wrote it) is the card's title and nothing else
    said = f"Unlinked work on main: commit {head[:12]}"
    sent = await messages.send_message(
        db, SYSTEM, team["room_id"], f"{said}\n\n{details}", data={"task": {"title": said, "spec": details, "inputs": []}},
        kind="task", task=True, limits=get_limits(state) if state is not None else Limits(),
        # one card per commit, also when two passes find it at the same moment or one was cut short here
        client_msg_id=f"unlinked:{hashlib.sha256(repo.encode()).hexdigest()[:12]}:{head}",
    )  # fmt: skip
    ts = now()
    async with db.write() as c:
        if await db.fetchone("SELECT 1 FROM card_branches WHERE task_id=?", (sent["id"],)):
            return None  # the other pass has done it
        await c.execute(
            "UPDATE tasks SET team_id=?, title=?, assignee_id=? WHERE message_id=?",
            (team["id"], title, agent or None, sent["id"]),
        )
        await c.execute(
            "INSERT OR REPLACE INTO card_branches(repo, branch, task_id, agent_id, tip, updated_at, worked_tip)"
            " VALUES (?,?,?,?,?,?,?)",
            (repo, f"unlinked-{head[:12]}", sent["id"], agent or "system", head, ts, head),
        )
        await audit(
            c,
            "system",
            "task.add",
            sent["id"],
            {"team": team["id"], "assignee": agent or None, "unlinked": head[:12]},
        )
    return sent["id"]


async def unlinked_cards(
    db: Database, state: Any, repo: str, found: list[dict[str, str]]
) -> list[str]:
    """A card for each piece of work on main of `repo` that truth.unlinked() found. Returns the new card ids. Once a card names
    the commit it is no longer found, so this repeats nothing."""
    if await Limits.is_paused(db):
        return []
    if not await _can_complete(repo):
        return []  # HUB-WAIT-METRICS: a card made here could only sit in review for ever (nothing is live to complete it)
    made = []
    for u in found[::-1][:MAX_NEW]:  # oldest first
        head = (
            await truth.git(repo, "rev-parse", "--verify", "--quiet", f"{u['sha']}^{{commit}}")
            or ""
        ).strip()
        if not head or await db.fetchone(
            "SELECT 1 FROM card_branches WHERE repo=? AND tip=? AND task_id IS NOT NULL",
            (repo, head),
        ):
            continue
        subject = " ".join("".join(ch if ch.isprintable() else " " for ch in u["subject"]).split())
        title = f'Unlinked: "{subject[:48].strip()}"'
        details = f"Commit {head[:12]} on main of {Path(repo).name} named no card. Made by the hub; it moves with that commit."
        try:
            card = await _add(db, state, repo, head, title, details)
        except HubError:
            cm.log.warning(
                "unlinked card not made", extra={"repo": Path(repo).name, "sha": head[:12]}
            )
            continue
        if card:
            made.append(card)
    return made


async def _liveness(repo: str) -> bool | None:
    """True: something is live in `repo` (a live branch, or the deployed checkout). False: the repository is readable (main
    resolves) and nothing is live. None: git did not answer, so nothing is known. Derive never completes a card of a repository
    with nothing live, so its cards would pile up in review (ULM: 125)."""
    head = await derive.heads(repo)
    if head is None:
        return None
    return bool(head.live)


async def _can_complete(repo: str) -> bool:
    return await _liveness(repo) is True


DEAD_KEY = "unlinked-dead:"  # hub_state: how many sweeps in a row found nothing live in this (readable) repository


async def _dead_twice(db: Database, repo: str, state: bool | None) -> bool:
    """One sweep that sees nothing live is not enough (a deploy being checked, a git that did not answer): archive only after two in
    a row. Any other answer starts the count again."""
    key = DEAD_KEY + repo
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    seen = int(row["value"]) if row and str(row["value"]).isdigit() else 0
    n = seen + 1 if state is False else 0
    if n != seen:
        async with db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(n), now()),
            )
    return n >= 2


async def archive_dead(db: Database) -> list[str]:
    """Tidy the cards the hub itself made (its own message, branch `unlinked-<sha>`) that wait in review in a repository where nothing
    is live, on two sweeps in a row while git answers: archived (state canceled, noted), never deleted. Returns their ids. Idempotent;
    a card made by a person or an agent, or one a verdict touched, is left alone whatever its branch is called."""
    rows = await db.fetchall(
        "SELECT DISTINCT t.message_id AS id, t.team_id, b.repo FROM tasks t JOIN card_branches b ON b.task_id=t.message_id"
        " JOIN messages m ON m.id=t.message_id AND m.sender_id='system'"
        " WHERE t.state='review' AND b.branch LIKE 'unlinked-%' AND NOT EXISTS (SELECT 1 FROM both_card_reviews r WHERE r.task_id=t.message_id)"
        " AND NOT EXISTS (SELECT 1 FROM card_branches o WHERE o.task_id=t.message_id AND o.branch NOT LIKE 'unlinked-%')"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers w WHERE w.task_id=t.message_id AND w.resolved_at IS NULL)"
    )
    repos = {r["repo"] for r in rows}
    ripe = {repo: await _dead_twice(db, repo, await _liveness(repo)) for repo in sorted(repos)}
    out = []
    for r in rows:
        if not ripe[r["repo"]]:
            continue
        note = "archived: made by the hub for a commit in a repository with no live branch or deploy, so it could never complete"
        async with db.write() as c:
            cur = await c.execute(  # still untouched: a verdict or a blocker that came meanwhile keeps it
                "UPDATE tasks SET state='canceled', updated_at=? WHERE message_id=? AND state='review'"
                " AND NOT EXISTS (SELECT 1 FROM both_card_reviews r WHERE r.task_id=message_id)"
                " AND NOT EXISTS (SELECT 1 FROM task_blockers w WHERE w.task_id=message_id AND w.resolved_at IS NULL)",
                (now(), r["id"]),
            )
            if cur.rowcount != 1:
                continue
            await audit(
                c,
                "system",
                "task.stage",
                r["id"],
                {"from": "review", "to": "canceled", "note": note, "by": "archive"},
            )
            await dtasks._record_update(c, r["id"], "system", "canceled", note, None)  # noqa: SLF001
        out.append(r["id"])
    return out
