"""Three cases that were built and never shown: a loop that returns is still named (B4), a release that is taken back over a
migration older code may not run on says so (C7), and a release whose keeper cannot work does not get to repair anything (L5).
Each has a planted twin that must turn red."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import time

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row
from scripts.breakit.rows_deploy import _said, deploys

LOOP = "loop breaks"


# ------------------------------------------------------------------------------------------------------- B4: a loop returns
def _returns(c: copy.Copy, r: Result, forget: bool) -> None:
    fault = c.root / "state" / "fault"
    c.stop_job("hub")
    more = {"DRILL_FORGET_RETURNED": "1"} if forget else {}
    c.start_hub(hub_argv(c), DRILL_FAULT=str(fault), **more)
    try:
        if copy.wait_for(c.ready, 240, 2) is None:
            raise RuntimeError("the copy's hub is not ready")
        fault.write_text(f"return {LOOP}")
        if copy.wait_for(lambda: not fault.exists(), 60, 0.5) is None:
            raise RuntimeError(f"no loop called {LOOP!r} took the fault")
        named = copy.wait_for(lambda: LOOP in (c.answer()[1].get("not_running") or []), 30, 1)
        status, body = c.answer()
        r.detected = f"{named:.0f} s (/readyz: not_running names it)" if named is not None else "/readyz does not name it"  # fmt: skip
        r.recovered = "nothing restarts it: it ended without an error"
        r.says = f"/readyz {status}, {body.get('status')}, not_running: {body.get('not_running')}"
        r.colour = GREEN if named is not None else RED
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
