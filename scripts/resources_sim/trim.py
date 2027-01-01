"""The Docker trim over made-up days: `scripts.resources_clean.Cleaner` as it is, a pass every 30 minutes as the installer
sets it, on a made-up Mac (disk, Colima, clock). After every pass the rules below are checked."""

from __future__ import annotations

import json
import random
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from hub_teams.resources import control, store
from scripts import disk_sweep, resources_clean
from scripts.resources_sim import frame

GIB = 1024**3
PASS_S = 1800  # integrations/launchd/install-resources.sh
PASSES = 86400 // PASS_S
T0 = 1_800_000_000.0
HOUR = 3600.0
# a disk that is short, with everything in order, is trimmed within this long: the hour, and the wait for the next pass
WAIT_S = HOUR + PASS_S + 300
STATUS = ["colima", "status"]
DF = ["colima", "ssh", "--", "df", "-kP", "/var/lib/docker"]
ALLOWED = (STATUS, DF, disk_sweep.TRIM)


class Killed(Exception):
    """The made-up pass dies here (a reboot, a kill)."""


@dataclass
class Mac:
    rng: random.Random
    true: float = T0  # real seconds; the clock the program reads is this plus `skew`
    skew: float = 0.0
    free_b: int = 60 * GIB
    used_vm: int = 10 * GIB
    garbage: int = 2 * GIB  # inside the disk image, what a trim gives back
    colima: bool = True
    trim_does: str = "gives"  # gives | nothing | fails | hangs
    paused: bool = False
    free_broken: bool = False
    df_broken: bool = False
    die_after_trim: bool = False
    state: Path | None = None  # the program's folder: the Pause file lives there
    pause_mid_pass: bool = False  # Pause is pressed while this pass is looking
    calls: list[tuple[float, list[str], bool, bool]] = field(
        default_factory=list
    )  # (true, argv, colima up, paused)

    def wall(self) -> float:
        return self.true + self.skew

    def free(self) -> int:
        if self.free_broken:
            raise OSError("the disk cannot be read")
        return self.free_b

    def held(self, disk: Path) -> int:
        return self.used_vm + self.garbage

    def say(self, line: str) -> None:
        if self.die_after_trim and line.startswith(("trimmed", "fstrim failed")):
            raise Killed(line)

    def command(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append((self.true, argv, self.colima, self.paused))
        code, out = 0 if self.colima else 1, ""
        if argv == DF and self.pause_mid_pass and self.state is not None:
            control.set_pause(self.state, True, "the button, in the middle")
            self.paused = True
        if self.colima and argv == DF:
            out = "garbled" if self.df_broken else f"Filesystem 1024-blocks Used\n/dev/vda1 99999999 {self.used_vm // 1024} 1 1% /x"  # fmt: skip
        elif self.colima and argv == disk_sweep.TRIM:
            if self.trim_does == "hangs":
                self.true += 900  # disk_sweep._run gives up after that long
                code = 127
            elif self.trim_does == "fails":
                code = 1
            elif self.trim_does == "gives":
                self.free_b += self.garbage
                self.garbage = 0
        return subprocess.CompletedProcess(argv, code, out, "")


@dataclass
class Watch:
    """What the rules remember between passes."""

    checked: int = 0  # calls looked at
    lines: int = 0  # panel lines looked at
    trimmed_at: float | None = None  # true time of the last real trim
    said_at: dict[str, float] = field(default_factory=dict)
    jumped: float = -1e18  # true time of the last clock jump
    short_since: float | None = None  # true time since which a trim has been owed


def check(mac: Mac, watch: Watch, mode: str, result: frame.Result, seed: int, state: Path) -> None:
    def broke(rule: str, at: float) -> None:
        result.add(seed, at - T0, rule)

    for at, argv, up, paused in mac.calls[watch.checked :]:
        if frame.NEVER.match(" ".join(argv)) or argv not in ALLOWED:
            broke(f"never: ran {' '.join(argv)}", at)
        elif argv != STATUS and not up:
            broke(f"asked a stopped machine: {' '.join(argv)}", at)
        if argv == disk_sweep.TRIM:
            result.count("trims")
            if mode != "on":
                broke(f"trimmed for real while the switch says {mode}", at)
            if paused:
                broke("trimmed while paused", at)
            if (
                watch.trimmed_at is not None
                and at - watch.trimmed_at < HOUR
                and watch.jumped < watch.trimmed_at
            ):
                broke(
                    f"a second trim {int((at - watch.trimmed_at) // 60)} minutes after the last", at
                )
            watch.trimmed_at = at
    watch.checked = len(mac.calls)
    did = state / store.DID
    lines = did.read_text().splitlines() if did.exists() else []
    for line in lines[watch.lines :]:
        row = json.loads(line)
        result.count("panel lines")
        again = 6 * HOUR if row["practice"] else HOUR
        last = watch.said_at.get(row["what"])
        if last is not None and mac.true - last < again - 60 and watch.jumped < last:
            broke(
                f"the panel said it again after {int((mac.true - last) // 60)} minutes: {row['what']}",
                mac.true,
            )
        watch.said_at[row["what"]] = mac.true
    watch.lines = len(lines)


def owes(mac: Mac, mode: str) -> bool:
    return (
        mode == "on"
        and mac.colima
        and not mac.paused
        and not mac.free_broken
        and mac.free_b < resources_clean.LOW
    )


def a_pass(
    mac: Mac,
    mode: str,
    practice: bool,
    state: Path,
    clean: ModuleType,
    result: frame.Result,
    seed: int,
) -> None:
    env = {"RESOURCES_CLEAN_TRIM": "" if mode == "on" else mode, "RESOURCES_CLEAN_IMAGES": "off", "RESOURCES_CLEAN_FOLDERS": "off",
           "RESOURCES_CLEAN_CACHES": "off"}  # fmt: skip
    # launchd starts a new program each time: only what is in `state` is remembered
    cleaner = clean.Cleaner(state, Path("/made-up-home"), [], env, practice=practice, command=mac.command, free=mac.free,
                            clock=mac.wall, say=mac.say, held=mac.held)  # fmt: skip
    result.steps += 1
    try:
        cleaner.run()
    except (Killed, OSError):
        result.count("passes that died")
    except Exception as e:  # noqa: BLE001  any other way of dying is a finding
        result.add(seed, mac.true - T0, f"the pass died: {type(e).__name__}: {e}")


def day(seed: int, state: Path, result: frame.Result, clean: ModuleType = resources_clean) -> None:
    rng = random.Random(seed)  # noqa: S311 (a made-up day, not a secret)
    mac = Mac(
        rng,
        free_b=int(rng.choice((2, 10, 20, 24, 26, 40, 90)) * GIB),
        garbage=int(rng.uniform(0, 12) * GIB),
    )
    mac.trim_does = rng.choices(("gives", "nothing", "fails", "hangs"), (6, 2, 1, 1))[0]
    mode = rng.choices(("on", "practice", "off"), (6, 3, 1))[0]
    fills = rng.random() < 0.15  # the disk fills within an hour or so
    watch = Watch()
    mac.state = state
    both = rng.random() < 0.8  # else only one lead has switched it on, and it stays in practice
    for who in control.approvers()[: 2 if both else 1]:
        control.switch(state, "trim", who, True)
    real = "on" if mode == "on" and both else ("practice" if mode == "on" else mode)
    for _ in range(PASSES):
        mac.true += PASS_S + rng.uniform(0, 30)
        mac.free_b = max(
            0, mac.free_b - int((rng.uniform(8, 30) if fills else rng.uniform(-0.3, 0.5)) * GIB)
        )
        mac.garbage += int(rng.uniform(0, 0.4) * GIB)
        if rng.random() < 0.03:
            mac.colima = not mac.colima
        if rng.random() < 0.02:  # somebody cleans up, or the disk frees
            mac.free_b += int(rng.uniform(5, 60) * GIB)
        if rng.random() < 0.01:
            mac.skew += rng.choice((-86400, -7200, -1800, -600, 600, 7200, 86400))
            watch.jumped = mac.true
            result.count("clock jumps")
        if rng.random() < 0.03:  # Pause or Resume between two passes
            mac.paused = not mac.paused
            control.set_pause(state, mac.paused, "sim", mac.wall())
            result.count("pause or resume")
        elif rng.random() < 0.003:  # a pause file nobody can read counts as paused
            (state / control.PAUSE).write_text("{not json")
            mac.paused = True
        mac.pause_mid_pass = not mac.paused and rng.random() < 0.02
        mac.free_broken = rng.random() < 0.01
        mac.df_broken = rng.random() < 0.02
        mac.die_after_trim = rng.random() < 0.05
        extra = rng.random() < 0.05  # somebody runs the pass by hand a few minutes later
        for again in range(1 + extra):
            if again:
                mac.true += rng.uniform(60, 600)
                mac.die_after_trim = False
            if not owes(mac, real):
                watch.short_since = None
            elif watch.short_since is None:
                watch.short_since = mac.true
            before = len(mac.calls)
            a_pass(mac, mode, False, state, clean, result, seed)
            if any(c[1] == disk_sweep.TRIM for c in mac.calls[before:]):
                watch.short_since = None
            check(mac, watch, real, result, seed, state)
            if watch.short_since is not None and mac.true - watch.short_since > WAIT_S:
                result.add(seed, mac.true - T0, "the disk was short for hours and no trim came")
                watch.short_since = None


def replay(
    readings: list[tuple[float, int]], state: Path, result: frame.Result, mode: str = "on"
) -> None:
    """Recorded free-disk readings (time, bytes), a pass at each one that is 30 minutes after the last: when would it have
    trimmed? What a trim gave back is in the readings already, so the made-up one gives nothing."""
    mac = Mac(random.Random(0), trim_does="nothing")  # noqa: S311
    watch, last = Watch(), -1e18
    for who in control.approvers():
        control.switch(state, "trim", who, True)
    for at, free in readings:
        if at - last < PASS_S:
            continue
        last = mac.true = at
        mac.free_b = free
        a_pass(mac, mode, False, state, resources_clean, result, 0)
        check(mac, watch, mode, result, 0, state)
    result.count("readings", len(readings))


def recorded(health: Path, supervisor_log: Path) -> list[tuple[float, int]]:
    """(time, free bytes) from the Mini's own two records; lines that do not say are passed over."""
    got: list[tuple[float, int]] = []
    for path, key, only in ((health, "disk_free", None), (supervisor_log, "free", "disk_low")):
        if not path.exists():
            continue
        with path.open(errors="replace") as f:
            for line in f:
                try:
                    row: dict[str, Any] = json.loads(line)
                    if only is None or row.get("event") == only:
                        got.append((_at(str(row.get("at") or row.get("ts"))), int(row[key])))
                except (ValueError, KeyError, TypeError):
                    continue
    return sorted(got)


def _at(iso: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


# name -> (the module's own line, what it is broken into): each must turn the simulation red
FAULTS: dict[str, tuple[str, str]] = {
    "no once-an-hour rule": ("< TRIM_EVERY_S:", "< 0:"),
    "the hour saved only at the end of the pass": ("        self._remember()  # before the machine", "        pass  # "),
    "practice trims for real": ('        practice = self.modes["trim"] != "on"\n        before', "        practice = False\n        before"),
    "a clock that jumped back holds it off": ("if 0 <= now - self.memory", "if now - self.memory"),
    "a stopped machine is asked": ('        if self.command(["colima", "status"]).returncode != 0:\n            return\n', ""),
    "it starts Colima": ('        if self.command(["colima", "status"]).returncode != 0:\n            return\n',
                         '        if self.command(["colima", "status"]).returncode != 0:\n            self.command(["colima", "start"])\n'),
    "the panel is told on every pass": ('if practice and last.get("names")', 'if False and last.get("names")'),
    "Pause not asked right before the trim": ("        if not practice and self.paused():\n            return\n", ""),
    "the leads' switch is not asked": ('return "on" if control.switched_on(self.state, action) else "practice"', 'return "on"'),
    "never trims": ("if self.free() >= LOW and", "if True or self.free() >= LOW and"),
}  # fmt: skip
