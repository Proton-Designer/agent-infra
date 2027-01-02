"""The release's Python folder (.venv) is broken and the keeper mends it (ops/venv_repair.py). The copy gets a release folder of
its own (a clone with a real .venv, made by uv from its cache) and its hub starts from that Python with no `uv` above it, so
that nothing but the keeper can mend it: the folder gone, its Python a link that points nowhere, one package gone, and a sound
folder that must be left alone."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from scripts.breakit import copy, guard
from scripts.breakit.rows import GREEN, RED, Result, keeper_lines, row, said_since

PACKAGE = "aiosqlite"  # the hub cannot be imported without it
BACK_S = 420.0


def _uv() -> str:
    found = shutil.which("uv")
    if not found:
        raise RuntimeError("uv is not on the PATH of the drill")
    return found


def _mine() -> dict[str, str]:
    return {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}


def _uv_dirs() -> dict[str, str]:
    """uv's cache and its Pythons, which the copy's made-up home would hide: with them a sync needs no network."""
    ask = {"UV_CACHE_DIR": ("cache", "dir"), "UV_PYTHON_INSTALL_DIR": ("python", "dir")}
    return {
        name: subprocess.run(
            [_uv(), *args], env=_mine(), capture_output=True, text=True, timeout=60, check=True
        ).stdout.strip()
        for name, args in ask.items()
    }


def _release(c: copy.Copy) -> Path:
    folder = guard.inside(c.root / "release", c.root)
    if not folder.exists():
        subprocess.run(
            ["git", "clone", "-q", "--no-hardlinks", str(c.repo), str(folder)],
            check=True,
            timeout=120,
        )
    subprocess.run(
        [_uv(), "sync", "--frozen", "--no-dev", "--project", str(folder)],
        cwd=folder,
        env=_mine(),
        check=True,
        timeout=600,
    )
    return folder


def _python(folder: Path) -> Path:
    return folder / ".venv" / "bin" / "python"


def _hub_from(c: copy.Copy, folder: Path) -> None:
    """The copy's hub as a release without `uv` starts it: the job's program is the folder's own Python."""
    python, wrapper = str(_python(folder)), folder / "ops" / "supervise.py"
    guarded = ["--guard"] if '"--guard"' in wrapper.read_text() else []  # the start without `uv`
    argv = [python, "-I", "-S", str(wrapper), *guarded, "--", python, "-m", "hub.serve"]
    c.stop_job("hub")
    copy.wait_for(lambda: not guard.listening(copy.HUB_PORT), 20)
    c.start_job(
        "hub", [*argv, "--host", "127.0.0.1", "--port", str(copy.HUB_PORT)],
        c.env(PYTHONPATH=str(folder)),
    )  # fmt: skip
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError(
            f"the copy's hub did not start from its release (see {c.logs / 'hub.log'})"
        )


def _hub_pid(c: copy.Copy) -> int:
    family = c.family("hub")
    if len(family) < 2:
        raise RuntimeError("the copy's hub has no process under its wrapper")
    return family[-1]


def _take_package(folder: Path) -> None:
    """What `uv` would find after an install that ended half-way: the package and its record are not there."""
    (folder / "taken").mkdir(exist_ok=True)
    found = list((folder / ".venv").glob(f"lib/python*/site-packages/{PACKAGE}*"))
    if not found:
        raise RuntimeError(f"no {PACKAGE} in the release's .venv")
    for path in found:
        path.rename(folder / "taken" / path.name)


def _mend_row(c: copy.Copy, r: Result, broken: str, mode: str = "on") -> None:
    folder = _release(c)
    _hub_from(c, folder)
    c.stop_job("keeper")
    c.start_keeper(
        on="",
        every=60,
        AGENT_INFRA_DEPLOY=str(folder),
        AGENT_INFRA_UV=_uv(),
        HUB_VENV_REPAIR=mode,
        **_uv_dirs(),
    )
    try:
        (c.data / "run" / "venv.json").unlink(missing_ok=True)  # an earlier row's try counts for it
        time.sleep(10)
        before, sound = len(keeper_lines(c)), (folder / ".venv" / "pyvenv.cfg").stat().st_mtime
        old, t0 = _hub_pid(c), time.time()
        if broken == "folder":
            (folder / ".venv").rename(folder / f".venv-aside-{int(t0)}")
        elif broken == "link":  # the Python the folder was made from is not there any more
            _python(folder).unlink()
            _python(folder).symlink_to(folder / "no-such-python")
        elif broken == "package":
            _take_package(folder)
        if broken:
            os.kill(old, signal.SIGKILL)  # the next start is the first to miss it
        else:
            os.kill(old, signal.SIGSTOP)  # not answering, so the keeper tries the imports out
            try:
                time.sleep(200)
            finally:
                if copy.ledger.started_at(old) is not None:
                    os.kill(old, signal.SIGCONT)

        def back() -> bool:
            family = c.family("hub")
            return len(family) >= 2 and (not broken or family[-1] != old) and c.up()

        took = copy.wait_for(back, BACK_S if mode == "on" else 200, 5)
        if broken:
            time.sleep(5)  # the worker writes its line when it has looked at what it did
        lines = [x for x in keeper_lines(c)[before:] if x.startswith("venv:")]
        r.detected = lines[0] if lines else "no line about the Python folder"
        r.says = said_since(c, t0)
        if broken:
            r.recovered = (
                f"the hub at work again after {took:.0f} s"
                if took is not None
                else "the hub stays down"
            )
            mended = any(x.startswith("venv: ran uv sync") for x in lines)
            r.colour = GREEN if took is not None and mended else RED
        else:
            same = (folder / ".venv" / "pyvenv.cfg").stat().st_mtime == sound
            asked = (c.data / "run" / "venv.json").exists()
            r.recovered = "the folder was not touched" if same and not asked else "uv was set on it"
            r.note = "the hub frozen for 200 s, so that its imports were tried"
            r.colour = GREEN if same and not asked and not lines and took is not None else RED
        state = c.data / "run" / "venv.json"
        if state.exists():
            r.note = (
                r.note + " " if r.note else ""
            ) + f"[{json.loads(state.read_text()).get('why', '')}]"
    finally:
        c.stop_job("keeper")
        c.stop_job("hub")  # the next row starts the copy's usual hub
        copy.wait_for(lambda: not guard.listening(copy.HUB_PORT), 20)
        c.start_keeper()


@row("venv-broken", "deploy", "the release's .venv folder is gone and the hub has to start again")
def venv_broken(c: copy.Copy, r: Result) -> None:
    _mend_row(c, r, "folder")


@row("venv-broken-link", "deploy", "the release's .venv/bin/python is a link that points nowhere")
def venv_broken_link(c: copy.Copy, r: Result) -> None:
    _mend_row(c, r, "link")


@row("venv-broken-package", "deploy", "one package is gone from the release's .venv")
def venv_broken_package(c: copy.Copy, r: Result) -> None:
    _mend_row(c, r, "package")


@row("venv-sound", "deploy", "the hub does not answer and the .venv is sound: uv must not run")
def venv_sound(c: copy.Copy, r: Result) -> None:
    _mend_row(c, r, "")


@row(
    "planted-venv-practice",
    "planted check",
    "the folder gone with the repair in practice: must turn red",
)
def planted_venv(c: copy.Copy, r: Result) -> None:
    _mend_row(c, r, "folder", mode="practice")
