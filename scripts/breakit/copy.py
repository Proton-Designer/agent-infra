"""The separate copy the drill breaks: its own root folder, drill ports, drill launchd labels, its own database and tokens, an
alarm address that is a little server of the drill, and its own tmux server folder. Services run under launchd as the live ones
do (RunAtLoad + KeepAlive), so a restart measured here is a real one."""

from __future__ import annotations

import http.server
import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from scripts.breakit import guard, ledger

REPO = Path(__file__).resolve().parents[2]
BASE = Path.home() / ".local" / "state" / "agent-infra-drill"
HUB_PORT, BRAIN_PORT, INDEXER_PORT, ALARM_PORT = 18700, 18710, 18711, 18790
PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# what scripts/watchdog.sh is given as launchctl: it knows the live labels, so this turns each into the drill's, and refuses
# everything but looking and signalling
LAUNCHCTL_SHIM = """#!{python}
import os, sys
verb, target = sys.argv[1], sys.argv[-1]
if verb not in ("print", "kill"):
    sys.exit(64)
domain, _, label = target.rpartition("/")
if not label.startswith("com.agent-infra."):
    sys.exit(64)
args = sys.argv[1:-1] + [domain + "/" + {prefix!r} + label.removeprefix("com.agent-infra.")]
os.execv("/bin/launchctl", ["launchctl", *args])
"""


def launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/launchctl", *args], capture_output=True, text=True, timeout=30, check=False
    )


def chain(
    repo: Path,
    argv: list[str],
    name: str = "",
    data: Path | None = None,
    takeover: str = "practice",
) -> list[str]:
    """The live jobs' shape: launchd starts a parent (live: `uv run`), that runs ops/supervise.py, that runs the service. A
    plain shell stands in for the parent, and `exit $?` keeps it from turning into its child. The flags go only to code that
    takes them: an older supervise.py would try to run `--name`."""
    flags = (
        ["--name", name, "--run-dir", str(data / "run"), "--takeover", takeover, "--"]
        if name and data and "--takeover" in (repo / "ops" / "supervise.py").read_text()
        else []
    )
    wrapper = [
        sys.executable,
        "-I",
        "-S",
        str(repo / "ops" / "supervise.py"),
        *flags,
    ]  # as `ops run` execs it
    return ["/bin/sh", "-c", '"$0" "$@"; exit $?', *wrapper, *argv]


def job(name: str) -> str:
    return f"gui/{os.getuid()}/{guard.label(guard.LABEL_PREFIX + name)}"


class Alarms:
    """The drill's stand-in for ntfy and for the off-site ping address: it keeps what arrives, with the time."""

    def __init__(self, port: int = ALARM_PORT) -> None:
        guard.port(port, free=True)
        self.got: list[tuple[float, str, str]] = []
        self.refusing = False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _take(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(
                    errors="replace"
                )
                if not outer.refusing:
                    outer.got.append((time.time(), self.path, body))
                self.send_response(500 if outer.refusing else 200)
                self.end_headers()

            do_GET = do_POST = do_PUT = _take

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def since(self, at: float, path: str = "/needs-you") -> list[tuple[float, str]]:
        return [(t, body) for t, p, body in self.got if t >= at and p == path]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Copy:
    def __init__(self, base: Path = BASE, repo: Path = REPO) -> None:
        self.base = guard.root(base, Path.home())
        self.base.mkdir(parents=True, exist_ok=True)
        self.repo = repo
        self.lock = ledger.only_one(self.base)
        self.ledger = ledger.Ledger(self.base / "started.jsonl")
        if left := self.ledger.end_all():  # what an earlier run that crashed left behind
            print("ended what an earlier run left:", ", ".join(left))
        self.root = self.base / time.strftime("run-%H%M%S")
        for name in ("home", "tmp", "tmux", "data", "logs", "jobs", "bin", "state"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "hub").mkdir(exist_ok=True)
        (self.root / "tmux" / f"tmux-{os.getuid()}").mkdir(
            mode=0o700, exist_ok=True
        )  # tmux -S needs the folder
        self.data, self.logs = self.root / "data", self.root / "logs"
        self.db = self.data / "hub" / "hub.db"  # where ops looks for it
        shim = self.root / "bin" / "launchctl"
        shim.write_text(LAUNCHCTL_SHIM.format(python=sys.executable, prefix=guard.LABEL_PREFIX))
        shim.chmod(0o755)
        self.tokens: dict[str, str] = {}
        self.alarms: Alarms | None = None

    # ------------------------------------------------------------------------------------------------------- settings

    def env(self, **more: str) -> dict[str, str]:
        """Built from nothing: no setting of the session that runs the drill gets into the copy."""
        base = {
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root / "tmp"),
            "TMUX_TMPDIR": str(self.root / "tmux"),
            "PATH": PATH,
            "PYTHONPATH": str(self.repo),
            "AGENT_INFRA_DATA": str(self.data),
            "AGENT_INFRA_LOGS": str(self.logs),
            "AGENT_JOBS_DIR": str(self.root / "state" / "jobs"),
            "TEAMS_STATE_DIR": str(self.root / "state" / "teams"),
            "HUB_DB_PATH": str(self.db),
            "HUB_PORT": str(HUB_PORT),
        }
        return guard.env({**base, **more}, self.root)

    # ------------------------------------------------------------------------------------------------------- start

    def cli(self, *args: str) -> str:
        done = subprocess.run(
            [sys.executable, "-m", "hub", *args], cwd=self.root, env=self.env(), capture_output=True, text=True, timeout=120, check=False
        )  # fmt: skip
        if done.returncode:
            raise RuntimeError(f"hub {' '.join(args[:2])} failed: {done.stderr[-800:]}")
        return done.stdout + done.stderr

    def make_token(self, name: str, *args: str) -> str:
        said = self.cli(*args)
        found = re.search(r"^token:\s+(\S+)$", said, re.M)  # as hub/cli.py prints it
        if not found:
            raise RuntimeError(f"no token in what `hub {' '.join(args[:2])}` said")
        self.tokens[name] = found.group(1)
        return self.tokens[name]

    def job_file(
        self, name: str, argv: list[str], env: dict[str, str], every: int | None = None
    ) -> Path:
        """The job's plist, written into the drill's folder and into the ledger; not loaded."""
        label = guard.label(guard.LABEL_PREFIX + name)
        log = str(self.logs / f"{name}.log")
        spec: dict[str, object] = {
            "Label": label, "ProgramArguments": argv, "WorkingDirectory": str(self.root), "EnvironmentVariables": env,
            "RunAtLoad": True, "ThrottleInterval": 10, "StandardOutPath": log, "StandardErrorPath": log,
        }  # fmt: skip
        spec.update({"StartInterval": every} if every else {"KeepAlive": True})
        path = self.root / "jobs" / f"{label}.plist"
        path.write_bytes(plistlib.dumps(spec))
        self.ledger.job(label)
        return path

    def start_job(
        self, name: str, argv: list[str], env: dict[str, str], every: int | None = None
    ) -> None:
        """A launchd job of the drill: kept alive, or run every `every` seconds."""
        path = self.job_file(name, argv, env, every)
        label = path.stem
        done = launchctl("bootstrap", f"gui/{os.getuid()}", str(path))
        if done.returncode:
            raise RuntimeError(f"launchd did not take {label}: {done.stderr.strip()}")

    def stop_job(self, name: str) -> None:
        launchctl("bootout", job(name))
        end = time.monotonic() + 15
        while self.loaded(name) and time.monotonic() < end:
            time.sleep(0.2)

    def loaded(self, name: str) -> bool:
        return launchctl("print", job(name)).returncode == 0

    def pid(self, name: str) -> int | None:
        """The pid launchd has for a job of the drill (the top of its chain)."""
        found = re.search(r"^\s*pid = (\d+)$", launchctl("print", job(name)).stdout, re.M)
        return int(found.group(1)) if found else None

    def family(self, name: str) -> list[int]:
        """The job's process and all under it, deepest last: ops/supervise.py and the service it runs."""
        top = self.pid(name)
        if top is None:
            return []
        rows = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        kids: dict[int, list[int]] = {}
        for line in rows.stdout.splitlines():
            pid, ppid = (int(x) for x in line.split())
            kids.setdefault(ppid, []).append(pid)
        out = [top]
        for pid in out:
            out.extend(kids.get(pid, []))
        return out

    def hub_command(self, module: str = "hub.serve") -> list[str]:
        return [sys.executable, "-m", module, "--host", "127.0.0.1", "--port", str(HUB_PORT)]

    def note_family(self, name: str) -> None:
        """Write the job's processes down: one under the wrapper has a session of its own and would outlive a bootout if the
        wrapper were killed."""
        for pid in self.family(name):
            self.ledger.process(pid, name)

    def start_hub(
        self, argv: list[str] | None = None, takeover: str = "practice", **settings: str
    ) -> None:
        end = time.monotonic() + 10
        while (
            guard.listening(HUB_PORT) and time.monotonic() < end
        ):  # the one just stopped is still letting go
            time.sleep(0.2)
        guard.port(HUB_PORT, free=True)
        command = chain(self.repo, argv or self.hub_command(), "hub", self.data, takeover)
        self.start_job("hub", command, self.env(**settings))

    def start_watchdog(self, mode: str = "on", every: int = 60) -> None:
        env = self.env(
            HUB_WATCHDOG=mode,
            LAUNCHCTL=str(self.root / "bin" / "launchctl"),
            HUB_HEARTBEAT_NTFY=f"http://127.0.0.1:{ALARM_PORT}/needs-you",
            WATCHDOG_HUB_URL=f"http://127.0.0.1:{HUB_PORT}/readyz",
            WATCHDOG_BRAIN_URL=f"http://127.0.0.1:{BRAIN_PORT}/healthz",
            WATCHDOG_INDEXER_URL=f"http://127.0.0.1:{INDEXER_PORT}/healthz",
        )
        self.start_job(
            "watchdog", ["/bin/bash", str(self.repo / "scripts" / "watchdog.sh")], env, every=every
        )

    def start_heartbeat(self) -> None:
        env = self.env(
            HUB_TOKEN_HEARTBEAT=self.tokens["heartbeat"],
            HUB_HEARTBEAT_URL=f"http://127.0.0.1:{ALARM_PORT}/ping",
            HUB_HEARTBEAT_NTFY=f"http://127.0.0.1:{ALARM_PORT}/needs-you",
            HUB_HEARTBEAT_HUB_URL=f"http://127.0.0.1:{HUB_PORT}",
            HUB_HEARTBEAT_BRAIN_URL=f"http://127.0.0.1:{BRAIN_PORT}/healthz",
        )
        self.start_job(
            "heartbeat", ["/bin/bash", str(self.repo / "scripts" / "heartbeat.sh")], env, every=60
        )

    def prepare(self) -> None:
        """A database of its own, the heartbeat's token, the alarm address, the hub and the two jobs that watch it."""
        self.make_token("owner", "init")
        self.make_token(
            "heartbeat",
            "agent",
            "create",
            "heartbeat",
            "--kind",
            "sdk_worker",
            "--tier",
            "local",
            "--scopes",
            "hub:read",
        )
        self.alarms = Alarms()
        self.start_hub(
            self.hub_command("scripts.breakit.faulty_hub"),
            DRILL_FAULT=str(self.root / "state" / "fault"),
        )
        self.start_watchdog()
        self.start_heartbeat()

    # ------------------------------------------------------------------------------------------------------- look

    def answer(
        self, path: str = "/readyz", port: int = HUB_PORT, timeout: float = 3.0
    ) -> tuple[int, dict]:
        """(status, body) of the copy's service; (0, {}) when nothing came back."""
        url = guard.url(f"http://127.0.0.1:{port}{path}")
        try:
            with urllib.request.urlopen(url, timeout=timeout) as got:  # noqa: S310 (checked just above)
                status, raw = got.status, got.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (OSError, ValueError):
            return 0, {}
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        return status, body if isinstance(body, dict) else {}

    def ready(self) -> bool:
        """At work. The chat clean-up's first pass comes two minutes after a start and its limit is hours: not waited for."""
        status, body = self.answer()
        waiting = set(body.get("not_heard_yet") or []) - {"chat clean-up"}
        return status == 200 and body.get("status") == "ready" and not waiting

    def up(self) -> bool:
        return self.answer("/healthz")[0] == 200

    def close(self) -> list[str]:
        from scripts.breakit import team  # it imports this module

        team.end(self)
        ended = self.ledger.end_all()
        if self.alarms:
            self.alarms.close()
        os.close(self.lock)
        return ended


def wait_for(said, limit_s: float, every: float = 0.5) -> float | None:
    """Seconds until `said()` was true, or None after `limit_s`."""
    start = time.monotonic()
    while True:
        if said():
            return time.monotonic() - start
        if time.monotonic() - start >= limit_s:
            return None
        time.sleep(every)
