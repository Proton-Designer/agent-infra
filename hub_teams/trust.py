"""Folder trust for a team's OWN home directory, written into Claude Code's config before a member is launched (TASK-204 review), so
that no code ever has to say yes to a prompt it read off the screen. The key is `projects[<real path>].hasTrustDialogAccepted`
(Claude Code 2.1.332). Only that one directory; never the user's home or anything above it.

EVERY Claude Code session writes that file and it holds the user's whole configuration, so a write here must never lose one of theirs.
THE SHARED STEPS, identical in Jarvis's writer (l6_orchestrator/claude_trust.py):
 0. the key is already true -> nothing is written.
 1. Claude Code's own lock (2.1.332, proper-lockfile): mkdir `<config path as given, NOT realpath>.lock`. Stale = mtime older than 10 s
    (a holder refreshes every 5 s): rmdir and mkdir again. Waited for at most 2 s in 50 ms steps; still held -> write nothing.
 2. flock `<realpath config>.jarvis-lock`, non-blocking, waited for at most 1 s; else give the lock of step 1 back and write nothing.
 3. remove ONLY `<name>.jarvis-tmp-*` older than 60 s (left by a crashed write).
 4. temp `<name>.jarvis-tmp-XXXX.tmp`, fsync; the original's mtime_ns and size re-checked; atomic rename; at most 5 tries; nothing is
    renamed once the locks have been held 2 s or the lock directory is no longer the one we made.
 5. backups `<name>.jarvis-bak-<UTC>`, the last 5.
 6. release the flock, then rmdir the lock directory ONLY if it is the one we created. No other name is ever touched.
An unreadable file is left alone."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

TRIES = 5
BACKUPS = 5
BACKUP_MARK = ".jarvis-bak-"
TMP_MARK = ".jarvis-tmp-"
LOCK_SUFFIX = ".jarvis-lock"  # the shared lock: Jarvis's writer takes the same one
LOCK_WAIT_S = 1.0
CLAUDE_LOCK_WAIT_S = 2.0
CLAUDE_LOCK_STALE_S = 10.0
HOLD_MAX_S = 2.0  # Claude Code waits behind us
TMP_LEFTOVER_S = 60.0
log = logging.getLogger("hub_teams.trust")


def config_path(folder: Path | None = None) -> Path | None:
    """`folder` = the config folder of a second account; None = this process's own."""
    explicit = os.environ.get("TEAM_CLAUDE_CONFIG")
    if explicit:
        return Path(explicit)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None  # a test run never writes the real config
    if folder is not None:
        return folder / ".claude.json"
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


def _signature(path: Path) -> tuple[int, int] | None:
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return s.st_mtime_ns, s.st_size


def _temp(path: Path, data: bytes, mode: int) -> Path:
    """`data` in a new file beside `path`, flushed to disk."""
    fd, name = tempfile.mkstemp(prefix=path.name + TMP_MARK, suffix=".tmp", dir=path.parent)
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
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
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


def _sweep_leftovers(config: Path) -> None:
    """Temp copies left by a crashed write of ours (they hold the whole config). No other name is touched."""
    for p in config.parent.iterdir():
        try:
            if (
                p.name.startswith(config.name + TMP_MARK)
                and time.time() - p.lstat().st_mtime > TMP_LEFTOVER_S
            ):
                p.unlink()
        except OSError:
            continue


def _inode(path: Path) -> int | None:
    try:
        return path.lstat().st_ino
    except FileNotFoundError:
        return None


@contextmanager
def _claude_lock(config: Path) -> Iterator[Callable[[], bool]]:
    """Claude Code's own config lock. Yields "may I still commit?": the directory is the one we made and not held too long.
    TimeoutError (an OSError) when someone else keeps it; a lock we did not make is removed only when stale by Claude's rule."""
    lock = config.with_name(config.name + ".lock")
    end = time.monotonic() + CLAUDE_LOCK_WAIT_S
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            try:
                s = lock.lstat()
                if stat.S_ISDIR(s.st_mode) and time.time() - s.st_mtime > CLAUDE_LOCK_STALE_S:
                    os.rmdir(lock)  # fails unless it is an empty directory
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= end:
                raise TimeoutError("Claude Code's config lock stayed held") from None
            time.sleep(0.05)
    mine, since = _inode(lock), time.monotonic()
    try:
        yield lambda: _inode(lock) == mine and time.monotonic() - since < HOLD_MAX_S
    finally:
        if _inode(lock) == mine:
            try:
                os.rmdir(lock)
            except OSError:
                pass


def _attempt(config: Path, key: str, may_commit: Callable[[], bool]) -> bool | None:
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
        if not may_commit() or _signature(config) != before:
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


def _trusted(config: Path, key: str) -> bool:
    try:
        return json.loads(config.read_bytes())["projects"][key]["hasTrustDialogAccepted"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def ensure_trusted(home_dir: Path, config: Path | None = None) -> bool | None:
    """True = the key was written now; False = nothing to write (already true, or not a folder we may trust); None = it needs
    writing but could not be done now (a lock stayed held, the file kept changing): try again later."""
    config = config or config_path()
    real = Path(os.path.realpath(home_dir))
    user = Path(os.path.realpath(Path.home()))
    if config is None or not real.is_dir() or real == user or real in user.parents:
        return False
    target = Path(os.path.realpath(config))  # a symlinked config stays a symlink
    try:
        if _trusted(target, str(real)):
            return False  # nothing to write: take no lock at all
        with _claude_lock(config) as may_commit, _shared_lock(target):
            _sweep_leftovers(target)
            for _ in range(TRIES):
                done = _attempt(target, str(real), may_commit)
                if done is not None:
                    return done
                if not may_commit():
                    break
                time.sleep(0.05)
    except OSError as e:
        log.warning("config not written: %s", type(e).__name__)
        return None
    log.warning("config not written: it kept changing or the locks were held too long")
    return None
