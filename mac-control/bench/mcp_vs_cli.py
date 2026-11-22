#!/usr/bin/env python3
"""MCP transport vs CLI (TASK-034): same read-only calls, (a) one `cua-driver call` process per call,
(b) one long-lived `cua-driver mcp` stdio session speaking JSON-RPC (what Claude Code's MCP client does).
Targets only Calculator, which this script opens and quits. No model involved: measures transport only.
  python3 mcp_vs_cli.py [--runs N]
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time

CLI = "cua-driver"


def cli(tool: str, args: dict) -> float:
    t0 = time.perf_counter()
    subprocess.run(
        [CLI, "call", tool, json.dumps(args)], capture_output=True, text=True, timeout=60
    )
    return time.perf_counter() - t0


class Mcp:
    def __init__(self) -> None:
        self.p = subprocess.Popen(
            [CLI, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.n = 0
        t0 = time.perf_counter()
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "bench", "version": "0"},
            },
        )
        self.init_s = time.perf_counter() - t0
        assert self.p.stdin
        self.p.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        self.p.stdin.flush()

    def rpc(self, method: str, params: dict) -> dict:
        assert self.p.stdin and self.p.stdout
        self.n += 1
        self.p.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n"
        )
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("mcp closed")
            m = json.loads(line)
            if m.get("id") == self.n:
                return m

    def call(self, tool: str, args: dict) -> float:
        t0 = time.perf_counter()
        self.rpc("tools/call", {"name": tool, "arguments": args})
        return time.perf_counter() - t0

    def close(self) -> None:
        self.p.terminate()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=20)
    n = ap.parse_args().runs
    if subprocess.run(["pgrep", "-x", "Calculator"], capture_output=True).returncode == 0:
        raise SystemExit(
            "Calculator is already running (not started by this script): leaving it alone, nothing run"
        )
    subprocess.run(["open", "-g", "-a", "Calculator"])  # launched here => ours to quit
    time.sleep(1.5)
    w = json.loads(
        subprocess.run(
            [CLI, "call", "list_windows", '{"app":"Calculator"}'], capture_output=True, text=True
        ).stdout
    )["windows"]
    w = [x for x in w if x.get("title")][0]
    ops = {
        "list_windows (one app)": ("list_windows", {"app": "Calculator"}),
        "get_window_state query, tree only": (
            "get_window_state",
            {
                "pid": w["pid"],
                "window_id": w["window_id"],
                "include_screenshot": False,
                "query": "Seven|Equals",
            },
        ),
    }
    m = Mcp()
    print(
        f"MCP session start (initialize): {m.init_s * 1000:.0f} ms (once per Claude Code session)\n"
    )
    print("| operation | CLI p50 ms | MCP p50 ms | CLI p95 | MCP p95 |\n|---|---|---|---|---|")
    try:
        for name, (tool, args) in ops.items():
            c = sorted(cli(tool, args) * 1000 for _ in range(n))
            k = sorted(m.call(tool, args) * 1000 for _ in range(n))
            print(
                f"| {name} | {statistics.median(c):.0f} | {statistics.median(k):.0f} | {c[int(n * 0.95) - 1]:.0f} | {k[int(n * 0.95) - 1]:.0f} |"
            )
    finally:
        m.close()
        subprocess.run(["osascript", "-e", 'tell application "Calculator" to quit'])


if __name__ == "__main__":
    main()
