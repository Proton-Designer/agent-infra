"""Health of every service: /healthz over loopback HTTP, Neo4j by TCP, launchd state, and RSS vs
the RAM budget in docs/30 §5."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass

CHECKS = (
    ("hub", "http://127.0.0.1:8700/healthz"),
    ("brain-mcp", "http://127.0.0.1:8710/healthz"),
    ("brain-indexer", "http://127.0.0.1:8711/healthz"),
)
NEO4J = ("127.0.0.1", 7687)
# loopback ports each service binds (ops.config fixes them); the hub also binds the public endpoint's port
SERVICE_PORTS = {"hub": (8700,), "brain-mcp": (8710,), "brain-indexer": (8711,)}
PUBLIC_PORT_DEFAULT = 8720


def service_ports(name: str, site: dict[str, str] | None = None) -> list[int]:
    """Ports that must be free before `name` starts: always, for the hub, the public port too (HUB_PUBLIC_PORT, default 8720):
    an old hub holds it until it is really gone (the 2026-11-22 20:11 crash loop)."""
    ports = list(SERVICE_PORTS[name])
    if name == "hub":
        raw = (site or {}).get("HUB_PUBLIC_PORT", "")
        ports.append(int(raw) if raw.isdigit() and 0 < int(raw) < 65536 else PUBLIC_PORT_DEFAULT)
    return ports


def service_url(name: str) -> str:
    return dict(CHECKS)[name]


# docs/30 §5 targets (MB): stack total 1.5-3.5 GB; Neo4j capped at 1536 MB
RAM_BUDGET_MB = {"neo4j": 1536, "hub+brain": 450, "other": 400}


@dataclass(frozen=True)
class Health:
    name: str
    ok: bool
    detail: str


def http_ok(url: str, timeout: float = 2.0) -> Health:
    name = url.rsplit(":", 1)[-1].split("/")[0]
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 (loopback http)
            body = r.read(2000).decode("utf-8", "replace")
            try:
                detail = json.dumps(json.loads(body))[:120]
            except ValueError:
                detail = body[:120]
            return Health(name, r.status == 200, detail)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return Health(name, False, type(e).__name__)


def check_all(timeout: float = 2.0) -> list[Health]:
    out = []
    for name, url in CHECKS:
        h = http_ok(url, timeout)
        out.append(Health(name, h.ok, h.detail))
    try:
        with socket.create_connection(NEO4J, timeout=timeout):
            out.append(Health("neo4j", True, "bolt 7687 accepting"))
    except OSError as e:
        out.append(Health("neo4j", False, type(e).__name__))
    out.extend(audit_listeners())
    return out


AUDITED_PORTS = (7474, 7687, 8700, 8710, 8711, 8720)
# macOS keeps lsof in /usr/sbin, which launchd jobs and some shells leave off PATH
LSOF = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"
LOOPBACK = ("127.0.0.1", "[::1]", "::1", "localhost")


def parse_lsof(text: str) -> list[tuple[str, int]]:
    """(address, port) of every LISTEN socket in `lsof -nP -iTCP -sTCP:LISTEN` output."""
    out = []
    for line in text.splitlines()[1:]:
        m = re.search(r"(\S+):(\d+)\s+\(LISTEN\)\s*$", line.strip())
        if m:
            out.append((m.group(1), int(m.group(2))))
    return out


def audit_listeners(text: str | None = None) -> list[Health]:
    """Every audited port that is listening must be listening on loopback only."""
    if text is None:
        try:
            text = subprocess.run(
                [LSOF, "-nP", "-iTCP", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return [Health("listeners", False, "lsof unavailable")]
    bad = [(a, p) for a, p in parse_lsof(text) if p in AUDITED_PORTS and a not in LOOPBACK]
    if bad:
        return [
            Health(f"listen:{p}", False, f"bound to {a}: must be 127.0.0.1 only") for a, p in bad
        ]
    seen = sorted({p for a, p in parse_lsof(text) if p in AUDITED_PORTS})
    return [
        Health(
            "listeners",
            True,
            f"loopback only ({', '.join(map(str, seen)) or 'none of the audited ports listening'})",
        )
    ]


def rss_mb() -> dict[str, float]:
    """Resident memory (MB) of the stack's processes, grouped for the budget table."""
    try:
        ps = subprocess.run(
            ["ps", "-axo", "rss=,command="], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    groups = {"neo4j": 0.0, "hub+brain": 0.0, "other": 0.0}
    for line in ps.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        mb, cmd = int(parts[0]) / 1024, parts[1]
        if "neo4j" in cmd and "java" in cmd.lower():
            groups["neo4j"] += mb
        elif any(
            x in cmd for x in ("hub.app:app", "hub.serve", "brain.mcp", "-m brain", "ops run")
        ):
            groups["hub+brain"] += mb
        elif any(
            x in cmd for x in ("hub_node", "mini_worker", "cloudflared", "tailscaled", "ollama")
        ):
            groups["other"] += mb
    return groups
