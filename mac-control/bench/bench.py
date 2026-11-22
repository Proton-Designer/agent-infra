#!/usr/bin/env python3
"""Cua Driver benchmark (TASK-030): latency and output size of the calls an agent makes.

Drives ONLY apps it opens itself (Calculator) and closes it again. (TextEdit was dropped: launching
it with no window opens an Open panel, and its window is not key in the background.)
Never touches System Settings, password prompts, Mail/Messages, Terminal panes or anyone's windows.
Kill switch: `cua-driver stop`.

  python3 bench.py [--runs N] [--out results-DATE.md] [--label before|after]

Output size is the bytes the agent would read back (stdout of `cua-driver call`, screenshots as
base64 when embedded). Tokens are estimated: text bytes / 4, plus ~1.5k per embedded screenshot.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
from datetime import date

CLI = "cua-driver"
CALC = "com.apple.calculator"
TEXTEDIT = "com.apple.TextEdit"
SESSION = (
    "bench"  # element tokens only live inside one session; every CLI call is its own otherwise
)


def call(tool: str, args: dict | None = None, timeout: float = 60) -> tuple[dict | str, float, int]:
    t0 = time.perf_counter()
    p = subprocess.run(
        [CLI, "call", tool, json.dumps({"session": SESSION, **(args or {})})],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    dt = time.perf_counter() - t0
    out = p.stdout
    try:
        return json.loads(out), dt, len(out.encode())
    except ValueError:
        return out, dt, len(out.encode())


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


class Result:
    def __init__(self) -> None:
        self.rows: list[tuple[str, int, float, float, int, int]] = []

    def add(self, name: str, times: list[float], sizes: list[int], calls: int = 1) -> None:
        self.rows.append(
            (name, len(times), statistics.median(times) * 1000, pct(times, 0.95) * 1000,
             int(statistics.median(sizes)), calls)
        )  # fmt: skip

    def md(self, label: str) -> str:
        out = [
            f"### {label}",
            "",
            "| operation | runs | p50 ms | p95 ms | output bytes (p50) | ~tokens | calls |",
            "|---|---|---|---|---|---|---|",
        ]
        for n, runs, p50, p95, size, calls in self.rows:
            out.append(f"| {n} | {runs} | {p50:.0f} | {p95:.0f} | {size} | {size // 4} | {calls} |")
        return "\n".join(out)


def window_of(app: str, timeout: float = 8.0) -> tuple[int, int]:
    """The newest titled, on-screen window of `app` (list_windows also returns stale/off-screen ones)."""
    end = time.time() + timeout
    while time.time() < end:
        d, _, _ = call("list_windows", {"app": app})
        ws = [
            w
            for w in (d.get("windows", []) if isinstance(d, dict) else [])
            if w.get("title") and w.get("is_on_screen")
        ]
        if ws:
            w = max(ws, key=lambda w: w["window_id"])
            return w["pid"], w["window_id"]
        time.sleep(0.3)
    raise SystemExit(f"no window for {app}")


def snap(pid: int, wid: int, **kw) -> dict:
    d, _, _ = call(
        "get_window_state", {"pid": pid, "window_id": wid, "include_screenshot": False, **kw}
    )
    assert isinstance(d, dict), d
    return d


def token_for(pid: int, wid: int, query: str, wait: float = 4.0) -> str:
    end = time.time() + wait
    while True:
        d = snap(pid, wid, query=query, tree_format="elements")
        for e in d.get("elements", []):
            if e.get("role") != "AXWindow":
                return e["element_token"]
        if time.time() > end:
            raise SystemExit(f"no element for {query}")
        time.sleep(0.25)


def timeit(fn, runs: int) -> tuple[list[float], list[int]]:
    ts, ss = [], []
    for _ in range(runs):
        t, s = fn()
        ts.append(t)
        ss.append(s)
    return ts, ss


MACCTL = str(__import__("pathlib").Path(__file__).resolve().parents[1] / "bin" / "macctl")


def macctl(*args: str) -> tuple[str, float, int]:
    t0 = time.perf_counter()
    p = subprocess.run([MACCTL, *args], capture_output=True, text=True, timeout=120)
    return p.stdout, time.perf_counter() - t0, len(p.stdout.encode())


def run_after(runs: int) -> Result:
    """The same operations through macctl (the fast path): what an agent that follows the skill does."""
    r = Result()

    def t(name, fn, n=runs):
        ts, ss = [], []
        for _ in range(n):
            out, dt, size = fn()
            ts.append(dt)
            ss.append(size)
        r.add(name, ts, ss)
        return out

    t("apps (running only)", lambda: macctl("apps"))
    call("launch_app", {"bundle_id": CALC})
    window_of("Calculator")
    t("windows (one app)", lambda: macctl("windows", "Calculator"))
    t("find: query Seven|Equals", lambda: macctl("find", "Calculator", "Seven|Equals"))
    t("look (diff since last look, no screenshot)", lambda: macctl("look", "Calculator"))
    t(
        "shot: JPEG 900 px to a file (nothing embedded)",
        lambda: macctl("shot", "Calculator", "/tmp/macctl-bench.jpg"),
    )
    t("do: 1 click by name", lambda: macctl("do", "Calculator", "click:button:7"))
    t(
        "do: 5 clicks by name, one batch",
        lambda: macctl(
            "do",
            "Calculator",
            "click:button:7",
            "click:button:9",
            "click:button:Equals",
            "click:button:7",
            "click:button:9",
        ),
        max(2, runs // 2),
    )
    t(
        "10-step task, one macctl batch",
        lambda: macctl("do", "Calculator", *[f"click:button:{n}" for n in DIGITS]),
        max(2, runs // 2),
    )
    call("kill_app", {"pid": window_of("Calculator")[0]})
    return r


def run(runs: int) -> Result:
    r = Result()
    # ---- cold start: stop the daemon (launchd KeepAlive brings it back), time until a call answers
    ts: list[float] = []
    for _ in range(min(runs, 3)):
        subprocess.run([CLI, "stop"], capture_output=True)
        time.sleep(0.5)
        t0 = time.perf_counter()
        for _ in range(100):
            d, _, _ = call("list_windows", {"app": "Finder"})
            if isinstance(d, dict):
                break
            time.sleep(0.1)
        ts.append(time.perf_counter() - t0)
    r.add("cold start (daemon restart to first answer)", ts, [0])

    # ---- list_apps (running + every installed app)
    ts, ss = timeit(lambda: (lambda x: (x[1], x[2]))(call("list_apps")), runs)
    r.add("list_apps", ts, ss)
    ts, ss = timeit(lambda: (lambda x: (x[1], x[2]))(call("list_windows", {"app": "Finder"})), runs)
    r.add("list_windows (one app)", ts, ss)

    call("launch_app", {"bundle_id": CALC})
    pid, wid = window_of("Calculator")
    base = {"pid": pid, "window_id": wid}

    def gws(**kw):
        def f():
            x = call("get_window_state", {**base, **kw})
            return x[1], x[2]

        return f

    r.add("get_window_state (defaults: AX tree + embedded screenshot)", *timeit(gws(), runs))
    r.add("get_window_state full_output:true", *timeit(gws(full_output=True), runs))
    r.add("get_window_state tree only", *timeit(gws(include_screenshot=False), runs))
    r.add(
        "get_window_state query=Seven|Equals, tree only",
        *timeit(gws(include_screenshot=False, query="Seven|Equals"), runs),
    )
    r.add("screenshot only (png, embedded)", *timeit(gws(include_accessibility_tree=False), runs))
    r.add(
        "screenshot only (jpeg, max_dimension 800, embedded)",
        *timeit(
            gws(include_accessibility_tree=False, screenshot_format="jpeg", max_dimension=800), runs
        ),
    )

    # ---- click by element token (re-read each time, as a naive agent does)
    def click_token():
        tok = token_for(pid, wid, "Seven")
        x = call("click", {**base, "element_token": tok})
        return x[1], x[2]

    r.add("click by element token (excl. the read)", *timeit(click_token, runs))

    # ---- run_steps
    five = {
        **base,
        "steps": [
            {"click": {"role": "AXButton", "name": n}} for n in ("7", "9", "Equals", "Clear", "7")
        ],
    }
    ts, ss = timeit(
        lambda: (lambda x: (x[1], x[2]))(call("run_steps", {**five, "observe": {}})), runs
    )
    r.add("run_steps: 5 clicks by name + observe", ts, ss)

    # the same 5 clicks, one call each, with a tree read after each (naive agent)
    def naive5():
        t0, size = time.perf_counter(), 0
        for n in ("7", "9", "Equals", "Clear", "7"):
            tok = token_for(pid, wid, n)
            x = call("click", {**base, "element_token": tok})
            size += x[2]
            d, _, s = call("get_window_state", base)
            size += s
        return time.perf_counter() - t0, size

    r.add(
        "5 clicks, one call each + full read after each (naive)",
        *timeit(naive5, max(2, runs // 3)),
    )
    r.rows[-1] = (*r.rows[-1][:5], 15)

    call("kill_app", {"pid": pid})

    # ---- the 10-step task: key in ten digits, then read the display (Calculator only)
    call("launch_app", {"bundle_id": CALC})
    pid, wid = window_of("Calculator")
    base = {"pid": pid, "window_id": wid}
    r.add(
        "10-step task, one run_steps batch + observe",
        *timeit(lambda: _task_fast(base), max(2, runs // 3)),
    )
    r.add(
        "10-step task, naive (token query + click + full read per step)",
        *timeit(lambda: _task_naive(base), max(2, runs // 3)),
    )
    r.rows[-1] = (*r.rows[-1][:5], 30)
    call("kill_app", {"pid": pid})
    return r


def _split(fn):
    out = fn()
    return out


DIGITS = ["7", "9", "5", "3", "1", "2", "4", "6", "8", "0"]


def _task_fast(base: dict) -> tuple[float, int]:
    steps = [{"click": {"role": "AXButton", "name": n}} for n in DIGITS]
    x = call("run_steps", {**base, "steps": steps, "observe": {"max_elements": 40}})
    return x[1], x[2]


def _task_naive(base: dict) -> tuple[float, int]:
    t0, size = time.perf_counter(), 0
    for n in DIGITS:
        tok = token_for(base["pid"], base["window_id"], n)
        x = call("click", {**base, "element_token": tok})
        size += x[2]
        x = call("get_window_state", base)
        size += x[2]
    return time.perf_counter() - t0, size


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--label", default="run")
    ap.add_argument(
        "--after", action="store_true", help="measure through macctl instead of raw calls"
    )
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if subprocess.run(["pgrep", "-x", "Calculator"], capture_output=True).returncode == 0:
        raise SystemExit(
            "Calculator is already running (not started by this bench): it kills Calculator, so nothing was run"
        )
    res = run_after(a.runs) if a.after else run(a.runs)
    md = res.md(f"{a.label} ({date.today()}, {a.runs} runs, cua-driver CLI)")
    print(md)
    if a.out:
        with open(a.out, "a") as f:
            f.write(md + "\n\n")
