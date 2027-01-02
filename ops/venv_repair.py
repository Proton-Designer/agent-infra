"""THE HUB'S PYTHON FOLDER (.venv of the deploy), mended by the keeper. Standard library only, no syntax newer than Python 3.9.

`uv run` mended a missing or half-built .venv at every start; a service that starts from `.venv/bin/python` has nobody doing that.
Here the keeper does. BROKEN = no `.venv/bin/python` that can be run, or, while one of the services is not well, one that does not
start, or an import of what the services start that fails for a module that is not this project's own (a fault in our code is a
release's fault, not the folder's).

HUB_VENV_REPAIR (environment or prod.env): `practice` (default) writes one line that it would; `on` runs `uv sync --frozen
--no-dev` in the deploy folder, once (at most 10 minutes), in a process of its own that holds the deploy lock, so no deploy runs
beside it; `off` does nothing. One try a day and release: a try that failed is told, and the next is a day
later or after the next deploy. A sound .venv is never touched.

As a program: `venv_repair.py <data> <deploy>` is that one try."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hold  # noqa: E402
import incidents  # noqa: E402

SERVICES = ("hub", "brain-mcp", "brain-indexer")  # the ones that start from the .venv
MODULES = ("hub.app", "brain.mcp.__main__", "brain.cli")  # what they import
OURS = ("hub", "brain", "ops", "hub_teams", "hub_node", "hub_channel")
AGAIN_S = 86400
PROBE_S = 10  # a keeper run ends itself after 45 s; the imports take about 2
SYNC_S = 600  # every `uv sync` of the one try together: the deploy lock is held all that time
NO_PYTHON = "its Python is not there"
NO_START = "its Python does not start"
MISSING = "a package is missing or half there"
# what Ayman can do, by what is wrong
BY_SYNC = "A deploy mends it, or `uv sync --frozen --no-dev` in the deploy folder."
BY_PYTHON = (
    "`uv sync` cannot do that by itself: reinstall the Python it was made from, or move .venv aside and run "
    "`uv sync --frozen --no-dev` in the deploy folder."
)
# a plain sync takes a half-there package for installed, and so does a deploy's
BY_REINSTALL = (
    "Once there is a network: `uv sync --frozen --no-dev --reinstall` in the deploy folder."
)
BY_RELEASE = (
    "That points at the release rather than the network: a deploy of a fixed release mends it."
)
NOT_THE_FOLDER = (
    errno.EAGAIN,
    errno.ENOMEM,
    errno.EMFILE,
    errno.ENFILE,
)  # the Mac is full, not the folder broken


def deploy_dir(data: str) -> str:
    return os.environ.get("AGENT_INFRA_DEPLOY") or os.path.join(data, "deploy")


def _python(deploy: str) -> str:
    return os.path.join(deploy, ".venv", "bin", "python")


def _memory(run: str) -> str:
    return os.path.join(run, "venv.json")


def read(path: str) -> dict:
    try:
        with open(path) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def write(path: str, doc: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


def _sentence(run: str) -> str:
    return os.path.join(run, "say", "keeper-venv.txt")


def say(run: str, text: str) -> None:
    """A sentence for Ayman, sent once by scripts/heartbeat.sh; "" takes it back."""
    path = _sentence(run)
    if text:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(text + "\n")
    elif os.path.exists(path):
        os.unlink(path)


def _note(run: str, what: str, did: str, held: bool | None) -> None:
    try:
        line = incidents.add(run, "venv:keeper", what, did, held, "keeper")
    except OSError:
        return
    print("keeper: {at} {key} {what}; {did}".format(**line), file=sys.stderr, flush=True)


def _tell(run: str, memory: dict, why: str, by_hand: str = BY_SYNC) -> None:
    write(_memory(run), {**memory, "told": True})
    say(
        run,
        f"The hub's Python folder on the Mac Mini is broken and the keeper could not mend it: {why}. {by_hand}",
    )


def broken(deploy: str, run: str, imports: bool, wait: float = PROBE_S) -> str | None:
    """Why the .venv is broken; "" when it is sound; None when that cannot be told (too slow, or the Mac is out of room).
    `imports`: also try that the Python starts and what the services import, both within `wait` seconds."""
    python = _python(deploy)
    if not os.path.isfile(python) or not os.access(python, os.X_OK):
        return NO_PYTHON  # a link that points nowhere is no file either
    if not imports:
        return ""
    code = (
        "import importlib, sys\n"
        "try:\n"
        "    for name in sys.argv[1:]:\n"
        "        importlib.import_module(name)\n"
        "except ImportError as e:\n"
        "    print((e.name or '?').split('.')[0])\n"
        "    sys.exit(3)\n"
    )
    env = {"HOME": os.environ.get("HOME", "/"), "PATH": "/usr/bin:/bin", "PYTHONPATH": deploy}
    end = time.monotonic() + wait

    def probe(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603
            [python, "-B", "-c", *args],
            cwd=run, env=env, capture_output=True, text=True, timeout=max(1.0, end - time.monotonic()),
        )  # fmt: skip

    try:
        # by itself first: a Python whose base is half gone dies (a dyld error, a signal) before any import of ours
        if probe("pass").returncode != 0:
            return NO_START
        got = probe(code, *MODULES)
    except subprocess.TimeoutExpired:
        return None  # it hangs: not a reason to touch the folder
    except OSError as e:
        return None if e.errno in NOT_THE_FOLDER else NO_START
    name = got.stdout.split()[-1] if got.stdout.split() else "?"
    if got.returncode == 3 and name not in OURS:
        return f"{MISSING} ({name})"
    return ""


def release(run: str) -> str:
    """Which deploy this is, as scripts/prod.sh wrote it down; "" before the first."""
    got = read(os.path.join(run, "deploy.json"))
    return f"{got.get('to', '')} {got.get('at', '')}".strip()


def plan(mode: str, data: str, run: str, ok: dict, off: frozenset, now: float) -> str:
    """ "run" = a try is due now (and written down as made); "" = nothing to do in this run. `ok`: {service: does it answer},
    the installed ones only; `off`: switched off on purpose. The caller asks only when no deploy, pause or start is at work."""
    deploy = deploy_dir(data)
    wanted = [s for s in ok if s in SERVICES and s not in off]
    if mode == "off" or not wanted or not os.path.isfile(os.path.join(deploy, "uv.lock")):
        return ""
    memory = read(_memory(run))
    why = broken(deploy, run, imports=not all(ok[s] for s in wanted))
    if why == "" and os.path.exists(_sentence(run)):
        # sound again (somebody mended it, or a later try did): the sentence is taken back, whatever the memory says by now
        say(run, "")
        if memory.get("told"):
            write(_memory(run), {**memory, "told": False})
    if not why:
        return ""
    at, real = memory.get("at"), mode == "on"
    tried = isinstance(at, (int, float)) and 0 <= now - at < AGAIN_S
    # a line practice wrote is not a try: the switch turned on the same day still gets one
    if tried and memory.get("release") == release(run) and (memory.get("real") or not real):
        # no second try; but a folder that is broken (again, or still, after a try that never came to its end) is told once
        if real and not memory.get("told"):
            _tell(run, memory, "it is broken again after today's one try")
        return ""
    write(
        _memory(run), {"at": now, "release": release(run), "real": real, "why": why, "told": False}
    )
    if not real:
        _note(run, f"the hub's Python folder is broken: {why}", "would run uv sync", None)
        return ""
    return "run"


def start(data: str) -> None:
    """The try, in a process of its own: it may take longer than a keeper run, and launchd ends that run's group with it."""
    subprocess.Popen(  # noqa: S603
        [sys.executable, "-I", "-S", "-B", os.path.abspath(__file__), data, deploy_dir(data)],
        stdin=subprocess.DEVNULL, start_new_session=True,
    )  # fmt: skip


# ----------------------------------------------------------------------------------------------------------- the one try


def find_uv() -> str:
    """The keeper's job has a bare PATH, so the usual places are looked at too."""
    asked = os.environ.get("AGENT_INFRA_UV")
    places = [asked] if asked else []
    if not asked:
        places = [
            os.path.expanduser("~/.local/bin/uv"),
            "/opt/homebrew/bin/uv",
            "/usr/local/bin/uv",
        ]
    return next((p for p in places if p and os.path.isfile(p) and os.access(p, os.X_OK)), "")


def _sync(uv: str, deploy: str, extra: list, limit: float) -> bool:
    env = {
        k: v for k, v in os.environ.items() if k in ("HOME", "TMPDIR", "USER", "LANG") or k.startswith("UV_")
    }  # fmt: skip
    env["PATH"] = f"{os.path.dirname(uv)}:/usr/bin:/bin"
    command = [uv, "sync", "--frozen", "--no-dev", "--project", deploy, *extra]
    try:
        return subprocess.run(command, cwd=deploy, env=env, timeout=limit).returncode == 0  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return False


def work(data: str, deploy: str) -> int:
    run = os.path.join(data, "run")
    fd = hold.take(data)  # the deploy lock: a deploy syncs this folder too
    if fd is None:
        write(_memory(run), {})  # not a try: asked again when the deploy is over
        return 0
    try:
        why = read(_memory(run)).get("why") or "it was broken"
        uv = find_uv()
        by_hand, still = BY_SYNC, None
        if not uv:
            failed = "uv is not on this Mac"
        else:
            failed = "uv could not mend it (no network?)"
            if why == NO_START:  # uv stops at a Python it cannot ask
                failed, by_hand = "its Python does not start and uv cannot mend that", BY_PYTHON
            # what is in uv's cache first, so that no network is needed; a sync that finds nothing amiss in a half-there package
            # is followed by one that puts every package in again
            end = time.monotonic() + SYNC_S
            for extra in (["--offline"], [], ["--reinstall"]):
                left = end - time.monotonic()
                if left <= 0:
                    failed, by_hand = "uv did not finish in 10 minutes", BY_SYNC
                    break
                if not _sync(uv, deploy, extra, left):
                    # only this one puts a half-there package in again: if it did not go through, the release is not to blame
                    if extra == ["--reinstall"] and still and still.startswith(MISSING):
                        failed = (
                            f"{still}, and uv could not put the packages in again (no network?)"
                        )
                        by_hand = BY_REINSTALL
                    continue
                # a longer look than the keeper's own: nothing is compiled yet in a folder that was just filled
                still = broken(deploy, run, imports=True, wait=60)
                if still == "":
                    failed = ""
                    break
                failed = f"uv sync ran, but {still or 'the folder could not be checked afterwards'}"
                by_hand = (
                    BY_PYTHON
                    if still == NO_START
                    else BY_RELEASE
                    if still and still.startswith(MISSING)
                    else BY_SYNC
                )
        if failed:
            _note(run, f"the hub's Python folder is broken: {why}", f"not mended: {failed}", False)
            _tell(run, read(_memory(run)), failed, by_hand)
            return 1
        _note(run, f"the hub's Python folder was broken: {why}", "ran uv sync", True)
        say(run, "")
    finally:
        os.close(fd)
    return 0  # launchd starts them: it keeps a job whose program was missing and starts it as soon as that is there (tried)


if __name__ == "__main__":
    sys.exit(work(sys.argv[1], sys.argv[2]))
