"""START-CHAIN I10 and I11: a tool changes under the services. The versions are read from made-up links in the copy's folder, so
nothing installed on this machine is touched."""

from __future__ import annotations

import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, came_back, row, service_pid


def _link(link: Path, version: str) -> None:
    """`link` -> <its folder>/.versions/<name>/<version>, as brew and the Claude launcher lay theirs out."""
    target = link.parent / ".versions" / link.name / version
    target.parent.mkdir(parents=True, exist_ok=True)
    if (
        link.name == "claude"
    ):  # as on the Mac: the version is itself a link, into an app bundle's file named `claude`
        file = link.parent / ".bundles" / version / "claude"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
        target.unlink(missing_ok=True)
        target.symlink_to(file)
    else:
        target.mkdir(exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(target)


def _note(c: copy.Copy, brew: Path) -> str:
    done = c.env(VERSIONS_BREW=str(brew))
    got = subprocess.run([sys.executable, "-m", "ops", "versions"], cwd=c.root, env=done, capture_output=True, text=True, timeout=120, check=False)  # fmt: skip
    if got.returncode:
        raise RuntimeError(f"ops versions failed: {got.stderr[-400:]}")
    return got.stdout + got.stderr


def _forget(c: copy.Copy) -> None:
    (c.data / "run" / "versions.json").unlink(missing_ok=True)


@row(
    "tool-changed-named",
    "selftest, drills, weekly probe",
    "tmux upgraded under us, then the hub frozen: does the incident name the upgrade?",
)
def tool_changed(c: copy.Copy, r: Result) -> None:
    brew = c.root / "brew"
    brew.mkdir(exist_ok=True)
    _forget(c)
    try:
        _link(brew / "tmux", "3.5")
        _note(c, brew)
        _link(brew / "tmux", "3.6")
        said = _note(c, brew)
        book = c.data / "run" / "incidents.jsonl"
        before = len(book.read_text().splitlines()) if book.exists() else 0
        old, t0 = service_pid(c), time.time()
        os.kill(old, signal.SIGSTOP)
        try:
            back = came_back(c, r, t0, old, 420)
        finally:
            if copy.ledger.started_at(old) is not None:
                os.kill(old, signal.SIGCONT)
        new = [json.loads(x) for x in book.read_text().splitlines()[before:]]
        named = [x for x in new if "tmux 3.5 to 3.6" in x.get("changed", [])]
        r.detected = "by the look at the versions, then the keeper at the freeze"
        r.says = f"{said.strip().splitlines()[-1]}; incident lines naming it: {len(named)} of {len(new)}"  # fmt: skip
        r.colour = GREEN if back and "UPDATED tmux" in said and new and len(named) == len(new) else RED  # fmt: skip
        r.note = "green = every incident line written after the upgrade names it"
    finally:
        _forget(c)


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o700)
    return str(path)


@row(
    "claude-update-said",
    "selftest, drills, weekly probe",
    "Claude Code updated itself: the nightly self-test says it; the wake drill runs only with the setting on",
)
def claude_updated(c: copy.Copy, r: Result) -> None:
    if "selftest" not in c.tokens:
        c.make_token("selftest", "agent", "create", "selftest", "--kind", "sdk_worker", "--tier", "local", "--scopes", "hub:read,hub:send,hub:tasks")  # fmt: skip
    brew, claude = c.root / "brew", c.root / "home" / ".local" / "bin" / "claude"
    brew.mkdir(exist_ok=True)
    claude.parent.mkdir(parents=True, exist_ok=True)
    ran, env_file = c.root / "wake-drill-ran", c.data / "prod.env"
    before = env_file.read_text() if env_file.is_file() else None
    ok = "/usr/bin/true"
    env = c.env(
        HUB_TOKEN_SELFTEST=c.tokens["selftest"],
        HUB_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
        SECURITY="/usr/bin/false",  # no Keychain
        CAFFEINATE="",
        COST="",
        DOD=ok,
        TSX=ok,
        FALLBACK=ok,
        STALE=ok,
        TASKCHECK=ok,
        REDTEAM_DUE=ok,
        DRILL_BACKUP=ok,
        VERSIONS_BREW=str(brew),
        VERSIONS=_script(
            c.root / "versions.sh", f"exec {shlex.quote(sys.executable)} -m ops versions"
        ),  # fmt: skip
        WAKE_DRILL=_script(c.root / "wake.sh", f"touch {shlex.quote(str(ran))}"),
        POST=f"{sys.executable} {c.repo / 'scripts' / 'selftest_post.py'}",
    )

    def night() -> str:
        done = subprocess.run(["/bin/bash", str(c.repo / "scripts" / "selftest.sh")], cwd=c.root, env=env, capture_output=True, text=True, timeout=300, check=False)  # fmt: skip
        if done.returncode or "could not post" in done.stderr:
            raise RuntimeError(f"the self-test did not run as meant: exit {done.returncode}, {done.stderr[-300:]}")  # fmt: skip
        return done.stdout

    _forget(c)
    ran.unlink(missing_ok=True)
    try:
        _link(claude, "2.1.3")
        night()
        _link(claude, "2.1.4")
        t0 = time.time()
        off = night()
        practice = "would run the wake drill" in off and not ran.exists()
        env_file.write_text((before or "") + "\nHUB_WAKE_ON_UPDATE=on\n")
        env_file.chmod(0o600)
        night()
        con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
        try:
            (line,) = con.execute("SELECT body FROM messages WHERE sender_id='selftest' ORDER BY created_at DESC, id DESC LIMIT 1").fetchone()  # fmt: skip
        finally:
            con.close()
        r.detected = f"{time.time() - t0:.0f} s for two nights"
        r.recovered = "nothing to recover: it is a note and, with the setting on, a drill"
        r.says = f"#ops: {line[:200]}; setting off: drill {'only announced' if practice else 'NOT as meant'}; on: drill {'ran' if ran.exists() else 'did not run'}"  # fmt: skip
        r.colour = GREEN if practice and ran.exists() and "updated: claude" in line else RED
    finally:
        _forget(c)
        if before is None:
            env_file.unlink(missing_ok=True)
        else:
            env_file.write_text(before)
