"""merge -> make check -> deploy, the lead's sequence. The check is skipped, and the step line says so, when the merged tree is exactly
one a full `make check` already passed (agent-job remembers it by git tree hash) or when the merge changed only docs (every path under docs/, adr/, research/, audit/ or board/: a *.md elsewhere is runtime).
It only moves forward: a conflicting merge is aborted, and after a failed
check or deploy it stops and says what is on main and what is live. Nothing is reset, forced or retried. After a full success
the worktree whose head was shipped is removed, if removing it loses nothing.
`check: after` (low_risk.py says when it is allowed) turns the order round: merge, `make handin` and the change's own tests,
deploy, then the full check on that tree at once. It needs main to be exactly what is live, since a deploy takes all of main and
only this change is judged. A red check puts the card back, tells the team and deploys the sha that was
live before, once, if nothing newer went live since; main is never reset: the repair is a revert commit. One such release at a
time: ship-after.json in the git folder holds until its check, or one of a later tree, is green.
SHIP_BETWEEN=1 (between.py) lets small ones go between two big releases instead: the turn is given back as soon as one is live.
After the check and before the deploy it tells the hub, which records the ship as the lead's review of the card ("reviewed by shipping"),
so that the deploy completes the card. The hub decides whether it counts; no answer from it ever stops a ship."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import between  # this folder's own files, so the approval hash covers them
import low_risk
import turn
import worktrees

# the check and the deploy get neither the runner's import path (the tests could import another checkout's code) nor the
# caller's hub token and session; the merge keeps them, for its git hooks
NOT_FOR_STEPS = (
    "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "HUB_TOKEN", "HUB_TOKEN_FILE", "CLAUDE_CODE_SESSION_ID", "NEO4J_TEST_URI",
    "FOUNDRY_SCRIPTS", "FOUNDRY_STATE",
)  # fmt: skip


class Stop(Exception):
    pass


def _git(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def _out(repo: str, *args: str) -> str:
    done = _git(repo, *args)
    if done.returncode:
        raise Stop(f"git {args[0]} failed: {done.stderr.strip()[:200]}")
    return done.stdout.strip()


def _job(repo: str, kind: str, command: list[str]) -> list[str]:
    queue = Path(repo, ".agent-team", "bin", "agent-job")
    return [str(queue), kind, "--", *command] if queue.is_file() else command


def _step(
    repo: str, kind: str, command: list[str], log: Path, at: str = "", until: float | None = None
) -> bool:
    """`at`: run it in this worktree of the repository. `until`: not longer than that, nor RUN_S of running (_in_its_time); then it
    is ended."""
    env = {k: v for k, v in os.environ.items() if k not in NOT_FOR_STEPS}
    env["JARVIS_MUTE"] = "1"
    # agent-job still records the step's exit for the caller's session, which the step itself does not get. Only a copy of
    # agent-job that knows the variable (and so removes it) is given it: an older one would pass it on to the step
    env.pop("AGENT_JOBS_SESSION", None)
    argv = _job(repo, kind, command)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid and argv != command and "AGENT_JOBS_SESSION" in Path(argv[0]).read_text():
        env["AGENT_JOBS_SESSION"] = sid
    with log.open("w") as out:
        job = subprocess.Popen(argv, cwd=at or repo, env=env, stdout=out, stderr=subprocess.STDOUT)
        try:
            return (job.wait() if until is None else _in_its_time(job, argv, until)) == 0
        except (TimeoutError, NotRun):
            job.terminate()  # agent-job ends what it started
            with contextlib.suppress(subprocess.TimeoutExpired):
                job.wait(30)
            raise


class NotRun(Exception):
    """The check had no fair try: this says nothing about what it was to check."""


# none of these is the check's answer, for `make` itself says 2 when it is red: the job line ended it at its time limit (124),
# or it could not start (127), was interrupted (130), killed (137) or terminated (143)
ENDED = (124, 127, 130, 137, 143)


def _look_s() -> float:
    return min(5.0, between.WAIT_S / 5 + 0.1)


def _in_its_time(job: subprocess.Popen[bytes], argv: list[str], until: float) -> int:
    """Its exit. TimeoutError when it ran for RUN_S; NotRun when `until` came first or somebody ended it. The wait for a place in the line of jobs is
    not running: agent-job says when a job got its place."""
    started = 0.0 if argv[0].endswith("agent-job") else time.time()
    while True:
        now = time.time()
        if started and now - started >= between.RUN_S:
            raise TimeoutError
        if now >= until:
            raise NotRun(
                "it was still running when this ship's time was over, so it was ended"
                if started
                else "it waited in the line of jobs until this ship's time was over"
            )
        with contextlib.suppress(subprocess.TimeoutExpired):
            rc = job.wait(max(0.1, min(_look_s(), until - now)))
            if rc == 124:
                raise NotRun("the job line ended it at its time limit")
            if rc < 0 or rc in ENDED:
                raise NotRun("it was ended from outside, or could not start")
            return rc
        started = started or _started(argv[0], job.pid)


def _started(agent_job: str, pid: int) -> float:
    """When this job got its place; 0 while it waits, or when that cannot be asked."""
    try:
        done = subprocess.run(
            [agent_job, "status", "--json"], capture_output=True, text=True, timeout=20, check=False
        )
        lanes = [x for x in json.loads(done.stdout).values() if isinstance(x, dict)]
        return next(
            float(s["since"]) for x in lanes for s in x.get("slots") or [] if s.get("pid") == pid
        )
    except (OSError, ValueError, TypeError, KeyError, StopIteration, AttributeError, subprocess.TimeoutExpired):  # fmt: skip
        return 0.0


def _agent_job(repo: str) -> list[str] | None:
    """The agent-job to ask about passed trees: the repo's team copy, else the checkout's own file; None when there is neither."""
    for path in (Path(repo, ".agent-team", "bin", "agent-job"), Path(repo, "hub_teams", "jobs.py")):
        if path.is_file():
            return [sys.executable, str(path)]
    return None


def _green(repo: str, tree: str) -> str | None:
    """Who and when, if this exact tree already passed a full check; None when unknown, older tool, or not recorded."""
    argv = _agent_job(repo)
    if argv is None:
        return None
    try:
        done = subprocess.run(
            [*argv, "pass", "check", tree], capture_output=True, text=True, timeout=20, check=False
        )
        got = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if not isinstance(got, dict):
        return None
    return f"by {got.get('who', '?')} in {got.get('where', '?')}"


DOC_DIRS = ("docs/", "adr/", "research/", "audit/", "board/")


def _docs_only(repo: str, head: str) -> bool:
    """The merge changed docs only: every path is under docs/, adr/, research/, audit/ or board/. A Markdown file anywhere else is
    RUNTIME (plugin skills/*/SKILL.md served over MCP, templates/*.md parsed by tests, a live prompt such as integrations/librarian/
    CLAUDE.md, CLAUDE.md itself) and is checked. An empty change is not docs-only."""
    done = _git(repo, "diff", "--name-only", f"{head}^1", head)
    names = [n for n in done.stdout.splitlines() if n]
    return done.returncode == 0 and bool(names) and all(n.startswith(DOC_DIRS) for n in names)


def _tidy(repo: str, sha: str) -> list[str]:
    """Remove the card's worktree: the one whose head is the shipped commit. Never a failure of the ship itself."""
    try:
        found = worktrees.listed(Path(repo))
        mine = [w for w in found if w.head == sha]
        busy = worktrees.busy_paths() if mine else set()
        out = []
        for wt in mine:
            why = worktrees.kept_because(wt, found, busy) or worktrees.remove(Path(repo), wt)
            out.append(f"kept worktree {wt.path.name}: {why}" if why else f"removed worktree {wt.path.name}")  # fmt: skip
        return out
    except OSError as e:
        return [f"worktree cleanup skipped: {str(e)[:120]}"]


def _reviewed(card: str, sha: str) -> str:
    """What the hub says about the ship as a review of the card. Never a failure of the ship: a hub that is older, down or refuses is
    named, and the card then waits for its reviewer as before."""
    try:
        from hubkit import ApiError, Hub

        try:
            got = Hub().request("POST", f"/v1/tasks/{card}/shipped", {"sha": sha})
            return f"card: {got['line']}"
        except ApiError as e:
            detail = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
            why = str(detail or f"it answered {e.status}")[:200]
            if e.status == 404 and why == "Not Found":
                why = "this hub does not record it yet"
            elif e.status == 0:
                why = "the hub did not answer"
    except Exception as e:  # noqa: BLE001  the work is merged and checked: nothing here may stop the deploy
        why = f"no usable answer ({type(e).__name__})"
    return f"card: not recorded as reviewed by shipping: {why}. If a review was asked for, it still needs that verdict"


AFTER = "ship-after.json"  # in the git folder: the release that is live and whose full check is not green yet


def _held(repo: str, state: Path) -> str:
    """Why an earlier `check: after` release still holds; "" and the file gone when a full check has passed since."""
    try:
        got = json.loads(state.read_text())
        head, pid, red = str(got["head"]), int(got["pid"]), bool(got.get("red"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError):
        return f"{state} cannot be read: look at it, then remove it"
    if not red and _alive(pid):
        return f"a quick release is still running ({head[:12] or 'being tested'}, pid {pid})"
    if _green(repo, _out(repo, "rev-parse", "HEAD^{tree}")):
        state.unlink(missing_ok=True)
        return ""
    what = "failed" if red else "never finished"
    return f"the full check of {head[:12]} {what}: repair main (a revert commit) and ship that the usual way"


def _claim(state: Path, card: str) -> None:
    """Before the merge, and only one ship gets it."""
    try:
        with state.open("x") as out:
            out.write(json.dumps({"head": "", "card": card, "pid": os.getpid()}))
    except FileExistsError:
        raise Stop("another quick release started just now") from None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _deploy_dir() -> Path:
    """Where production runs from, as scripts/prod.sh finds it."""
    data = os.environ.get("AGENT_INFRA_DATA") or str(
        Path.home() / "Library/Application Support/agent-infra"
    )
    return Path(os.environ.get("AGENT_INFRA_DEPLOY") or f"{data}/deploy")


def _live() -> str:
    """The deployed commit; "" when it cannot be told."""
    where = _deploy_dir()
    if not (where / ".git").exists():
        return ""
    done = _git(str(where), "rev-parse", "HEAD")
    return done.stdout.strip() if done.returncode == 0 else ""


def _reviews(card: str) -> list[dict[str, Any]]:
    try:
        from hubkit import Hub

        got = Hub().request("GET", f"/v1/tasks/{card}/reviews")
        return [r for r in got["reviews"] if isinstance(r, dict)]
    except Exception as e:  # noqa: BLE001  no answer is no approval
        raise Stop(f"the hub did not say who approved the card ({type(e).__name__})") from None


TOLD = "told the team room"


def _me(hub: Any) -> tuple[str, str]:
    """(who ships, the team they lead)."""
    me = hub.me()["agent_id"]
    return me, next(t["id"] for t in hub.teams() if t.get("lead_agent_id") == me)


def _say_red(cards: list[str], line: str) -> list[str]:
    """The cards go back to work and the team is told. Each is tried; what did not go through is said."""
    out = []
    try:
        from hubkit import ApiError, Hub

        hub = Hub()
        me = team = ""
        with contextlib.suppress(Exception):  # the cards go back even so
            me, team = _me(hub)
        for card in cards:
            which = f"card {card}" if len(cards) > 1 else "card"
            try:
                hub.move(card, "in_progress", note=line[:2000])
                out.append(f"{which}: back to in progress")
            except Exception as e:  # noqa: BLE001
                said = f"{which} NOT moved back ({str(e)[:120]}): move it yourself"
                if isinstance(e, ApiError) and e.status == 409 and team:
                    # going live completed it, and a complete card takes no more work
                    with contextlib.suppress(Exception):
                        title = f"Taken back, full check red: {card}"
                        new = hub.add_task(team, title, line[:2000], me)
                        said = f"{which} is complete: its repair is card {new.get('id', '?')}"
                out.append(said)
        hub.send(f"#team-{team}", line, mentions=[me])
        out.append(TOLD)
    except Exception as e:  # noqa: BLE001
        out.append(f"nobody was told ({type(e).__name__}): tell the lead yourself")
    return out


def _after_red(
    repo: str, card: str, head: str, before: str, log: Path, logs: Path
) -> tuple[str, list[str]]:
    """The full check failed with `head` live. Back to `before` once, only while `head` is still what runs."""
    steps = []
    live = _live()
    if not before:
        back = "NOT rolled back: the sha that was live before is not known"
    elif live != head:
        back = f"NOT rolled back: {live[:12] or 'something unknown'} is live now, not {head[:12]}"
    elif _step(repo, "deploy", ["./scripts/prod.sh", "deploy", before], logs / "ship-rollback.log"):
        back = f"rolled back: {before[:12]} is live again"
    else:
        back = f"ROLLBACK FAILED ({logs / 'ship-rollback.log'}): look before doing anything"
    line = (
        f"FULL CHECK RED after deploy: card {card}, {head[:12]} ({log}). {back}. Previous sha: {before or 'unknown'}."
        " main still has the change: repair it with a revert commit."
    )
    steps += _say_red([card], line)
    return line, steps


# ------------------------------------------------------------------------------- small ones between two releases (between.py)
def _tree(repo: str, sha: str) -> str:
    return _out(repo, "rev-parse", f"{sha}^{{tree}}")


def _book(book: between.Book) -> dict[str, Any] | None:
    try:
        return book.read()
    except between.Unreadable as e:
        raise Stop(str(e)) from None


def _only_small(repo: str, sha: str, main: str, got: dict[str, Any] | None) -> bool:
    """A full check passed for `sha` by itself, and all that came onto main since it was taken from there are small ones that are
    live and written down."""
    if not got or got.get("red"):
        return False
    base = _git(repo, "merge-base", sha, main).stdout.strip()
    came = (
        _git(repo, "rev-list", "--first-parent", f"{base}..{main}").stdout.split() if base else []
    )
    return (
        bool(came)
        and set(came) <= {s["head"] for s in got["small"]}
        and _green(repo, _tree(repo, sha)) is not None
    )


def _own_check(repo: str, head: str, logs: Path, until: float) -> tuple[bool | None, str]:
    """The full check of `head` in a worktree of its own: (True green, False red, None no answer, what to say). NotRun: it had no
    fair try."""
    wt, log = Path(f"{repo}-wt", f"ship-check-{head[:12]}-{os.getpid()}"), logs / "ship-check.log"
    made = _git(repo, "worktree", "add", "--detach", str(wt), head)
    if made.returncode:
        raise NotRun(f"no worktree for it: {made.stderr.strip()[-200:]}")
    try:
        return _step(repo, "test", ["make", "check"], log, str(wt), until), str(log)
    except TimeoutError:
        return None, f"the full check ran for {between.RUN_S / 60:.0f} minutes without an answer"
    finally:
        _git(repo, "worktree", "remove", "--force", str(wt))  # made here, for this check only


def _take_back(repo: str, book: between.Book, why: str, logs: Path) -> tuple[str, list[str]]:
    """Their full check is red, or did not come: back to what was live before them, once, while one of them is still what runs."""
    with book.locked():
        got = _book(book)
        if got is None:
            return "", []
        if got.get("red"):
            return "the small ones were taken back already", []
        before, live = got["before"], _live()
        book.write(got | {"red": True, "red_at": time.time()})
        if live not in got["heads"]:
            back = f"NOT rolled back: {live[:12] or 'something unknown'} is live now"
        elif _step(
            repo, "deploy", ["./scripts/prod.sh", "deploy", before], logs / "ship-rollback.log"
        ):
            back = f"rolled back: {before[:12]} is live again"
        else:
            back = f"ROLLBACK FAILED ({logs / 'ship-rollback.log'}): look before doing anything"
    line = (
        f"{why}: {got['heads'][-1][:12]}, small cards {', '.join(between.cards(got))}. {back}."
        " main still has them: repair it with a revert commit."
    )
    said = _say_red(between.cards(got), line)
    if TOLD in said:  # else the supervisor tells the lead
        with book.locked():
            if (got := _book(book)) and got.get("red"):
                book.write(got | {"told": True})
    return line, said


def _not_checked(repo: str, head: str, book: between.Book, why: str) -> list[str]:
    """Their own check had no fair try. They stay live, and the lead is told what to do."""
    with book.locked():
        got = _book(book)
        if got is None:
            return ["full check passed with a later release"]
        if got.get("red"):
            raise Stop("the small ones were taken back: their full check is red")
        if got["heads"][-1] != head:
            return ["full check: comes with the one that went live after it"]
        book.write(got | {"checker": 0})
    line = (
        f"NO FULL CHECK yet: {head[:12]} is live, small cards {', '.join(between.cards(got))}, and their full check has no result"
        f" ({why}). Nothing was taken back: they stay live, unchecked, until a full check of main is run. Run `make check` on"
        f" main. Green: the next ship closes this. Red: deploy {got['before'][:12]}, which was live before them, and send the"
        " cards back."
    )
    try:
        from hubkit import Hub

        hub = Hub()
        me, team = _me(hub)
        hub.send(f"#team-{team}", line, mentions=[me])
        said = TOLD
    except Exception as e:  # noqa: BLE001
        said = f"nobody was told ({type(e).__name__}): tell the lead yourself"
    raise Stop(f"{line} | {said}")


def _follow(
    repo: str, head: str, book: between.Book, logs: Path, until: float, now: bool = False
) -> list[str]:
    """`head` is live without a full check. Wait for a release to check it too; when none comes, check it here. Stop when it is not
    green in time. `now`: do not wait for a release."""
    start = time.time()
    while True:
        with book.locked():
            got = _book(book)
            if got is None:
                return ["full check passed with a later release"]
            if got.get("red"):
                raise Stop("the small ones were taken back: their full check is red")
            if got["heads"][-1] != head:
                return ["full check: comes with the one that went live after it"]
            if _green(repo, _tree(repo, head)) is not None:
                book.write(None)
                return ["check passed"]
            first = between.since(got, start)
            pid = int(got.get("checker") or 0)
            # a check of an earlier one runs: this one is not in it, so its own comes after that
            busy = bool(pid) and pid != os.getpid() and _alive(pid)
            holder, waited = turn.peek(repo)["holder"], time.time() - first
            ships = bool(holder) and holder["kind"] == "ship"
            due = now or waited >= between.WAIT_S + (between.SHIP_S if ships else 0)
            if time.time() >= until or (due and not busy):
                book.write(got | {"checker": os.getpid()})
                break
        time.sleep(_look_s())
    try:
        if time.time() >= until:
            raise NotRun("the check of an earlier one did not end")
        green, said = _own_check(repo, head, logs, until)
    except NotRun as e:
        return _not_checked(repo, head, book, str(e))
    if not green:
        why = "FULL CHECK RED after deploy" if green is False else "NO FULL CHECK after deploy"
        line, steps = _take_back(repo, book, f"{why} ({said})", logs)
        raise Stop(" | ".join([line or f"{why}, but a later one was green", *steps]))
    with book.locked():
        if got := _book(book):
            book.write(between.checked(got, head))
    return ["check passed"]


def ship(given: dict[str, Any]) -> dict[str, Any]:
    repo, card = str(Path(given["repo"]).resolve()), given["card"]
    steps: list[str] = []
    claimed: Path | None = None  # the hold to give up if nothing went live
    mine: dict[str, Any] | None = None  # the turn to ship (turn.py)
    merged_in = False
    until = time.time() + between.LAST_S
    follow = ""  # live, and its full check is still to come
    try:
        if _out(repo, "symbolic-ref", "--short", "HEAD") != "main":
            raise Stop("the repository is not on main")
        if _out(repo, "status", "--porcelain", "--untracked-files=no"):
            raise Stop("there are uncommitted changes on main")
        sha = _out(repo, "rev-parse", "--verify", f"{given['sha']}^{{commit}}")
        if _git(repo, "merge-base", "--is-ancestor", sha, "HEAD").returncode == 0:
            raise Stop(f"{sha[:12]} is already on main")
        after = given.get("check") == "after"
        small = after and between.on()
        if given.get("execute"):
            try:
                mine = turn.take(
                    repo,
                    turn.who_am_i(),
                    card,
                    sha,
                    "ship",
                    take_over=given.get("take_over", ""),
                    small=small,
                )
            except turn.Busy as e:
                raise Stop(str(e)) from None
        tests = list(given.get("tests") or [])
        logs = Path(_out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        state = logs / AFTER
        held = _held(repo, state)
        # a red check holds only the next quick release: its repair ships the usual way. A running one holds every ship,
        # since a merge would change the tree under it
        if held and (after or "still running" in held):
            raise Stop(held)
        book = between.Book(logs)
        with book.locked():
            got = _book(book)
            if got and _green(repo, _out(repo, "rev-parse", "HEAD^{tree}")) is not None:
                got = None  # all of main passed a full check since
                if given.get("execute"):
                    book.write(None)
        if small and (why := between.refused(got)):
            raise Stop(why)
        if after and got and not small:
            raise Stop(
                "small ones are live and their full check is still to come: ship the usual way"
            )
        if after:
            # a deploy takes all of main: anything there that is not live would go out with this change, judged by nobody
            live, main = _live(), _out(repo, "rev-parse", "HEAD")
            if live != main:
                raise Stop(
                    f"check: after is not allowed: main is {main[:12]} and {live[:12] or 'something unknown'} is live,"
                    " so more than this change would go out: ship the usual way"
                )
            if why := low_risk.refused_change(repo, sha, tests) or low_risk.refused_review(
                _reviews(card), sha
            ):
                raise Stop(f"check: after is not allowed: {why}")
        title = " ".join(
            (given.get("title") or _out(repo, "log", "-1", "--format=%s", sha)).split()
        )
        message = f"Merge {title}\n\ncard: {card}"
        check, deploy = ["make", "check"], ["./scripts/prod.sh", "deploy"]
        quick = [
            ["make", "handin"],
            ["uv", "run", "pytest", "-q", "-p", "no:cacheprovider", *tests],
        ]
        if not given.get("execute"):
            steps = [
                f"git merge --no-ff {sha[:12]} ({title[:80]}; card: {card})",
                " ".join(check),
                "tell the hub: your ship is your review of the card, if you did not write it",
                " ".join(deploy),
            ]
            if after:
                steps[1:] = [
                    *(" ".join(c) for c in quick),
                    " ".join(deploy),
                    " ".join(check) + " (red: card back, team told, the previous sha deployed)",
                ]
            if small:
                steps[-1] = f"give the turn back; the next release's full check covers it, or its own after {between.WAIT_S / 60:.0f} min (red: all small ones back)"  # fmt: skip
            if (now := turn.peek(repo))["holder"] or now["line"]:
                steps.insert(0, f"first, the turn: {turn.describe(now, turn.who_am_i())}")
            return {
                "ok": True,
                "line": "dry run: nothing was changed (execute: true to ship)",
                "steps": steps,
            }
        main = _out(repo, "rev-parse", "HEAD")
        under = not after and between.on() and _only_small(repo, sha, main, got)
        if after and not small:
            _claim(state, card)
            claimed = state
        merged = _git(repo, "merge", "--no-ff", "-m", message, sha)
        if merged.returncode:
            _git(repo, "merge", "--abort")
            raise Stop(
                f"the merge did not go through and was aborted: {(merged.stdout + merged.stderr).strip()[-200:]}"
            )
        merged_in = True
        head = _out(repo, "rev-parse", "HEAD")
        steps.append(f"merged {sha[:12]} as {head[:12]}")
        tree = _out(repo, "rev-parse", "HEAD^{tree}")
        if small or (under and _green(repo, tree) is None):
            own = quick[1] if small else [*quick[1], *between.tests(got or {"small": []})]
            if under:
                steps.append(f"check skipped: {sha[:12]} by itself passed a full make check; only small ones came under it ({', '.join(between.cards(got or {'small': []}))})")  # fmt: skip
            for name, command in (("handin", quick[0]), ("tests", own)):
                log = logs / f"ship-{name}.log"
                if not _step(repo, "test", command, log):
                    raise Stop(f"{name} failed ({log}): {head[:12]} is on main, NOT deployed")
                steps.append(f"{name} passed")
            if under:
                steps.append(_reviewed(card, sha))
            with book.locked():
                got = _book(book)  # asked again: the tests take a while
                if got and got.get("red"):
                    raise Stop(
                        f"the small ones before it were red meanwhile: {head[:12]} is on main, NOT deployed"
                    )
                before = _live()
                if before != main:
                    raise Stop(
                        f"what is live changed meanwhile ({before[:12] or 'unknown'}): {head[:12]} is on main, NOT deployed"
                    )
                new: dict[str, Any] = got or {"before": before, "small": [], "heads": []}
                if small:
                    new = new | {
                        "small": [
                            *new["small"],
                            {
                                "card": card,
                                "head": head,
                                "tests": tests,
                                "at": time.time(),
                                "by": turn.who_am_i(),
                            },
                        ]
                    }
                else:  # without them it is known to be good: that is what a red check goes back to
                    new = new | {"before": sha}
                book.write(new | {"heads": [*new["heads"], head]})
                log = logs / "ship-deploy.log"
                if not _step(repo, "deploy", [*deploy, head], log):
                    book.write(got)
                    raise Stop(
                        f"deploy failed ({log}): {head[:12]} is on main, deploy FAILED: look before doing anything"
                    )
            steps.append("deploy passed")
            follow = head
        elif after:
            for name, command in (("handin", quick[0]), ("tests", quick[1])):
                log = logs / f"ship-{name}.log"
                if not _step(repo, "test", command, log):
                    raise Stop(f"{name} failed ({log}): {head[:12]} is on main, NOT deployed")
                steps.append(f"{name} passed")
            before = _live()  # asked again: the tests take a while
            if before != _out(repo, "rev-parse", f"{head}^1"):
                raise Stop(
                    f"what is live changed meanwhile ({before[:12] or 'unknown'}): {head[:12]} is on main, NOT deployed"
                )
            state.write_text(
                json.dumps({"head": head, "before": before, "card": card, "pid": os.getpid()})
            )
            log = logs / "ship-deploy.log"
            if not _step(
                repo, "deploy", [*deploy, head], log
            ):  # exactly this, not whatever main is by now
                raise Stop(
                    f"deploy failed ({log}): {head[:12]} is on main, deploy FAILED: look before doing anything"
                )
            claimed = None  # it is live: the hold stays until a full check is green
            steps.append("deploy passed")
            log = logs / "ship-check.log"
            if _green(repo, tree) is None and not _step(repo, "test", check, log):
                state.write_text(
                    json.dumps(
                        {
                            "head": head,
                            "before": before,
                            "card": card,
                            "pid": os.getpid(),
                            "red": True,
                        }
                    )
                )
                line, said = _after_red(repo, card, head, before, log, logs)
                steps += said
                raise Stop(line)
            state.unlink(missing_ok=True)
            steps.append("check passed")
        else:
            for name, kind, command in (("check", "test", check), ("deploy", "deploy", deploy)):
                log = logs / f"ship-{name}.log"
                if name == "deploy":  # before it: the deploy is what completes an approved card
                    steps.append(_reviewed(card, sha))
                if name == "check":
                    # what is not checked yet, or was red, must not go out unseen with a docs change
                    if not got and not state.exists() and _docs_only(repo, head):
                        steps.append(
                            "check skipped: the merge changed only docs (no code to lint or test)"
                        )
                        continue
                    if (passed := _green(repo, tree)) is not None:
                        steps.append(
                            f"check skipped: tree {tree[:12]} already passed a full make check ({passed})"
                        )
                        with book.locked():
                            book.write(None)
                        continue
                with book.locked() if name == "deploy" else contextlib.nullcontext():
                    went = _step(repo, kind, command, log)
                if not went:
                    if name == "check" and got and not got.get("red"):
                        # whose fault? The small ones that are live get a check of their own, now, and main is free meanwhile
                        turn.done(repo, mine or {})
                        mine = None
                        try:
                            steps += _follow(repo, got["heads"][-1], book, logs, until, now=True)
                        except Stop as e:
                            steps.append(str(e))
                    live = (
                        "NOT deployed"
                        if name == "check"
                        else "deploy FAILED: look before doing anything"
                    )
                    raise Stop(f"{name} failed ({log}): {head[:12]} is on main, {live}")
                steps.append(f"{name} passed")
                if name == "check":
                    state.unlink(
                        missing_ok=True
                    )  # a full check of a later tree: the red one is over
                    with book.locked():
                        book.write(None)
        if follow:
            turn.done(
                repo, mine or {}, restore=small
            )  # a small one went out under its lead's own hold: that stays
            mine = None  # the next small one, or the next release, goes on while this one waits for its check
            steps += _follow(repo, follow, book, logs, until)
        steps += _tidy(repo, sha)
        return {"ok": True, "line": f"shipped {head[:12]} for card {card}", "steps": steps}
    except Stop as e:
        if claimed:
            claimed.unlink(missing_ok=True)
        return {"ok": False, "line": str(e), "steps": steps}
    finally:
        if mine:
            try:
                turn.done(repo, mine, restore=not merged_in)
            except Exception as e:  # noqa: BLE001  what the ship did is the answer, whatever happens to the turn
                steps.append(
                    f"the turn was not handed back cleanly ({type(e).__name__}); it frees itself"
                )


if __name__ == "__main__":
    print(json.dumps(ship(json.load(sys.stdin))))
