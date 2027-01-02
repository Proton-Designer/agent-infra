"""Six cases that had no proof (D6, F7, G5, I7, I12, K4): what was "in the code" is done to the copy and watched. Each has a
planted twin with the guard taken away, which must turn red."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

from ops import hold
from scripts.breakit import copy, guard, rows_brain, team
from scripts.breakit.rows import GREEN, RED, Result, row
from scripts.breakit.rows_deploy import deploys


def _said(c: copy.Copy, since: float, word: str) -> list[str]:
    """Messages of the copy's hub after `since` that hold `word`."""
    at = datetime.fromtimestamp(since, UTC).isoformat()[:19]
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        got = con.execute(
            "SELECT body FROM messages WHERE created_at >= ? ORDER BY seq", (at,)
        ).fetchall()
    finally:
        con.close()
    return [str(body) for (body,) in got if word in str(body)]


# ------------------------------------------------------------------------------------------------------- D6: Google away
def _google_away(c: copy.Copy, r: Result, told_through_the_hub: bool) -> None:
    held, away = c.data / "graph-notes", c.data / "drive-away"
    if "indexer-identity" not in c.tokens:
        c.make_token("indexer-identity", "agent", "create", "brain-indexer", "--kind", "sdk_worker", "--tier", "local", "--scopes", "hub:send")  # fmt: skip
    token = c.data / "indexer-token"
    token.write_text(c.tokens["indexer-identity"])
    token.chmod(0o600)

    def notes() -> int:
        try:
            return int(held.read_text())
        except (OSError, ValueError):
            return -1

    settings = {"DRILL_NOTES": "5", "BRAIN_POLL_INTERVAL_S": "5", "BRAIN_STATE_PATH": str(c.data / "indexer-away.db")}  # fmt: skip
    if told_through_the_hub:
        settings |= {"BRAIN_HUB_URL": f"http://127.0.0.1:{copy.HUB_PORT}", "BRAIN_HUB_TOKEN_FILE": str(token)}  # fmt: skip
    if c.loaded("brain-indexer"):
        c.stop_job("brain-indexer")
    (c.data / "indexer-away.db").unlink(missing_ok=True)
    held.unlink(missing_ok=True)
    try:
        rows_brain.ensure(c, "brain-indexer", **settings)
        if copy.wait_for(lambda: notes() == 5, 60) is None:
            raise RuntimeError("the copy's indexer never had its five notes")
        t0 = time.time()
        away.write_text("")  # Google refuses from now on, and a note is added meanwhile
        told = copy.wait_for(lambda: bool(_said(c, t0, "looking for changed notes")), 150, 3)
        stale = notes() == 5
        t1 = time.time()
        away.unlink()
        took = copy.wait_for(lambda: notes() == 6, 320, 3)
        again = copy.wait_for(lambda: bool(_said(c, t1, "indexing works again")), 60, 3)
        r.detected = f"told after {told:.0f} s (3 failed polls)" if told is not None else "nobody is told"  # fmt: skip
        r.recovered = (
            f"{took:.0f} s after Google is back: the note added meanwhile is indexed"
            if took is not None
            else "the new note is not indexed 320 s after Google is back"
        )
        r.says = "; ".join(_said(c, t0, "Brain:"))[:280] or "nothing"
        r.note = "Google is a stand-in (an in-memory Drive that refuses)"
        r.colour = GREEN if stale and None not in (told, took, again) else RED
    finally:
        away.unlink(missing_ok=True)
        c.stop_job("brain-indexer")


@row("google-away-indexer", "brain-indexer (8711)", "Google refuses the indexer for a while")
def google_away_indexer(c: copy.Copy, r: Result) -> None:
    _google_away(c, r, True)


@row(
    "planted-google-untold", "planted check", "the same with no way to tell the hub: must turn red"
)
def planted_google_untold(c: copy.Copy, r: Result) -> None:
    _google_away(c, r, False)


# ------------------------------------------------------------------------------------------- F7: dies again and again
def _dies_again(c: copy.Copy, r: Result, member: int, **settings: str) -> None:
    team.ensure(c)
    if settings:
        c.stop_job("team-supervisor")
        team.start_supervisor(c, **settings)
    name = sorted(team.windows(c))[member]
    t0, waits = time.time(), []
    try:
        for _ in range(6):
            pid = team.windows(c).get(name)
            if pid is None:
                break
            c.ledger.process(pid, "member")
            at = time.time()
            os.kill(pid, signal.SIGKILL)
            if (
                copy.wait_for(lambda old=pid: team.windows(c).get(name) not in (None, old), 240, 2)
                is None
            ):
                break
            waits.append(round(time.time() - at))
        told = copy.wait_for(lambda: bool(_said(c, t0, "has crashed")), 30, 2)
        grew = len(waits) == 6 and waits[-1] >= 30 and waits[-1] > 2 * max(1, waits[1])
        r.detected = "the team's lead (the owner, for a lead) is told" if told is not None else "nobody is told"  # fmt: skip
        r.recovered = f"back after each of {len(waits)} kills, waiting longer each time: {waits} s"
        r.says = "; ".join(_said(c, t0, "has crashed"))[:240] or "nothing"
        r.colour = GREEN if told is not None and grew else RED
    finally:
        if settings:
            c.stop_job("team-supervisor")
            team.start_supervisor(c)


@row("member-keeps-dying", "tmux sessions", "one team member killed six times in a row")
def member_keeps_dying(c: copy.Copy, r: Result) -> None:
    _dies_again(c, r, 0)


@row("planted-no-crashloop", "planted check", "the same with the crash count out of reach: must turn red")  # fmt: skip
def planted_no_crashloop(c: copy.Copy, r: Result) -> None:
    _dies_again(
        c, r, 1, DRILL_CRASHLOOP_N="99"
    )  # the other member: its count and waits start fresh


# ------------------------------------------------------------------------------------------------- G5: the key ends
def _key_ends(c: copy.Copy, r: Result, readable: bool) -> None:
    ends, sock, tool = (c.root / "state" / n for n in ("key-ends", "ts.sock", "tailscale-standin"))
    tool.write_text(
        f"#!{sys.executable}\nimport json, pathlib\n"
        f"print(json.dumps({{'Self': {{'KeyExpiry': pathlib.Path({str(ends)!r}).read_text()}}}}))\n"
    )
    tool.chmod(0o755)
    sock.write_text("")
    team.supervisor(c)
    c.stop_job("team-supervisor")

    def end_in(days: float) -> None:
        ends.write_text((datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    t0, heard = time.time(), []
    end_in(100)
    try:
        team.start_supervisor(c, **({"DRILL_TAILSCALE": str(tool)} if readable else {}))
        time.sleep(20)
        early = len(_said(c, t0, "Tailscale key"))
        for days, word in ((29, "ends on"), (13, "ends on"), (2, "ends on"), (-1, "has ended")):
            before = len(_said(c, t0, "Tailscale key"))
            end_in(days)
            got = copy.wait_for(lambda n=before: len(_said(c, t0, "Tailscale key")) > n, 30, 2)
            time.sleep(8)  # several more looks: it must be said once, not at each
            now = _said(c, t0, "Tailscale key")
            heard.append(got is not None and len(now) == before + 1 and word in now[-1])
        r.detected = f"at 100 days: {early} message(s); at 29, 13, 2 days and over, said once each: {heard}"  # fmt: skip
        r.recovered = "by a person: renew the key or switch its expiry off"
        r.says = " | ".join(_said(c, t0, "Tailscale key"))[:280] or "nothing"
        r.note = "the key date comes from a stand-in tailscale; the live date is read (supervisor.log)"  # fmt: skip
        r.colour = GREEN if early == 0 and all(heard) else RED
    finally:
        c.stop_job("team-supervisor")
        (c.root / "state" / "teams" / "tailkey_alert.json").unlink(missing_ok=True)
        team.start_supervisor(c)


@row("key-ends", "Tailscale", "this machine's Tailscale key nears its end date, then passes it")
def key_ends(c: copy.Copy, r: Result) -> None:
    _key_ends(c, r, True)


@row("planted-key-unread", "planted check", "the same with the key's date not readable: must turn red")  # fmt: skip
def planted_key_unread(c: copy.Copy, r: Result) -> None:
    _key_ends(c, r, False)


# ------------------------------------------------------------------------------------- I7: the deploy folder edited
def _edited(c: copy.Copy, r: Result, planted: bool) -> None:
    d = deploys(c)
    d.start_at(d.a)
    page = c.data / "deploy" / "README.md"
    was = page.read_text()
    try:
        if planted:
            d.plant('[ -z "$(git -C "$DEPLOY" status --porcelain)" ] || die', "true || die")
        page.write_text(was + "\nedited by hand\n")
        done = d.run(d.b)
        refused = done.returncode != 0 and d.deployed() == d.a
        r.detected = "by the deploy, before it switches" if refused else "not noticed"
        r.recovered = (
            "by a person; the release before stays live with the edit untouched"
            if refused
            else "the deploy went over the edited folder"
        )
        lines = (done.stdout + done.stderr).splitlines()
        r.says = " | ".join(x for x in lines if "local changes" in x)[-240:] or "nothing"
        kept = page.read_text().endswith("edited by hand\n")
        r.colour = GREEN if refused and kept and "local changes" in r.says and not d.up() else RED
    finally:
        page.write_text(was)
        d.end()


@row(
    "deploy-folder-edited", "deploy", "a file in the deploy folder changed by hand, then a release"
)
def deploy_folder_edited(c: copy.Copy, r: Result) -> None:
    _edited(c, r, False)


@row("planted-edit-unchecked", "planted check", "the same with the look at the folder off: must turn red")  # fmt: skip
def planted_edit_unchecked(c: copy.Copy, r: Result) -> None:
    _edited(c, r, True)


# --------------------------------------------------------------------------------------------- I12: two deploys at once
def _twice(c: copy.Copy, r: Result, planted: bool) -> None:
    d = deploys(c)
    d.start_at(d.a)
    first: list[subprocess.CompletedProcess[str]] = []
    try:
        if planted:  # the lock, the older folder lock and the look at who made it: all off
            d.plant('if [ "${AGENT_INFRA_HELD:-}" != "$PPID" ]', "if false")
            d.plant('mkdir "$old" 2>/dev/null ||', 'mkdir -p "$old" ||')
            d.plant('if [ -e "$old" ]; then', "if false; then")
        one = threading.Thread(target=lambda: first.append(d.run(d.b, soak=40)))
        one.start()
        at_work = copy.wait_for(
            lambda: (c.data / "deploy.lock").exists() or hold.held(str(c.data)), 60, 0.5
        )
        second = d.run(d.b)
        overlapped = one.is_alive() or bool(second.returncode)
        one.join(600)
        said = (second.stdout + second.stderr).splitlines()
        refused = second.returncode != 0 and any("another deploy is" in x for x in said)
        fine = bool(first) and first[0].returncode == 0
        r.detected = "by the second deploy, at its start" if refused else "not noticed"
        r.recovered = f"the second ends with {second.returncode}; the first " + (
            "finishes" if fine else "FAILS"
        )
        r.says = " | ".join(x for x in said if "another deploy" in x)[:240] or "nothing"
        r.colour = GREEN if at_work is not None and overlapped and refused and fine and not d.up() else RED  # fmt: skip
    finally:
        d.end()


@row("deploy-twice", "deploy", "a second release started while one is at work")
def deploy_twice(c: copy.Copy, r: Result) -> None:
    _twice(c, r, False)


@row("planted-two-deploys", "planted check", "the same with the deploy lock off: must turn red")
def planted_two_deploys(c: copy.Copy, r: Result) -> None:
    _twice(c, r, True)


# ---------------------------------------------------------------------------------------- K4: a job that never ends
def _job_too_long(c: copy.Copy, r: Result, limit_s: int) -> None:
    jobs = [sys.executable, str(c.repo / "hub_teams" / "jobs.py"), "drill", "--"]
    folder = guard.inside(c.root / "state" / "lane", c.root)
    env = c.env(AGENT_JOBS_DIR=str(folder), AGENT_JOBS_DRILL_LIMIT_S=str(limit_s))
    t0 = time.time()
    held = subprocess.Popen([*jobs, "/bin/sleep", "60"], cwd=c.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)  # fmt: skip
    try:
        time.sleep(3)
        waiter = subprocess.Popen([*jobs, "/usr/bin/true"], cwd=c.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)  # fmt: skip
        try:
            waiter.wait(timeout=40)
        except subprocess.TimeoutExpired:
            pass
        got_in = waiter.poll() == 0
        after = time.time() - t0
        out = held.communicate(timeout=90)[0]
        waiter.communicate(timeout=120)
        stopped = held.returncode == 124
        r.detected = f"by the job line itself, at the lane's limit ({limit_s} s here, 2 h live)" if stopped else "not noticed"  # fmt: skip
        r.recovered = (
            f"the job is ended (exit 124) and the one waiting gets the slot after {after:.0f} s"
            if stopped and got_in
            else f"the slot stays taken; after {after:.0f} s the one waiting had {'got in' if got_in else 'not got in'}"
        )
        r.says = " | ".join(x for x in out.splitlines() if "ran longer" in x)[:240] or "nothing"
        r.colour = GREEN if stopped and got_in else RED
    finally:
        if held.poll() is None:
            held.wait(timeout=90)


@row("job-too-long", "job line", "a job that does not end holds the only drill slot")
def job_too_long(c: copy.Copy, r: Result) -> None:
    _job_too_long(c, r, 12)


@row("planted-no-job-limit", "planted check", "the same with no limit on the job: must turn red")
def planted_no_job_limit(c: copy.Copy, r: Result) -> None:
    _job_too_long(c, r, 100_000)
