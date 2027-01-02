"""Three cases that were built and never shown: a loop that returns is still named (B4), a release that is taken back over a
migration older code may not run on says so (C7), and a release whose keeper cannot work does not get to repair anything (L5).
Each has a planted twin that must turn red."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from scripts.breakit import copy, guard
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row
from scripts.breakit.rows_deploy import _said, deploys
from scripts.breakit.rows_incidents import _sql

LOOP = "loop breaks"


# ------------------------------------------------------------------------------------------------------- B4: a loop returns
def _in_ops(c: copy.Copy) -> int:
    con = sqlite3.connect(c.db, timeout=10)
    try:
        return con.execute("SELECT COUNT(*) FROM messages WHERE room_id='room-ops' AND body LIKE 'A part of the hub stopped%'").fetchone()[0]  # fmt: skip
    finally:
        con.close()


def _returns(c: copy.Copy, r: Result, forget: bool) -> None:
    fault = c.root / "state" / "fault"
    c.stop_job("hub")
    more = {"DRILL_FORGET_RETURNED": "1"} if forget else {}
    c.start_hub(hub_argv(c), DRILL_FAULT=str(fault), **more)
    try:
        if copy.wait_for(c.ready, 240, 2) is None:
            raise RuntimeError("the copy's hub is not ready")
        before = _in_ops(c)
        fault.write_text(f"return {LOOP}")
        if copy.wait_for(lambda: not fault.exists(), 60, 0.5) is None:
            raise RuntimeError(f"no loop called {LOOP!r} took the fault")
        named = copy.wait_for(lambda: LOOP in (c.answer()[1].get("not_running") or []), 30, 1)
        status, body = c.answer()
        said = copy.wait_for(lambda: _in_ops(c) > before, 30, 1)
        r.detected = f"{named:.0f} s (/readyz: not_running names it)" if named is not None else "/readyz does not name it"  # fmt: skip
        r.recovered = "nothing restarts it: it ended without an error"
        posted = "a line in #ops" if said is not None else "nothing in #ops"
        r.says = f"{posted}; /readyz {status}, {body.get('status')}, not_running: {body.get('not_running')}"
        r.colour = GREEN if named is not None and said is not None else RED
    finally:
        c.stop_job("hub")  # the next row starts a whole one


@row("loop-returns", "hub background loops", "one background loop returns by itself: no error, and it is gone")  # fmt: skip
def loop_returns(c: copy.Copy, r: Result) -> None:
    _returns(c, r, forget=False)


@row("planted-return-unlisted", "planted check", "the same with a returned loop dropped from the list, as before: must turn red")  # fmt: skip
def planted_returns(c: copy.Copy, r: Result) -> None:
    _returns(c, r, forget=True)


# --------------------------------------------------------------------- C7: rolled back over a migration that breaks old code
MIGRATION = "999_drill_breaks.sql"


def _rollback_over(c: copy.Copy, r: Result, planted: bool) -> None:
    d = deploys(c)
    d.start_at(d.a)
    tip = d.git("rev-parse", "HEAD")
    try:
        folder = d.src / "hub" / "db" / "migrations"
        (folder / MIGRATION).write_text("-- old code: breaks (the drill says so)\nCREATE TABLE drill_only (x TEXT);\n")  # fmt: skip
        d.git("add", "hub/db/migrations")
        bad = d.commit("a hub that dies, with a migration old code may not run on")
        if planted:
            d.plant('[ -z "$breaks" ] || say', ": ")
        done = d.run(bad, soak=60)
        out = done.stdout + done.stderr
        back = d.deployed() == d.a
        named = MIGRATION in out and "the database keeps the new schema" in out
        backup = "backups/hub" in out
        r.detected = "the deploy's soak: the new hub did not stay up" if back else "not rolled back"
        r.recovered = (
            f"rolled back to the release before (exit {done.returncode})" if back else "no"
        )
        r.says = _said(done, "LOOK:", "rolled back to")
        r.colour = GREEN if back and named and backup and not d.up() else RED
    finally:
        d.end()
        d.git(
            "reset", "-q", "--hard", tip
        )  # the drill's own clone: the next row's commits are without the migration


@row("rollback-over-breaking-migration", "deploy", "a release with a migration old code may not run on dies and is rolled back")  # fmt: skip
def rollback_says(c: copy.Copy, r: Result) -> None:
    _rollback_over(c, r, planted=False)


@row("planted-silent-rollback", "planted check", "the same with the warning taken out of prod.sh: must turn red")  # fmt: skip
def planted_silent(c: copy.Copy, r: Result) -> None:
    _rollback_over(c, r, planted=True)


# ---------------------------------------------------------------------------------------- L5: the repairer's release is bad
CHECKS = ('keeper "$REPO/ops/keeper_run.py" check ||', 'keeper "$RUN/keeper.new/keeper_run.py" check >/dev/null ||')  # fmt: skip


def _bad_keeper(c: copy.Copy, r: Result, unchecked: bool) -> None:
    root = c.root / f"keeper-{r.key}"
    release, data = root / "release", root / "data"
    for name in ("scripts", "ops"):
        shutil.copytree(copy.REPO / name, release / name, ignore=shutil.ignore_patterns("__pycache__", "breakit"))  # fmt: skip
    data.mkdir(mode=0o700)
    env = c.env(AGENT_INFRA_DATA=str(data), KEEPER_PYTHONS=str(copy.REPO / ".venv" / "bin" / "python"))  # fmt: skip

    def keeper(word: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["/bin/bash", str(release / "scripts" / "keeper.sh"), word], env=env, capture_output=True, text=True, timeout=120, check=False)  # fmt: skip

    def kept() -> str:
        files = sorted((data / "run" / "keeper.good").glob("*.py"))
        return hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest() if files else ""

    first = keeper("adopt")
    if first.returncode or not kept():
        raise RuntimeError(f"the good keeper was not taken: {(first.stdout + first.stderr)[-300:]}")
    before = kept()
    if unchecked:
        script = release / "scripts" / "keeper.sh"
        text = script.read_text()
        for line in CHECKS:
            if line not in text:
                raise RuntimeError(f"nothing to switch off: {line!r} is not in keeper.sh")
            text = text.replace(line, "true ||")
        script.write_text(text)
    # the bad release: every decision of its keeper raises
    brain = release / "ops" / "keeper.py"
    brain.write_text(brain.read_text() + "\n\ndef decide(*a, **k):\n    raise RuntimeError('the drill: a bad release')\n")  # fmt: skip
    t0 = time.time()
    second = keeper("adopt")
    same = kept() == before
    still = keeper("report").returncode == 0  # runs from keeper.good
    r.detected = f"by the keeper's own check at the deploy, {time.time() - t0:.0f} s" if second.returncode else "not noticed"  # fmt: skip
    r.recovered = "the version before goes on" if same and still else "the bad version was taken"
    r.says = " | ".join((second.stdout + second.stderr).strip().splitlines()[-2:])[:300]
    r.colour = GREEN if second.returncode and same and still else RED


@row("keeper-bad-release", "deploy", "a release whose keeper raises at every decision")
def keeper_bad(c: copy.Copy, r: Result) -> None:
    _bad_keeper(c, r, unchecked=False)


@row("planted-unchecked-keeper", "planted check", "the same with the keeper's check at adoption taken out: must turn red")  # fmt: skip
def keeper_planted(c: copy.Copy, r: Result) -> None:
    _bad_keeper(c, r, unchecked=True)


# ------------------------------------------------------------------- L5: a keeper that passes the check and dies at run time
FALLBACK = '[ "$seen" -ge 4 ]'  # scripts/heartbeat.sh: this many of its runs without a sign of life


def _dying_keeper(c: copy.Copy, r: Result, no_way_back: bool) -> None:
    root = c.root / f"keeper-{r.key}"
    release, data = root / "release", root / "data"
    for name in ("scripts", "ops", "integrations/launchd"):
        shutil.copytree(copy.REPO / name, release / name, ignore=shutil.ignore_patterns("__pycache__", "breakit"))  # fmt: skip
    data.mkdir(mode=0o700)
    # the copy's environment: its launchctl and its LaunchAgents folder are the drill's own
    env = c.env(AGENT_INFRA_DATA=str(data), KEEPER_PYTHONS=str(copy.REPO / ".venv" / "bin" / "python"))  # fmt: skip

    def sh(script: str, *words: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["/bin/bash", str(release / "scripts" / script), *words], env=env, capture_output=True, text=True, timeout=120, check=False)  # fmt: skip

    def kept() -> str:
        files = sorted((data / "run" / "keeper.good").glob("*.py"))
        return hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest() if files else ""

    first, ran = sh("keeper.sh", "adopt"), sh("keeper.sh")
    beat = data / "run" / "beats" / "keeper.json"
    if first.returncode or ran.returncode or not beat.exists():
        raise RuntimeError(f"the good keeper does not run: {(ran.stdout + ran.stderr)[-300:]}")
    before = kept()
    if no_way_back:
        script = release / "scripts" / "heartbeat.sh"
        text = script.read_text()
        if FALLBACK not in text:
            raise RuntimeError(f"nothing to switch off: {FALLBACK!r} is not in heartbeat.sh")
        script.write_text(text.replace(FALLBACK, '[ "$seen" -ge 9999 ]'))
    # the bad release: its check passes, and every run ends before its sign of life
    run_py = release / "ops" / "keeper_run.py"
    head = "def beat(run: str, now: float) -> None:\n"
    text = run_py.read_text()
    if head not in text:
        raise RuntimeError("nothing to break: no beat() in keeper_run.py")
    run_py.write_text(text.replace(head, head + "    raise RuntimeError('the drill: dies at run time')\n"))  # fmt: skip
    second = sh("keeper.sh", "adopt")
    if second.returncode or kept() == before:
        raise RuntimeError(
            "the bad release did not pass the check, so this is not the case to drill"
        )
    dies = sh("keeper.sh").returncode != 0
    looks = 0
    while looks < 6 and kept() != before:
        looks += 1
        sh("heartbeat.sh")
    back = kept() == before
    works = back and sh("keeper.sh").returncode == 0
    said = (data / "run" / "say" / "keeper-newcopy.txt").exists()
    r.detected = f"by the heartbeat, at its run {looks} without a sign of life" if back else "not noticed"  # fmt: skip
    r.recovered = "the version before runs again" if works else "the dying version stays"
    r.says = "a sentence for Ayman is left" if said else "nothing is said"
    r.colour = GREEN if dies and back and works and said else RED


@row("keeper-dies-at-run-time", "deploy", "a release whose keeper passes the check and then dies in every run")  # fmt: skip
def keeper_dies(c: copy.Copy, r: Result) -> None:
    _dying_keeper(c, r, no_way_back=False)


@row("planted-no-way-back", "planted check", "the same with the heartbeat's way back taken out: must turn red")  # fmt: skip
def keeper_stays_dead(c: copy.Copy, r: Result) -> None:
    _dying_keeper(c, r, no_way_back=True)


# ------------------------------------------------------------------------- C7: the older code on the schema of the newer one
STEPS = 9  # the last database steps that really went out
ASKS = ("/healthz", "/readyz", "/v1/agents", "/v1/inbox")


def _call(c: copy.Copy, token: str, path: str, body: dict | None = None) -> int:
    url = guard.url(f"http://127.0.0.1:{copy.HUB_PORT}{path}")
    asked = urllib.request.Request(url, json.dumps(body).encode() if body else None, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})  # fmt: skip
    try:
        with urllib.request.urlopen(asked, timeout=10) as got:  # noqa: S310 (checked just above)
            return got.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return 0


def _old_code(c: copy.Copy, r: Result, planted: bool) -> None:
    def git(*args: str, at: Path = copy.REPO) -> str:
        return subprocess.run(["git", "-C", str(at), *args], capture_output=True, text=True, timeout=120, check=True).stdout.strip()  # fmt: skip

    step = sorted((copy.REPO / "hub" / "db" / "migrations").glob("*.sql"))[-STEPS].name
    brought = git("log", "--first-parent", "-m", "--diff-filter=A", "--format=%H", "-1", "--", f"hub/db/migrations/{step}")  # fmt: skip
    old = guard.inside(c.root / f"oldcode-{r.key}", c.root)
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(copy.REPO), str(old)], check=True, timeout=120)  # fmt: skip
    git("checkout", "-q", f"{brought}^1", at=old)
    for name in ("oldsend", "oldread"):  # made by today's code: the database is at today's schema
        if name not in c.tokens:
            c.make_token(name, "agent", "create", name, "--kind", "sdk_worker", "--tier", "local", "--scopes", "hub:read,hub:send,hub:tasks")  # fmt: skip
    c.stop_job("hub")
    column = "ALTER TABLE messages RENAME COLUMN {} TO {}"
    if planted:
        _sql(c, column.format("body", "body_renamed"))
    log = c.logs / "hub.log"
    mark = log.stat().st_size if log.exists() else 0
    try:
        c.start_hub(c.hub_command(), PYTHONPATH=str(old))
        up = copy.wait_for(c.up, 180, 2) is not None
        got = {path: _call(c, c.tokens["oldread"], path) for path in ASKS} if up else {}
        got["send"] = _call(c, c.tokens["oldsend"], "/v1/dm/oldread/messages", {"body": "from the older code"}) if up else 0  # fmt: skip
        got["inbox"] = _call(c, c.tokens["oldread"], "/v1/inbox") if up else 0
        time.sleep(20)  # the loops have a turn
        late = [p["part"] for p in c.answer()[1].get("late", [])] if up else []
        said = [x for x in (log.read_text(errors="replace")[mark:].splitlines() if log.exists() else []) if "no such" in x or "constraint failed" in x or "OperationalError" in x]  # fmt: skip
        bad = {k: v for k, v in got.items() if v not in (200, 201)}
        r.detected = (
            f"code of {brought[:7]}^1 (before {step}) on today's schema, {STEPS} steps newer"
        )
        r.recovered = "it serves" if up and not bad and not late and not said else "it does not serve whole"  # fmt: skip
        r.says = f"up={up} bad={bad} late={late} database errors in its log={len(said)}" + (f": {said[0][-160:]}" if said else "")  # fmt: skip
        r.colour = GREEN if up and not bad and not late and not said else RED
    finally:
        c.stop_job("hub")
        if planted:
            _sql(c, column.format("body_renamed", "body"))


@row("old-code-new-schema", "deploy", "the code of nine database steps ago runs on today's database, as after a rollback")  # fmt: skip
def old_code(c: copy.Copy, r: Result) -> None:
    _old_code(c, r, planted=False)


@row("planted-renamed-column", "planted check", "the same after a step that renames a column the older code writes: must turn red")  # fmt: skip
def old_code_planted(c: copy.Copy, r: Result) -> None:
    _old_code(c, r, planted=True)
