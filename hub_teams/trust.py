"""Folder trust for a team's OWN home directory, written into Claude Code's config before a member is launched (TASK-204 review), so
that no code ever has to say yes to a prompt it read off the screen. The key is `projects[<real path>].hasTrustDialogAccepted`
(Claude Code 2.1.332). Only that one directory; never the user's home or anything above it.

EVERY Claude Code session writes that file and it holds the user's whole configuration, so a write here must never lose one of theirs.
Same steps as Jarvis's writer (l6_orchestrator/claude_trust.py, TASK-208), under THE SHARED LOCK `<config>.jarvis-lock` (flock,
exclusive), so our two writers never race each other: nothing is written when the key is already true; otherwise read, change, write a
temp file beside it, fsync, check the original is still the very file that was read, and only then rename over it (else start again,
at most 5 times). An unreadable file is left alone. The replaced version is kept as a timestamped backup (the last 5). Claude Code takes
no lock of ours, so a write landing in the instant between that last check and the rename could still be lost: the backup is for that."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

TRIES = 5
BACKUPS = 5
BACKUP_MARK = ".agent-teams-bak-"
LOCK_SUFFIX = ".jarvis-lock"  # the shared lock: Jarvis's writer takes the same one
LOCK_WAIT_S = 10.0  # the supervisor must not hang on a holder that never lets go


def config_path() -> Path | None:
    explicit = os.environ.get("TEAM_CLAUDE_CONFIG")
    if explicit:
        return Path(explicit)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None  # a test run never writes the real config
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return s.st_mtime_ns, s.st_size, s.st_ino


def _temp(path: Path, data: bytes, mode: int) -> Path:
    """`data` in a new file beside `path`, flushed to disk."""
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(name, mode)
    except OSError:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _backup(path: Path, data: bytes, mode: int) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%f")
    saved = path.with_name(path.name + BACKUP_MARK + stamp)
    _temp(path, data, mode & 0o600).replace(saved)
    return saved


def _prune(path: Path) -> None:
    for extra in sorted(path.parent.glob(path.name + BACKUP_MARK + "*"))[:-BACKUPS]:
        extra.unlink(missing_ok=True)


@contextmanager
def _shared_lock(config: Path) -> Iterator[None]:
    """flock on `<config>.jarvis-lock`; TimeoutError (an OSError) when it stays held."""
    fd = os.open(config.with_name(config.name + LOCK_SUFFIX), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("the config lock stayed held") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _attempt(config: Path, key: str) -> bool | None:
    """True = written, False = nothing to do or not ours to touch, None = the file moved under us (try again)."""
    before = _signature(config)
    try:
        raw = config.read_bytes() if before else b""
        data = json.loads(raw) if before else {}
        mode = stat.S_IMODE(config.stat().st_mode) if before else 0o600
    except FileNotFoundError:
        return None
    except ValueError:
        return False  # unreadable: never written over
    if not isinstance(data, dict) or not isinstance(data.setdefault("projects", {}), dict):
        return False
    project = data["projects"].setdefault(key, {})
    if not isinstance(project, dict) or project.get("hasTrustDialogAccepted") is True:
        return False
    project["hasTrustDialogAccepted"] = True
    tmp = _temp(config, json.dumps(data, indent=2).encode(), mode)
    saved = None
    try:
        if before:
            saved = _backup(config, raw, mode)
        _before_commit()
        if _signature(config) != before:
            if saved is not None:  # that version was never replaced: its copy backs up nothing
                saved.unlink(missing_ok=True)
            return None
        if before:
            os.replace(tmp, config)
            _prune(config)
        else:
            try:
                os.link(tmp, config)  # never over a file that appeared meanwhile
            except FileExistsError:
                return None
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _before_commit() -> None:
    """Tests interpose another writer here."""


def ensure_trusted(home_dir: Path, config: Path | None = None) -> bool:
    """True when the key was written now."""
    config = config or config_path()
    real = Path(os.path.realpath(home_dir))
    user = Path(os.path.realpath(Path.home()))
    if config is None or not real.is_dir() or real == user or real in user.parents:
        return False
    config = Path(os.path.realpath(config))  # a symlinked config stays a symlink
    try:
        with _shared_lock(config):
            for attempt in range(TRIES):
                done = _attempt(config, str(real))
                if done is not None:
                    return done
                time.sleep(0.05 * (attempt + 1))
    except OSError:
        return False
    return False
