"""AWAY, the supervisor's half: carries the offers of this machine's waiting tests to the hub and the answers back, and on the
machine that takes them runs one at a time.

A machine takes jobs only when somebody made the checkout for it: ~/agent-infra-jobs, a clone of its own with the file
.git/agent-jobs in it (docs/runbooks/linux-host.md). Nothing else there is ever used. What the hub hands over is a commit and test
names, never a command: the repository must be this checkout's own, the commit must be on a branch of its remote, and the names go
through `jobs.away_args` again. The tests run through this machine's own agent-job, without any hub token in their environment.

A network that fails, a hub that restarts, a machine that dies: the offer grows old and the job runs where it waits."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub_teams import jobs

CHECKOUT, MARK = "~/agent-infra-jobs", "agent-jobs"
BUSY_S, IDLE_S = 3.0, 5.0
TAIL_MAX = 8000
LEFT_OUT = "NOT run on"  # what the run says when it left tests out that only a Mac can run
SETUP_S = 600.0  # fetch and packages
KEEP_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "XDG_RUNTIME_DIR")

Call = Callable[[dict[str, Any]], dict[str, Any]]  # one POST to the hub


def tail_of(text: str) -> str:
    return "".join(c for c in text if c == "\n" or c.isprintable())[-TAIL_MAX:]


def waiting_offers(now: float) -> list[dict[str, Any]]:
    """The offers on this machine somebody still waits for; the files of the others go."""
    folder, out = jobs.state_dir() / jobs.AWAY_DIR, []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            if now - path.stat().st_mtime > jobs.AWAY_STALE_S:
                path.unlink(missing_ok=True)
                path.with_suffix(".answer").unlink(missing_ok=True)
                continue
        except OSError:
            continue
        if offer := jobs._read(path):  # noqa: SLF001
            out.append(offer)
    return sorted(out, key=lambda o: float(o.get("at") or 0))


def keep_answers(answers: Any) -> None:
    folder = jobs.state_dir() / jobs.AWAY_DIR
    for ident, answer in answers.items() if isinstance(answers, dict) else ():
        path = folder / f"{ident}.json"
        # the job may have ended meanwhile: an answer without its offer would stay for ever
        if re.fullmatch(r"[0-9a-f]{32}", str(ident)) and isinstance(answer, dict) and path.exists():
            jobs._Away._write(path.with_suffix(".answer"), answer)  # noqa: SLF001
            if not path.exists():
                path.with_suffix(".answer").unlink(missing_ok=True)


class Refused(Exception):
    """This machine does not run that; the words go back as the reason."""


class Taker:
    """Runs one job of another machine at a time, in the checkout made for it."""

    def __init__(self, checkout: Path | None = None) -> None:
        self.checkout = checkout or Path(CHECKOUT).expanduser()
        self.running = ""
        self.done: dict[str, Any] | None = None
        self._child: subprocess.Popen[bytes] | None = None
        self._stop = threading.Event()

    def ready(self) -> bool:
        return (self.checkout / ".git" / MARK).is_file()

    def start(self, job: dict[str, Any]) -> None:
        self.running, self.done = str(job.get("id")), None
        self._stop.clear()
        threading.Thread(target=self._work, args=(job,), daemon=True, name="away-job").start()

    def stop(self) -> None:
        """Nobody waits for it any more."""
        self._stop.set()
        child = self._child
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGTERM)  # agent-job ends its job's whole process group
            except (ProcessLookupError, PermissionError):
                pass

    def _work(self, job: dict[str, Any]) -> None:
        began, result = time.monotonic(), {"rc": -1, "tail": "", "why": ""}
        try:
            self._prepare(job)
            result = self._run(job)
        except Refused as e:
            result["why"] = str(e)
        except Exception as e:  # noqa: BLE001
            result["why"] = f"it could not be run there: {type(e).__name__}"
        self.done = {"id": self.running, "ran_s": time.monotonic() - began, **result}
        self.running = ""

    def _step(self, *argv: str) -> str:
        if self._stop.is_set():
            raise Refused("taken back")
        r = subprocess.run(argv, cwd=self.checkout, env=self._env(), capture_output=True, text=True, timeout=SETUP_S)  # fmt: skip
        if r.returncode:
            raise Refused(f"{argv[0]} {argv[1]} failed there")
        return r.stdout.strip()

    def _prepare(self, job: dict[str, Any]) -> None:
        commit, args = str(job.get("commit")), job.get("args")
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or not isinstance(args, list):
            raise Refused("not a job")
        if not all(isinstance(a, str) for a in args) or jobs.away_args(["pytest", *args])[0] != args:  # fmt: skip
            raise Refused("arguments that are not known here")
        if job.get("repo") != jobs.repo_name(str(self.checkout)):
            raise Refused("another repository")
        if self._step("git", "status", "--porcelain"):
            raise Refused("the checkout for jobs has changes in it")
        self._step("git", "fetch", "--quiet", "origin")
        # on a branch of the remote, so somebody who may push there put it there
        if not self._step("git", "branch", "-r", "--contains", commit):
            raise Refused("the remote does not have that commit")
        self._step("git", "checkout", "--quiet", "--detach", commit)
        self._step("uv", "sync", "--quiet", "--frozen")

    def _env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in KEEP_ENV if k in os.environ}

    def _run(self, job: dict[str, Any]) -> dict[str, Any]:
        # a test this machine cannot run fails it there (HUB_TESTS_STRICT), and it is not passed on again (AGENT_JOBS_HERE)
        env = {**self._env(), "HUB_TESTS_STRICT": "1", jobs.AWAY_HERE: "1", "AGENT_TEAM_AGENT": "away"}  # fmt: skip
        argv = [sys.executable, jobs.__file__, "test", "--what", "a job of another machine", "--",
                "uv", "run", "--no-sync", "pytest", *job["args"]]  # fmt: skip
        with tempfile.TemporaryFile() as out:
            child = subprocess.Popen(argv, cwd=self.checkout, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=subprocess.STDOUT, start_new_session=True)  # fmt: skip
            self._child = child
            if self._stop.is_set():  # taken back while it was being started
                self.stop()
            rc = child.wait()
            self._child = None
            out.seek(max(0, out.seek(0, os.SEEK_END) - 4 * TAIL_MAX))
            text = out.read().decode(errors="replace")
            if (
                rc == 0 and LEFT_OUT in text
            ):  # tests/platform_rules.py: macOS tests are left out there, not failed
                return {
                    "rc": -1,
                    "tail": tail_of(text),
                    "why": "green, but not every test was run there",
                }
            return {"rc": rc, "tail": tail_of(text), "why": ""}


class Carrier:
    """One call to the hub does both halves: what waits here, and what this machine can run."""

    def __init__(self, call: Call, taker: Taker | None = None, clock: Callable[[], float] = time.time) -> None:  # fmt: skip
        self.call, self.taker, self.clock = call, taker or Taker(), clock
        self.offered = False

    def round(self) -> float:
        """Do it once; how long to wait before the next."""
        offers, t = waiting_offers(self.clock()), self.taker
        ready = t.ready()
        if not (offers or self.offered or ready or t.running):
            return IDLE_S
        running = (
            t.running
        )  # before `done`: a job that ends between the two is then not read as lost
        done = t.done
        body: dict[str, Any] = {"offers": offers}
        if ready or running:
            body["taker"] = {
                "running": running or None,
                "done": done,
                "ready": ready and not running,
            }
        got = self.call(body)
        self.offered = bool(offers)
        keep_answers(got.get("offers"))
        if done is not None and t.done is done:
            t.done = None  # the hub has it
        if got.get("stop") and t.running == running:
            t.stop()
        elif isinstance(got.get("job"), dict) and not t.running:
            t.start(got["job"])
            return BUSY_S
        return BUSY_S if offers or t.running or t.done else IDLE_S
