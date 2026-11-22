#!/usr/bin/env python3
"""Breadth bench (TASK-034): fixed tasks across app types, through macctl, each VERIFIED independently.

Drives only targets it creates (Calculator, a uniquely named TextEdit doc, a scratch Finder folder, a
scratch Note it deletes, a generated PNG in Preview, the isolated Edge profile, a Safari window on the
local test page) and closes them. Never System Settings, prompts, Mail/Messages, Terminal.
  python3 breadth.py [--only calc,textedit,...] [--runs N]
Per task: wall seconds, bytes the agent would read (stdout of every command), ok (independent check), notes.
"""

from __future__ import annotations

import argparse
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MACCTL = str(HERE.parent / "bin" / "macctl")
PORT = 8765


class Meter:
    def __init__(self) -> None:
        self.bytes = 0
        self.calls = 0

    def sh(self, *cmd: str, check: bool = True, timeout: float = 60) -> str:
        p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
        out = (p.stdout + p.stderr).strip()
        self.bytes += len(out.encode())
        self.calls += 1
        if check and p.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)[:80]}: {out[:200]}")
        return out

    def m(self, *a: str, **k) -> str:
        return self.sh(MACCTL, *a, **k)

    def osa(self, script: str, **k) -> str:
        return self.sh("osascript", "-e", script, **k)


class Skip(Exception):
    """The task would touch something we did not create: do nothing, say why."""


def is_running(app: str) -> bool:
    return subprocess.run(["pgrep", "-x", app], capture_output=True).returncode == 0


def windows_titled(me: Meter, app: str, needle: str) -> bool:
    return needle in me.m("windows", app, "--title", needle, check=False)


def wait_for(fn, s: float = 5.0, every: float = 0.2):
    end = time.time() + s
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def t_calc(me: Meter) -> str:
    if is_running("Calculator"):  # Calculator has one window and no unique title: cannot pin ours
        raise Skip("Calculator already running (not ours): left alone")
    me.sh("open", "-g", "-a", "Calculator")  # launched by us => ours to drive and quit
    try:
        wait_for(lambda: me.m("windows", "Calculator", check=False))
        me.m("do", "Calculator", "menu:View>Basic", "click:button:All Clear", "click:button:1", "click:button:2",
             "click:button:Multiply", "click:button:3", "click:button:4", "click:button:Equals")  # fmt: skip
        out = me.m("find", "Calculator", "Edit field|408")
        assert "408" in out, out
    finally:
        me.osa('tell application "Calculator" to quit', check=False)
        wait_for(lambda: not is_running("Calculator"), 5)
    return "12x34=408"


def t_textedit(me: Meter) -> str:
    name = me.osa('tell application "TextEdit" to set d to make new document\n'
                  'tell application "TextEdit" to return name of d')  # fmt: skip
    try:
        wait_for(lambda: windows_titled(me, "TextEdit", name))
        me.m("do", "TextEdit", "set:textarea::hello from macctl", "--title", name)
        got = me.osa(
            f'tell application "TextEdit" to return text of (first document whose name is "{name}")'
        )
        assert got == "hello from macctl", got
        me.m(
            "do", "TextEdit", "key:a:cmd", "key:b:cmd", "--title", name
        )  # bold selection: verify via menu state not needed
    finally:
        me.osa(
            f'tell application "TextEdit" to close (first document whose name is "{name}") saving no',
            check=False,
        )
    return "doc text verified via AppleScript"


def t_finder(me: Meter) -> str:
    d = tempfile.mkdtemp(prefix="macctl-scratch-")
    Path(d, "alpha.txt").write_text("a")
    Path(d, "beta.txt").write_text("b")
    title = Path(d).name
    try:
        me.osa(f'tell application "Finder" to open (POSIX file "{d}" as alias)')
        wait_for(lambda: windows_titled(me, "Finder", title))
        out = me.m("find", "Finder", "alpha.txt|beta.txt", "--title", title)
        assert "alpha.txt" in out and "beta.txt" in out, out
        Path(d, "gamma.txt").write_text("g")
        out = wait_for(
            lambda: (
                "gamma.txt" in (o := me.m("find", "Finder", "gamma.txt", "--title", title)) and o
            )
        )
        assert out, "new file did not appear in the window"
    finally:
        me.osa(
            f'tell application "Finder" to close (every window whose name is "{title}")',
            check=False,
        )
        for f in Path(d).glob("*"):
            f.unlink()
        Path(d).rmdir()
    return "scratch folder rows + live update verified"


def t_notes(me: Meter) -> str:
    title = f"macctl-scratch-{os.getpid()}"
    me.osa(
        f'tell application "Notes" to make new note with properties {{name:"{title}", body:"<div>{title}</div>"}}'
    )
    try:
        body = me.osa(
            f'tell application "Notes" to return name of (first note whose name is "{title}")'
        )
        assert body == title, body
    finally:
        me.osa(
            f'tell application "Notes" to delete (every note whose name is "{title}")', check=False
        )
    # deleted notes sit in "Recently Deleted" until purged: none may remain in a live folder
    left = me.osa(
        f'tell application "Notes" to return name of container of (every note whose name is "{title}")'
    )
    assert "Recently Deleted" in left or "missing value" in left or left == "", left
    return "note created, read, deleted (AppleScript; GUI not driven)"


def t_preview(me: Meter) -> str:
    png = Path(tempfile.mkdtemp(prefix="macctl-prev-")) / "scratch-img.png"
    me.sh(
        "sips",
        "-z",
        "200",
        "300",
        "/System/Library/CoreServices/DefaultDesktop.heic",
        "--out",
        str(png),
        "-s",
        "format",
        "png",
        check=False,
    )
    if not png.exists():
        me.sh("python3", "-c", "import struct,zlib,sys;"
              "w,h=60,40;raw=b''.join(b'\\x00'+b'\\x80\\x40\\xc0'*w for _ in range(h));"
              "c=lambda t,d:struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff);"
              f"open(r'{png}','wb').write(b'\\x89PNG\\r\\n\\x1a\\n'+c(b'IHDR',struct.pack('>IIBBBBB',w,h,8,2,0,0,0))+c(b'IDAT',zlib.compress(raw))+c(b'IEND',b''))")  # fmt: skip
    try:
        me.sh("open", "-g", "-a", "Preview", str(png))
        t = wait_for(lambda: windows_titled(me, "Preview", png.name))
        assert t, "Preview window with the image did not appear"
        me.m("find", "Preview", "image|zoom|Zoom|Share", "--max", "5", "--title", png.name)
    finally:
        me.osa(
            f'tell application "Preview" to close (every window whose name is "{png.name}")',
            check=False,
        )
        png.unlink(missing_ok=True)
        png.parent.rmdir()
    return "image opened in Preview, window title + controls read"


def _serve() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "http.server", str(PORT), "--bind", "127.0.0.1", "--directory",
                             str(HERE / "testpage")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip


def t_edge(me: Meter) -> str:
    me.m("web", "open", f"http://127.0.0.1:{PORT}/")
    me.m(
        "web",
        "fill",
        "Name=Ada",
        "Email=ada@example.com",
        "Colour=green",
        "I agree=on",
        "Notes=bench",
    )
    me.m("web", "click", "Send form")
    me.m("web", "expect", "submitted:name=Ada&email=ada@example.com&colour=green&agree=on")
    me.m("web", "scroll", "bottom")
    me.m("web", "click", "Bottom button")
    me.m("web", "expect", "clicked bottom")
    me.m("web", "click", "Frame button")
    me.m("web", "expect", "frame clicked")
    me.m("web", "close")
    return "form+select+checkbox+scroll+iframe verified in page"


def t_safari(me: Meter) -> str:
    if windows_titled(me, "Safari", "macctl test page"):
        raise Skip("a Safari window titled like the test page already exists (not ours)")
    me.osa(
        f'tell application "Safari" to make new document with properties {{URL:"http://127.0.0.1:{PORT}/"}}'
    )
    try:
        ok = wait_for(lambda: windows_titled(me, "Safari", "macctl test page"), 8)
        assert ok, "Safari window did not load the page"
        out = me.m(
            "do",
            "Safari",
            "set:textfield:Name:Ada",
            "click:button:Send form",
            "expect:submitted:name=Ada",
            "--title",
            "macctl test page",
            check=False,
        )
        assert "FAIL" not in out, out
    finally:
        me.osa(
            'tell application "Safari" to close (first document whose name is "macctl test page")',
            check=False,
        )
    return "Safari AX route: set field, click, expect text"


TASKS = {"calc": t_calc, "textedit": t_textedit, "finder": t_finder, "notes": t_notes,
         "preview": t_preview, "edge": t_edge, "safari": t_safari}  # fmt: skip


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=",".join(TASKS))
    ap.add_argument("--runs", type=int, default=3)
    a = ap.parse_args()
    srv = _serve()
    time.sleep(0.8)
    print(
        "| task | runs | ok | p50 s | bytes (p50) | calls | note |\n|---|---|---|---|---|---|---|"
    )
    try:
        for name in a.only.split(","):
            times: list[float] = []
            sizes: list[int] = []
            oks = 0
            note = ""
            calls = 0
            skipped = False
            for _ in range(a.runs):
                me = Meter()
                t0 = time.perf_counter()
                try:
                    note = TASKS[name](me)
                    oks += 1
                except Skip as e:
                    note = f"SKIP: {e}"
                    skipped = True
                    break
                except Exception as e:  # noqa: BLE001
                    note = f"FAIL: {str(e)[:120]}".replace("\n", " ").replace("|", "/")
                times.append(time.perf_counter() - t0)
                sizes.append(me.bytes)
                calls = me.calls
            if skipped:
                print(f"| {name} | 0 | - | - | - | - | {note} |", flush=True)
                continue
            print(
                f"| {name} | {a.runs} | {oks}/{a.runs} | {statistics.median(times):.2f} | {int(statistics.median(sizes))} | {calls} | {note} |",
                flush=True,
            )
    finally:
        srv.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
