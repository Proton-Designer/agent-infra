"""Faults of what the hub writes: backups, logs and the disk under its database, on the copy."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ops import backup, services
from scripts.breakit import copy, guard
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row, said_since


def ops(c: copy.Copy, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "ops", *args], cwd=c.root, env=c.env(), capture_output=True, text=True, timeout=300, check=False)  # fmt: skip


@row(
    "backup-fails",
    "backups 03:15",
    "the nightly backup cannot write (its folder takes no new file)",
)
def backup_fails(c: copy.Copy, r: Result) -> None:
    folder = c.data / "backups" / "hub"
    assert ops(c, "backup").returncode == 0
    newest = backup.latest(folder)
    assert newest
    os.chflags(
        folder, stat.UF_IMMUTABLE
    )  # the backup sets the folder's mode back itself, so a mode would not stop it
    t0 = time.time()
    try:
        time.sleep(1.1)  # the next file must have another name
        done = ops(c, "backup")
        if not done.returncode:
            raise RuntimeError("the fault did not bite: the backup was written")
        time.sleep(5)
        last = (done.stderr.strip().splitlines() or ["no message"])[-1][-120:]
        con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
        since = datetime.fromtimestamp(t0, UTC).isoformat()[:19]
        got = con.execute("SELECT body FROM messages WHERE created_at >= ?", (since,)).fetchall()
        con.close()
        told = "; ".join(str(body)[:90] for (body,) in got) or "nothing"
        said = [str(body) for (body,) in got] + [
            body for _, body in (c.alarms.since(t0) if c.alarms else [])
        ]
        heard = any(
            "backup" in x.lower() for x in said
        )  # the copy's other alarms (no Brain here) tell nothing of this fault
        r.says = f"the run ends {done.returncode}: {last}; alarm address: {said_since(c, t0)}; messages: {told}"
    finally:
        os.chflags(folder, 0)
    stamp = services.newest_backup_time(folder)
    assert stamp
    later = {h: services.backup_row(stamp, stamp + timedelta(hours=h)).state for h in (29, 31, 73)}
    r.detected = f"only when somebody asks for status (made-up clock: {', '.join(f'{h} h {s}' for h, s in later.items())})"
    r.recovered = "the next night's run, if the cause is gone by then"
    r.colour = GREEN if heard else RED
    r.note = "one failure: the hub team's lead is told (no such team on the copy); twice in a row: backup-fails-told"


@row("backup-damaged", "backups 03:15", "the newest backup file overwritten in the middle")
def backup_damaged(c: copy.Copy, r: Result) -> None:
    folder = c.data / "backups" / "hub"
    assert ops(c, "backup").returncode == 0
    newest = backup.latest(folder)
    assert newest
    with newest.open("r+b") as f:
        f.seek(4096 * 3)
        f.write(os.urandom(4096 * 20))
    t0 = time.time()
    done = ops(c, "restore-check", str(newest))
    r.detected = (
        "by the restore check (the daily drill runs it)"
        if done.returncode
        else "NOT by the restore check"
    )
    time.sleep(1.1)
    assert ops(c, "backup").returncode == 0
    good = backup.latest(folder)
    assert good and good != newest
    r.recovered = (
        "the next backup is a whole one"
        if not ops(c, "restore-check", str(good)).returncode
        else "the next backup is bad too"
    )
    r.says = (
        f"restore-check ends {done.returncode}: {done.stderr.strip()[-100:]}; {said_since(c, t0)}"
    )
    r.colour = GREEN if done.returncode else RED


@row("log-grows", "log rotation", "a service's log at 30 MB, three times its limit")
def log_grows(c: copy.Copy, r: Result) -> None:
    log = c.logs / "grown.log"
    log.write_bytes(b"x" * (30 * 1024 * 1024))
    t0 = time.time()
    time.sleep(70)  # a round of the watchdog and the heartbeat
    before = log.stat().st_size
    r.detected = (
        "not looked for between nightly runs" if before > 10 * 1024 * 1024 else "rotated by itself"
    )
    assert ops(c, "backup").returncode == 0
    r.recovered = f"rotated by the nightly backup job, up to 24 h later ({before // 2**20} MB to {log.stat().st_size // 2**20} MB)"
    r.says = said_since(c, t0)
    r.colour = GREEN if log.stat().st_size == 0 else RED


# --------------------------------------------------------------------------------------------------------------- the disk


DISK_MB = 2600  # a little over the hub's own line of 2 GB, so that its disk look is content before the fill
REAL_MB = 300  # what the drill may take of the Mini's own disk; the image is sparse, the ballast is set aside and never written
ROOM_GB = 15  # free on the Mini's disk, or the row does not start
TOLD_S = 480  # the hub's disk look may be silent for 5 minutes, its alarm looks each half minute
CLEAR_S = 240


def real_free(at: Path) -> int:
    return shutil.disk_usage(at).free


def _attach(c: copy.Copy, size_mb: int) -> Path:
    """A disk of the drill's own, mounted in its folder. Its image file holds only what is really written to it."""
    image, mount = c.root / "small.sparseimage", guard.inside(c.root / "disk", c.root)
    mount.mkdir(exist_ok=True)
    for args in (
        ["create", "-size", f"{size_mb}m", "-type", "SPARSE", "-fs", "APFS", "-volname", "drill", str(image)],
        ["attach", str(image), "-mountpoint", str(mount), "-nobrowse"],
    ):  # fmt: skip
        done = subprocess.run(
            ["/usr/bin/hdiutil", *args], capture_output=True, text=True, timeout=120, check=False
        )
        if done.returncode:
            raise RuntimeError(f"hdiutil {args[0]}: {done.stderr.strip()[-200:]}")
    c.ledger.mount(mount)
    return mount


def _set_aside(fd: int, size: int) -> None:
    """The file system keeps `size` more bytes for this file; nothing is written (F_PREALLOCATE = 42, which
    Python has no name for: all of it, from the end of the file, or an error)."""
    fcntl.fcntl(fd, 42, struct.pack("=Iiqqq", 4, 3, 0, size, 0))


def fill(mount: Path, real_mb: int = REAL_MB) -> None:
    """Take all the room of the drill's own disk: set aside first, then written to the last byte. Only on a mounted one, never
    more than its size set aside and `real_mb` written: on a lost mount the same folder is the Mini's own disk."""
    if not os.path.ismount(mount):
        raise guard.Refused(f"no disk is mounted at {mount}: nothing is written")
    with (mount / "ballast").open("wb") as f:
        size, left = 64 << 20, DISK_MB << 20
        while size >= 4096 and left > 0:
            try:
                _set_aside(f.fileno(), size)
                left -= size
            except OSError:
                size //= 4
    with contextlib.suppress(OSError), (mount / "ballast-written").open("wb", buffering=0) as f:
        for _ in range(real_mb * 16):
            f.write(b"\0" * (64 << 10))


def _empty(mount: Path) -> None:
    for name in ("ballast", "ballast-written"):
        (mount / name).unlink(missing_ok=True)


def _write_row(c: copy.Copy, size: int = 20) -> str:
    """One real write through the hub's API, as the owner: its status code."""
    url = guard.url(f"http://127.0.0.1:{copy.HUB_PORT}/v1/rooms/room-ops/messages")
    req = urllib.request.Request(url, data=json.dumps({"body": "drill write ".ljust(size, "x")}).encode(), headers={"Authorization": f"Bearer {c.tokens['owner']}", "Content-Type": "application/json"})  # fmt: skip  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=20) as got:  # noqa: S310
            return str(got.status)
    except urllib.error.HTTPError as e:
        return str(e.code)
    except OSError as e:
        return type(e).__name__


def _kept(db: Path) -> tuple[int, str]:
    """(how many of the drill's own writes the database holds, what its own check says)."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        n = con.execute("SELECT COUNT(*) FROM messages WHERE body LIKE 'drill write %'").fetchone()
        return n[0], con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        con.close()


def _disk_full(c: copy.Copy, r: Result, **planted: str) -> None:
    if real_free(c.root) < ROOM_GB << 30:
        raise guard.Refused(f"under {ROOM_GB} GB free on the Mini's own disk: this row waits")
    assert c.alarms
    begun = time.time()  # the alarms of another row of this run do not count
    mount = _attach(c, DISK_MB)
    c.stop_job("hub")
    on_disk = mount / "hub.db"
    assert ops(c, "restore-check", str(c.data / "hub" / "hub.db")).returncode == 0
    backup.backup_sqlite(c.data / "hub" / "hub.db", mount / "seed")
    os.replace(backup.latest(mount / "seed"), on_disk)  # type: ignore[arg-type]
    # the live hub's off-site alarm is on (HUB_DEADMAN), and it is what tells Ayman of a part that stopped: on here as well
    c.start_hub(
        hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"), HUB_DB_PATH=str(on_disk), HUB_DEADMAN="on",
        DRILL_PUSH=f"http://127.0.0.1:{copy.ALARM_PORT}/phone", **planted,
    )  # fmt: skip
    try:
        if copy.wait_for(c.up, 90) is None:
            raise RuntimeError("the hub did not start on the small disk")
        c.note_family("hub")
        had = _kept(on_disk)[0]
        if not (first := _write_row(c)).startswith("20"):
            raise RuntimeError(f"a write before the fill: {first}")
        if copy.wait_for(c.ready, 240, 2) is None or c.alarms.since(begun, "/phone"):
            raise RuntimeError(f"not a whole hub before the fill: {c.answer()[1]}")
        t0 = time.time()
        fill(mount)
        codes = []
        for _ in range(28):  # under the send limit of 30 a minute
            codes.append(_write_row(c, 15_000))
            if not codes[-1].startswith("20"):
                break
        if codes[-1].startswith("20"):
            raise RuntimeError(
                f"the full disk did not stop a write in {len(codes)} of 15 KB: not a test of it"
            )
        phone = lambda: c.alarms.since(t0, "/phone") if c.alarms else []  # noqa: E731
        copy.wait_for(phone, TOLD_S, 2)
        time.sleep(60)  # a second alarm about the same thing would come now
        rang = phone()
        late = [x["part"] for x in c.answer()[1].get("late", [])]
        r.detected = (
            f"write {len(codes)} of 15 KB fails with {codes[-1]}; "
            + (
                f"his phone after {rang[0][0] - t0:.0f} s"
                if rang
                else f"nothing on his phone within {TOLD_S} s"
            )  # fmt: skip
            + f"; /readyz: {late or 'ready'}"
        )
        r.says = "; ".join(body for _, body in rang) or "nothing"

        t1 = time.time()
        _empty(mount)
        took = copy.wait_for(lambda: _write_row(c).startswith("20"), 120, 3)
        clear = copy.wait_for(lambda: len(phone()) > len(rang), CLEAR_S, 2)
        kept, sound = _kept(on_disk)
        confirmed = 1 + sum(x.startswith("20") for x in codes) + (took is not None)
        r.recovered = (
            f"writes work {took:.0f} s after the drill freed the space, without a restart"
            if took is not None
            else "writes still fail 120 s after space was freed"
        ) + (f"; the all-clear {phone()[-1][0] - t1:.0f} s after it" if clear is not None else "; NO all-clear")  # fmt: skip
        r.recovered += f"; {kept - had} of {confirmed} confirmed writes kept, database {sound}"
        r.colour = (
            GREEN
            if len(rang) == 1
            and "disk" in rang[0][1].lower()
            and took is not None
            and clear is not None
            and "All clear" in phone()[-1][1]
            and kept - had == confirmed
            and sound == "ok"
            else RED
        )
        r.note = "green = one alarm that names the disk, every confirmed write kept, back without a restart and an all-clear; what frees space (the sweeps, the resource manager) is not run here"
    finally:
        c.stop_job("hub")
        subprocess.run(
            ["/usr/bin/hdiutil", "detach", str(mount), "-force"],
            capture_output=True,
            timeout=60,
            check=False,
        )
        (c.root / "small.sparseimage").unlink(missing_ok=True)


@row(
    "disk-full",
    "disk",
    "the disk under the hub's database filled to the last byte (a small disk image), then freed",
)
def disk_full(c: copy.Copy, r: Result) -> None:
    _disk_full(c, r)


@row("planted-disk-unnamed", "planted check", "the same with the hub's look at its disk off: must turn red")  # fmt: skip
def planted_disk_unnamed(c: copy.Copy, r: Result) -> None:
    _disk_full(c, r, DRILL_NO_DISK_LOOK="1")


# 14 backups is what the old rule keeps: fewer runs than this and it would keep yesterday's too, and the planted row could not fail
RUNS = 15


def _many_deploys(c: copy.Copy, r: Result, code: Path) -> None:
    folder = c.data / "backups" / "hub"
    for old in folder.glob("hub-*.db") if folder.is_dir() else []:
        old.unlink()  # the copy's own: this row counts from a clean folder
    yesterday = backup.backup_sqlite(
        c.data / "hub" / "hub.db", folder, now=datetime.now(UTC) - timedelta(days=1)
    )
    t0 = time.time()
    for _ in range(RUNS):
        time.sleep(1.05)  # a name a second
        done = subprocess.run([sys.executable, "-m", "ops", "backup"], cwd=c.root, env=c.env(PYTHONPATH=str(code)), capture_output=True, text=True, timeout=300, check=False)  # fmt: skip
        if done.returncode:
            raise RuntimeError(f"backup failed: {done.stderr[-200:]}")
    kept = sorted(p.name for p in folder.glob("hub-*.db"))
    r.detected = f"{RUNS} backups in a row, as that many deploys would make"
    r.recovered = f"{len(kept)} files kept; yesterday's {'is still there' if yesterday.exists() else 'is GONE'}"
    r.says = said_since(c, t0)
    r.colour = GREEN if yesterday.exists() else RED


def _new_rule(c: copy.Copy) -> Path:
    code = Path(os.environ.get("DRILL_BACKUP_REPO") or c.repo)
    if (
        not os.environ.get("DRILL_BACKUP_REPO")
        and "_kept" not in (c.repo / "ops" / "backup.py").read_text()
    ):
        code = c.repo.parent / "h2-backups"
    if "_kept" not in (code / "ops" / "backup.py").read_text():
        raise RuntimeError(f"no code with the per-day rule at {code} (set DRILL_BACKUP_REPO)")
    return code


@row(
    "backup-many-deploys",
    "backups 03:15",
    "a day of many deploys: each makes a backup, and old ones are cleared out",
)
def many_deploys(c: copy.Copy, r: Result) -> None:
    code = _new_rule(c)
    _many_deploys(c, r, code)
    r.note = f"rotation of {code.name}"


@row(
    "planted-old-rotation",
    "planted check",
    "the same day with the old rule (the newest 14): this row must turn red",
)
def planted_old_rotation(c: copy.Copy, r: Result) -> None:
    if "_kept" in (c.repo / "ops" / "backup.py").read_text():
        raise RuntimeError("this checkout already has the new rule: set the old one by hand")
    _many_deploys(c, r, c.repo)


@row(
    "selftest-fails",
    "selftest, drills, weekly probe",
    "one check of the nightly self-test fails (the backup drill)",
)
def selftest_fails(c: copy.Copy, r: Result) -> None:
    if "selftest" not in c.tokens:
        c.make_token("selftest", "agent", "create", "selftest", "--kind", "sdk_worker", "--tier", "local", "--scopes", "hub:read,hub:send,hub:tasks")  # fmt: skip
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
        DRILL_BACKUP="/usr/bin/false",  # the fault
        POST=f"{sys.executable} {c.repo / 'scripts' / 'selftest_post.py'}",  # the default would sync the checkout with uv
    )
    t0 = time.time()
    done = subprocess.run(["/bin/bash", str(c.repo / "scripts" / "selftest.sh")], cwd=c.root, env=env, capture_output=True, text=True, timeout=300, check=False)  # fmt: skip
    if done.returncode != 1 or "could not post" in done.stderr:
        raise RuntimeError(
            f"the self-test did not run as meant: exit {done.returncode}, {done.stderr[-200:]}"
        )
    time.sleep(90)  # whatever would ring has rung by now
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    since = datetime.fromtimestamp(t0, UTC).isoformat()[:19]
    got = con.execute(
        "SELECT sender_id, room_id, body FROM messages WHERE created_at >= ?", (since,)
    ).fetchall()
    con.close()
    told = [f"{who} in {room}: {str(body)[:110]}" for who, room, body in got]
    others = [x for x in told if not x.startswith("selftest in room-ops")]
    r.detected = (
        "at once, by the self-test itself: one line in #ops" if told else "no line reached #ops"
    )
    r.recovered = "no: nothing acts on a FAIL and nothing repeats it"
    r.says = f"{'; '.join(told) or 'nothing'}; alarm address: {said_since(c, t0)}"[:400]
    r.colour = GREEN if others or (c.alarms and c.alarms.since(t0)) else RED
    r.note = "a FAIL is a line in a room; nobody is pushed or given the task"


@row("bad-prod-env", "service start", "prod.env gets a line that is not a setting")
def bad_prod_env(c: copy.Copy, r: Result) -> None:
    """The start up to the command line it would run (`--dry-run`): the services' ports are literals, and the live ones hold them."""
    env_file, good = c.data / "prod.env", c.data / "run" / "prod.env.good"
    before = env_file.read_text() if env_file.is_file() else None
    kept = "HUB_RATE_SECONDS=5\n"

    def start(good_copy: str | None) -> subprocess.CompletedProcess[str]:
        good.unlink(missing_ok=True)
        if good_copy is not None:
            good.write_text(good_copy)
            good.chmod(0o600)
        return ops(c, "run", "hub", "--dry-run")

    try:
        env_file.write_text("this is not a setting\n")
        env_file.chmod(0o600)
        none, off = start(None), start(kept)
        if not none.returncode or not off.returncode or "would start" not in off.stderr:
            raise RuntimeError("the fault did not bite: a start with a bad line went through")
        on = start(kept + "HUB_SETTINGS_FALLBACK=on\n")
        said = (on.stderr.strip().splitlines() or ["nothing"])[-1][:160]
        r.detected = "at the start itself: " + off.stderr.strip().splitlines()[-1][:120]
        r.says = f"not switched on, and with no good copy: exit {off.returncode}, {none.returncode}; switched on: {said}"
        r.recovered = "the start goes on with the good copy" if not on.returncode else "no"
        r.colour = GREEN if not on.returncode and "line 1" in on.stderr else RED
        r.note = "a dry run of the start: no service was started"
    finally:
        good.unlink(missing_ok=True)
        if before is None:
            env_file.unlink(missing_ok=True)
        else:
            env_file.write_text(before)
