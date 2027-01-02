"""`python -m hub_teams.resources [--once] [--for SECONDS]`: the watch loop. Cheap readings every 10 s, the process table once a
minute (asking every process every 10 s would itself be load). `--once` prints what it sees and writes nothing."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub_teams import accounts, guard, history, host_metrics, jobs, policies, registry
from hub_teams.resources import control, docker, judge, owners, readings, refresh, store
from ops import beats

FAST_S = 10.0
SLOW_S = 60.0
PLAN_FRESH_S = 6 * 3600.0


def account_folders(home: Path) -> list[tuple[str, Path]]:
    """(label, config folder) of each Claude account there can be here, named as the hub names them. The environment is not asked:
    whoever starts this runs on one account, and all of them are wanted."""
    more = [
        (f.name[1:], f)
        for f in sorted(home.glob(".claude-*"))
        if accounts.LABEL.fullmatch(f.name[1:])
    ]
    return [(accounts.MAIN, home / ".claude"), *more]


def weeks_used(now: float, home: Path) -> dict[str, float | None]:
    """The week's use of each account a status line has written a figure for; None when that figure is old or from a week that
    has since reset."""
    out: dict[str, float | None] = {}
    for label, folder in account_folders(home):
        path = folder / "usage-state.json"
        if not path.exists():
            continue
        u = policies.read_usage(path)
        now_ish = (
            u is not None
            and now - u.captured_at <= PLAN_FRESH_S
            and (u.weekly_resets_at is None or u.weekly_resets_at > now)
        )
        out[label] = u.weekly_pct if u and now_ish else None
    return out


class Watch:
    def __init__(
        self,
        state: Path,
        host: str,
        run: Callable[[list[str]], str] = host_metrics._run,
        read: Callable[[float], readings.Reading] = readings.read,
        clock: Callable[[], float] = time.time,
        home: Path | None = None,
    ) -> None:
        self.state, self.host, self.run, self.read, self.clock = state, host, run, read, clock
        self.home = home or Path.home()
        self.docker = docker.Machine()
        before = store.load(state) or {}
        level = before.get("level") or {}
        try:
            since = datetime.fromisoformat(level["since"]).timestamp()
        except (KeyError, TypeError, ValueError):
            since = clock()
        self.level = judge.Level(level.get("name"), since, str(level.get("why") or ""))
        self.seen: deque[readings.Reading] = deque()
        self.idle = owners.Idle()
        self.table: list[dict[str, Any]] = []
        self.left: list[dict[str, Any]] = []
        self.top: list[dict[str, Any]] = []
        self.plan: dict[str, float | None] = {}
        # RM-3: "practice" writes what it would restart; "off" does not look. There is no "on" yet: nothing here restarts.
        self.refresh = (
            None if os.environ.get("HUB_REFRESH") == "off" else refresh.Refresh(state, self.home)
        )
        self.ticks = host_metrics.cpu_ticks()
        self.cpu_pct: int | None = None
        self.own = (time.monotonic(), _own_cpu())

    def look(self) -> None:
        """The once-a-minute part."""
        now = self.clock()
        self.docker.look()  # on a thread of its own: it may take seconds
        procs = owners.read_table(self.run)
        if not procs:
            self.table, self.left, self.top = [], [], []  # nothing known is nothing said
            return
        agents, homes = owners.team_facts(self.state)
        records = owners.launchd_records(self.run(["/bin/launchctl", "list"]))
        records |= owners.job_records(jobs.state_dir(), agents, lambda pid: (jobs.proc_info(pid) or (None,))[0])  # fmt: skip
        facts = owners.Facts(records, guard.read_tags(), guard.Groups(self.state / "guard_groups.json"), homes)  # fmt: skip
        who = owners.resolve(procs, facts, now)
        self.table = owners.table(procs, who, self.idle.update(now, procs, who))
        self.left = owners.leftovers(procs, who, records, now)
        rows = [(p.pid, p.bytes, p.command) for p in procs]
        size = {p.pid: p.bytes for p in procs}
        exe = {p.pid: p.exe for p in procs}
        self.top = host_metrics.top_processes(rows, size.get, lambda pid: exe.get(pid, ""), history.TOP, look=len(rows))  # fmt: skip
        self.plan = weeks_used(now, self.home)
        if self.refresh:
            try:
                self.refresh.look(now, procs, who)
            except Exception as e:  # noqa: BLE001  the watching goes on without it
                print(json.dumps({"event": "refresh_failed", "error": f"{type(e).__name__}: {str(e)[:200]}"}), flush=True)  # fmt: skip

    def tick(self) -> tuple[readings.Reading, dict[str, Any]]:
        """One cheap reading, judged: (the reading, the document to write)."""
        now = self.clock()
        r = self.read(now)
        self.seen.append(r)
        while self.seen and now - self.seen[0].at > judge.WINDOW_S:
            self.seen.popleft()
        ticks = host_metrics.cpu_ticks()
        self.cpu_pct, self.ticks = host_metrics.cpu_percent(self.ticks, ticks), ticks
        disk = judge.forecast([(x.at, x.disk_free) for x in self.seen], falling_runs_out=True)
        swap = judge.forecast([(x.at, x.swap_used) for x in self.seen], falling_runs_out=False)
        machine = self.docker.now()
        level = self.level.step(r, disk["out_in_s"], machine[0] if machine else None)
        return r, {
            "v": 1,
            "at": _iso(now),
            "host": self.host,
            "mode": "practice",
            "pause": control.pause_state(self.state),  # RM-7: what the panel says of the Pause
            "on": sorted(k for k, v in control.switches(self.state).items() if v["on"]),
            "level": {**level, "since": None if level["since"] is None else _iso(level["since"])},
            "resources": judge.resources(r, self.cpu_pct, self.plan, disk, swap, machine),
            "owners": self.table,
            "leftovers": self.left,
            "did": store.did(
                self.state
            ),  # step 1 only watches: the lines come from whatever acts (RM-2)
            "self": self.cost(),
            "members": self.refresh.facts if self.refresh else [],
        }

    def cost(self) -> dict[str, Any]:
        """This program's memory and its CPU (the commands it runs included) as a share of one core since it started."""
        began, used = self.own
        gone = time.monotonic() - began
        return {"bytes": host_metrics.footprint_of(os.getpid()), "cpu_pct": round(100 * (_own_cpu() - used) / gone, 2) if gone >= 30 else None}  # fmt: skip

    def line(self, r: readings.Reading, doc: dict[str, Any]) -> dict[str, Any]:
        """The history line: the keys `history.over` reads, and the level."""
        got = self.docker.now()
        inside = (
            {} if got is None else {"docker_free": got[0], "docker_would": docker.would(got[0])}
        )
        return inside | {"at": doc["at"], "mem_total": r.mem_total, "pressure": r.pressure, "compressor": r.compressor,
                "swap_used": r.swap_used, "swapins": r.swapins, "swapouts": r.swapouts, "disk_free": r.disk_free,
                "load": r.load, "procs": r.procs, "cpu_pct": self.cpu_pct, "level": doc["level"]["name"], "top": self.top,
                "sessions": self.refresh.sizes if self.refresh else {}}  # fmt: skip

    def run_for(self, seconds: float | None, sleep: Callable[[float], None] = time.sleep) -> None:
        began, looked = self.clock(), None
        while seconds is None or self.clock() - began < seconds:
            due = looked is None or self.clock() - looked >= SLOW_S
            try:
                if due:
                    looked = self.clock()
                    self.look()
                r, doc = self.tick()
                store.write(self.state, doc)
                if due:
                    history.append(self.state / history.FILE, self.line(r, doc))
                beats.beat("resources", "watch")
            except Exception as e:  # noqa: BLE001  tried again in 10 s; a file that stops moving reads as "not known"
                print(json.dumps({"event": "resources_failed", "error": f"{type(e).__name__}: {str(e)[:200]}"}), flush=True)  # fmt: skip
            sleep(FAST_S)


def _own_cpu() -> float:
    return sum(os.times()[:4])


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub_teams.resources")
    ap.add_argument("--once", action="store_true", help="look once, print, write nothing")
    ap.add_argument("--for", dest="seconds", type=float, help="stop after this many seconds")
    args = ap.parse_args(argv)
    watch = Watch(registry.state_dir(), os.environ.get("HUB_MACHINE") or "mini")
    if args.once:
        watch.refresh = None  # it keeps a log: one look writes nothing
        watch.look()
        if watch.docker.thread:
            watch.docker.thread.join(3 * docker.TIMEOUT_S)  # one look, so wait for it
        print(json.dumps(watch.tick()[1], indent=1))
        return 0
    with store.only_one(watch.state) as mine:
        if not mine:
            print(json.dumps({"event": "resources_already_running"}), flush=True)
            return 1
        beats.start("resources", ["watch"])  # phase 4: the keeper reads it (ops/keeper_table.py)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        with contextlib.suppress(KeyboardInterrupt):
            watch.run_for(args.seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
