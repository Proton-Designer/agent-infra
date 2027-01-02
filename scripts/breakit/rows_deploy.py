"""Nothing stays switched off by accident (phase 2): the real `prod.sh deploy` on the copy, from a throwaway clone with its own
commits (never the live deploy folder): Google away, a hub that dies half a minute later, a deploy killed between stopping and
starting, a rollback that fails too; and the repairs switched off, which must turn red. DRILL_DEPLOY_REPO: the checkout cloned."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from scripts.breakit import copy, deploy_tools, guard
from scripts.breakit.rows import GREEN, RED, Result, row

PORTS = {"hub": copy.HUB_PORT, "brain-mcp": copy.BRAIN_PORT, "brain-indexer": copy.INDEXER_PORT}
AUTHOR = ("-c", "user.name=drill", "-c", "user.email=drill@localhost")


class Deploys:
    def __init__(self, c: copy.Copy) -> None:
        self.c = c
        source = Path(os.environ.get("DRILL_DEPLOY_REPO") or copy.REPO)
        self.src = guard.inside(c.root / "devrepo", c.root)
        subprocess.run(
            ["git", "clone", "-q", "--no-hardlinks", str(source), str(self.src)],
            check=True,
            timeout=120,
        )
        self.git("checkout", "-q", "-B", "main", "HEAD")
        self.a = self.git("rev-parse", "HEAD")
        self.b = self.commit("B")
        serve = self.src / "hub" / "serve.py"
        head = "def main(argv: list[str] | None = None) -> int:\n"
        text = serve.read_text()
        if head not in text:
            raise RuntimeError("hub/serve.py has no main() to plant the fault in")
        serve.write_text(
            text.replace(
                head,
                head
                + "    import os, threading\n\n    threading.Timer(30, os._exit, [1]).start()  # planted\n",
            )
        )
        self.bad = self.commit("a hub that dies after 30 s")
        for folder in ("", "hub", "indexer", "backups", "backups/hub", "secrets"):
            (c.data / folder).mkdir(exist_ok=True)
            (c.data / folder).chmod(0o700)  # prod.sh refuses a data folder that others can read
        c.logs.chmod(0o700)
        self.bin = c.root / "deploybin"
        self.bin.mkdir(exist_ok=True)
        self.agents = c.agents
        from scripts.breakit.rows_venv import _uv, _uv_dirs  # here: that module registers its rows

        settings = c.root / "state" / "deploy.json"
        settings.write_text(json.dumps({
            "ports": PORTS, "db": str(c.db), "root": str(c.root), "data": str(c.data), "python": sys.executable,
            "drill": str(copy.REPO), "env": c.env(), "uv": _uv(), "uv_env": _uv_dirs(),
        }))  # fmt: skip
        for name, text in (
            (
                "launchctl",
                deploy_tools.LAUNCHCTL.format(
                    python=sys.executable, root=str(c.root), prefix=guard.LABEL_PREFIX
                ),
            ),
            ("uv", deploy_tools.UV.format(python=sys.executable, settings=str(settings))),
        ):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.src), *AUTHOR, *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        return done.stdout.strip()

    def commit(self, subject: str) -> str:
        self.git("commit", "-q", "--allow-empty", "-a", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def env(self, **more: str) -> dict[str, str]:
        return self.c.env(
            PATH=f"{self.bin}:{copy.PATH}",  # the drill's launchctl and uv come first: a bare `launchctl` reaches them too
            LAUNCHCTL=str(self.bin / "launchctl"),
            AGENT_INFRA_AGENTS=str(self.agents),
            LIBRARIAN_DIR=str(self.c.root / "state" / "librarian"),
            PYTHONPATH="",
            DRILL_PGRP=str(os.getpgrp()),
            **more,
        )

    def run(self, sha: str, soak: int = 0, **more: str) -> subprocess.CompletedProcess[str]:
        for name in PORTS:
            self.c.ledger.job(guard.label(guard.LABEL_PREFIX + name))
        done = subprocess.run(
            ["/bin/bash", str(self.src / "scripts" / "prod.sh"), "deploy", sha],
            cwd=self.src, env=self.env(DEPLOY_SOAK_S=str(soak), DEPLOY_SOAK_EVERY_S="2", **more), capture_output=True, text=True,
            timeout=600, check=False, start_new_session=True,
        )  # fmt: skip
        with (self.c.logs / "deploys.log").open("a") as f:
            f.write(
                f"--- {sha[:7]} soak={soak} exit {done.returncode}\n{done.stdout}{done.stderr}\n"
            )
        for name in PORTS:
            if self.c.loaded(name):
                self.c.note_family(name)
        return done

    def start_at(self, sha: str) -> None:
        """A good deploy of `sha` to begin from."""
        self.c.stop_job("hub")
        for flag in (self.c.root / "state").glob("fail_bootstrap_*"):
            flag.unlink()
        (self.c.root / "state" / "google_away").unlink(missing_ok=True)
        done = self.run(sha)
        if done.returncode:
            raise RuntimeError(
                f"the drill's own deploy of {sha[:7]} failed: {(done.stdout + done.stderr)[-600:]}"
            )

    def deployed(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.c.data / "deploy"), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout.strip()

    def up(self) -> list[str]:
        """The services of the copy that do not answer."""
        return [name for name, port in PORTS.items() if self.c.answer("/healthz", port)[0] == 0]

    def plant(self, old: str, new: str) -> None:
        script = self.src / "scripts" / "prod.sh"
        text = script.read_text()
        if old not in text:
            raise RuntimeError(f"nothing to switch off: {old!r} is not in prod.sh")
        script.write_text(text.replace(old, new))

    def end(self) -> None:
        self.git("checkout", "-q", "--", "scripts/prod.sh")
        for name in PORTS:
            self.c.stop_job(name)


def deploys(c: copy.Copy) -> Deploys:
    got = getattr(c, "_deploys", None)
    if got is None:
        got = c._deploys = Deploys(c)  # type: ignore[attr-defined]
    return got


def _said(done: subprocess.CompletedProcess[str], *words: str) -> str:
    lines = [x for x in (done.stdout + done.stderr).splitlines() if any(w in x for w in words)]
    return " | ".join(lines[-3:])[:300] or "nothing"


def _google(c: copy.Copy, r: Result, planted: bool) -> None:
    d = deploys(c)
    d.start_at(d.a)
    try:
        if planted:
            d.plant(
                'if [ "$s" = brain-indexer ] && [ -f "$bad" ] && indexer_waits_outside; then continue; fi',
                ":",
            )
        (c.root / "state" / "google_away").write_text("")
        done = d.run(d.b)
        went = done.returncode == 0 and d.deployed() == d.b
        r.detected = "the deploy reads the indexer's answer: red because of Google"
        r.recovered = (
            "the release went through"
            if went
            else f"rolled back (exit {done.returncode}); Google being away took the release with it"
        )
        r.says = _said(done, "waits for", "ROLLBACK")
        r.colour = GREEN if went and not d.up() else RED
    finally:
        d.end()


@row(
    "deploy-google-away",
    "deploy",
    "Google away while a release goes out: the Brain's indexer stays red",
)
def deploy_google_away(c: copy.Copy, r: Result) -> None:
    _google(c, r, planted=False)


@row(
    "planted-old-google-check",
    "planted check",
    "the same with the old check (a red indexer is a failed release): must turn red",
)
def planted_google(c: copy.Copy, r: Result) -> None:
    _google(c, r, planted=True)


def _dies_later(c: copy.Copy, r: Result, soak: int) -> None:
    d = deploys(c)
    d.start_at(d.a)
    try:
        done = d.run(d.bad, soak=soak)
        back = done.returncode != 0 and d.deployed() == d.a
        r.detected = (
            "the watch after the last restart: the hub's process changed"
            if back
            else "not by the deploy"
        )
        r.recovered = (
            "rolled back to the release before; hub answers"
            if back
            else "the bad release stays live and dies every half minute"
        )
        r.says = _said(done, "soak", "ROLLBACK", "deployed")
        r.colour = GREEN if back and not d.up() else RED
    finally:
        d.end()


@row("deploy-bad-after-30s", "deploy", "a release whose hub passes its checks and dies 30 s later")
def deploy_bad_later(c: copy.Copy, r: Result) -> None:
    _dies_later(c, r, soak=60)


@row(
    "planted-no-soak",
    "planted check",
    "the same release with the watch after the restarts off: must turn red",
)
def planted_no_soak(c: copy.Copy, r: Result) -> None:
    _dies_later(c, r, soak=0)


@row("deploy-killed", "deploy", "the deploy killed (KILL) between stopping the hub and starting it")
def deploy_killed(c: copy.Copy, r: Result) -> None:
    d = deploys(c)
    d.start_at(d.a)
    try:
        (c.root / "state" / "kill_at_bootstrap").write_text("")
        done = d.run(d.b)
        if done.returncode >= 0:
            raise RuntimeError(
                f"the deploy was not killed: exit {done.returncode} {done.stdout[-300:]}"
            )
        took = copy.wait_for(c.up, 300, 2)  # the keeper loads it after two looks without it
        step = json.loads((c.data / "run" / "deploy.json").read_text())
        again = d.run(d.b)
        r.detected = f"written down: {step['step']} {step['service']}; the keeper loads what is left unloaded with no note"
        r.recovered = (
            f"{took:.0f} s" if took is not None else "the hub stays switched off (300 s watched)"
        ) + (
            f"; the next deploy {'starts and finishes' if again.returncode == 0 else 'FAILS: ' + again.stderr[-150:]}"
        )
        r.says = _said(again, "killed")
        r.colour = GREEN if took is not None and again.returncode == 0 else RED
    finally:
        (c.root / "state" / "kill_at_bootstrap").unlink(missing_ok=True)
        d.end()


def _rollback_fails(c: copy.Copy, r: Result, planted: bool) -> None:
    d = deploys(c)
    d.start_at(d.a)
    try:
        if planted:
            d.plant("          last_resort; mark failed\n", "          mark failed\n")
        # the hub cannot be loaded six times in a row: three tries of the release, three of the rollback
        (c.root / "state" / "fail_bootstrap_hub").write_text("6")
        done = d.run(d.b)
        off = d.up()
        if not off:
            off = [] if copy.wait_for(c.up, 5) is not None else ["hub"]
        r.detected = "the deploy: the release and then the rollback both fail to load the hub"
        r.recovered = (
            "every service loaded again by the last try"
            if not off
            else f"left switched off: {', '.join(off)}"
        )
        r.says = _said(done, "ROLLBACK", "NOT running")
        r.colour = GREEN if done.returncode != 0 and not off else RED
    finally:
        (c.root / "state" / "fail_bootstrap_hub").unlink(missing_ok=True)
        d.end()


@row("rollback-fails", "deploy", "a release fails and its rollback fails too (28 Nov)")
def rollback_fails(c: copy.Copy, r: Result) -> None:
    _rollback_fails(c, r, planted=False)


@row(
    "planted-no-last-resort",
    "planted check",
    "the same with the last try to load what is off switched off: must turn red",
)
def planted_no_last_resort(c: copy.Copy, r: Result) -> None:
    _rollback_fails(c, r, planted=True)
