"""The table of the brief: one line per fault, the latest run of each; a mechanic with no fault says why."""

from __future__ import annotations

import json
from pathlib import Path

# every row of the map (audits/20-28-dependency-map.md), in its order
MECHANICS = (
    "hub (8700)", "hub background loops", "brain-mcp (8710)", "brain-indexer (8711)", "Neo4j", "wakes / doorbells", "hub-node",
    "team-supervisor", "tmux sessions", "Claude sign-ins", "tailscaled + serve + Funnel", "off-site alarm (ntfy)",
    "backups 03:15", "log rotation", "disk", "database file", "memory / swap", "Ollama", "selftest, drills, weekly probe",
    "deploy",
)  # fmt: skip
CANNOT = {
    "tailscaled + serve + Funnel": "one tailscaled runs on this machine and it is the live one; a second node needs a sign-in",
    "memory / swap": "memory pressure is the whole machine's: it would stall the live hub",
    "Ollama": "one Ollama serves the whole machine and the live Brain; a second would load a model into memory that is short",
}

# the word a row files itself under, where the map names the mechanic otherwise
ALIAS = {"doorbell": "wakes / doorbells", "local model (11434)": "Ollama"}


def read(path: Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        got = json.loads(line)
        if (
            got["colour"] != "empty" or got["key"] not in out
        ):  # a run that could not be made does not wipe one that was
            out[got["key"]] = got
    return out


def render(results: dict[str, dict[str, str]]) -> str:
    def cell(text: str) -> str:
        return text.replace("|", "/").replace("\n", " ")[:260]

    rows = [
        "| mechanic | broken how | detected in | recovered by itself in | says what | colour | run |",
        "|---|---|---|---|---|---|---|",
    ]
    run, red, empty = set(), 0, []
    for mechanic in MECHANICS:
        mine = [r for r in results.values() if ALIAS.get(r["mechanic"], r["mechanic"]) == mechanic]
        for r in mine:
            note = f" ({r['note']})" if r["note"] else ""
            rows.append("| " + " | ".join(cell(x) for x in (mechanic, r["broken"], r["detected"], r["recovered"] + note, r["says"], r["colour"], r["run"])) + " |")  # fmt: skip
        if any(r["colour"] != "empty" for r in mine):
            run.add(mechanic)
            red += any(r["colour"] == "red" for r in mine)
        elif not mine:
            why = f"cannot be broken here: {CANNOT[mechanic]}" if mechanic in CANNOT else ""
            rows.append(f"| {mechanic} | {why or 'not run yet'} | | | | empty | |")
            empty.append(mechanic)
    checks = [
        r for r in results.values() if ALIAS.get(r["mechanic"], r["mechanic"]) not in MECHANICS
    ]
    for r in checks:
        rows.append("| " + " | ".join(cell(x) for x in (r["mechanic"], r["broken"], r["detected"], r["recovered"], r["says"], r["colour"], r["run"])) + " |")  # fmt: skip
    head = f"# Broken on purpose, on a copy\n\n{len(run)} of {len(MECHANICS)} mechanics have a run behind them; {red} of those have a red fault.\n"
    return head + "\n" + "\n".join(rows) + "\n"
